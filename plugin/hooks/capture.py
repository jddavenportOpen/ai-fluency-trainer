#!/usr/bin/env python3
"""ai-fluency capture hook — one entrypoint for every hook event.

Reads the hook payload from stdin, appends a normalized event line to
~/.ai-fluency/events.jsonl, and on Stop kicks the incremental scorer in a
detached process. Fail-open by design: any error exits 0 silently so the
user's session is never degraded by telemetry.
"""
import hashlib
import json
import os
import subprocess
import sys
from datetime import datetime, timezone

FLUENCY_DIR = os.path.expanduser(os.environ.get("AI_FLUENCY_DIR", "~/.ai-fluency"))
EVENTS = os.path.join(FLUENCY_DIR, "events.jsonl")


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def load_config():
    try:
        with open(os.path.join(FLUENCY_DIR, "config.json")) as f:
            cfg = json.load(f)
        return cfg if isinstance(cfg, dict) else {}
    except Exception:
        return {}


# --------------------------------------------------------------- session kind ----
# Only INTERACTIVE human sessions should be scored/synced by default. Empirical
# discriminator (verified against real transcripts under ~/.claude/projects/):
# every user/assistant record carries an "entrypoint" field — "cli" for a human
# interactive session, "sdk-cli"/"sdk-py"/... for headless runs (claude -p,
# Agent SDK, fleet agents, workflow subagents). The hook process env
# CLAUDE_CODE_ENTRYPOINT is NOT trustworthy for "cli" (children inherit it),
# so env is only used as a *negative* signal (sdk-* => headless).
# Safe default: UNKNOWN kind is treated as non-interactive downstream.

def _kind_cache_path(sid):
    safe = "".join(c if (c.isalnum() or c in "-_.") else "_" for c in sid) or "unknown"
    return os.path.join(FLUENCY_DIR, "state", f"kind-{safe}.json")


def _peek_transcript_kind(transcript):
    """Read the first records of the transcript looking for the entrypoint field."""
    try:
        with open(transcript) as f:
            for i, line in enumerate(f):
                if i > 100:
                    break
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                ep = rec.get("entrypoint")
                if ep:
                    return "interactive" if ep == "cli" else "headless"
    except Exception:
        pass
    return "unknown"


def detect_kind(sid, transcript):
    """Return ('interactive'|'headless'|'unknown', resolved_now: bool).

    Cached per sid in $AI_FLUENCY_DIR/state/kind-<sid>.json so we don't re-read
    transcripts on every hook event. resolved_now=True means the kind just went
    from unrecorded/unknown to a known value (caller may emit a session_kind
    event so the sync layer sees the resolution)."""
    path = _kind_cache_path(sid)
    cached = None
    try:
        with open(path) as f:
            cached = json.load(f).get("kind")
    except Exception:
        pass
    if cached in ("interactive", "headless"):
        return cached, False

    kind = _peek_transcript_kind(transcript)
    if kind == "unknown":
        env_ep = os.environ.get("CLAUDE_CODE_ENTRYPOINT", "")
        if env_ep and env_ep != "cli":
            kind = "headless"  # sdk-* env is a reliable headless signal
        # env "cli" proves nothing (inherited by child/agent processes) -> unknown

    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            json.dump({"kind": kind, "updated": now()}, f)
    except Exception:
        pass
    return kind, kind in ("interactive", "headless")


def emit(sid, event, data):
    os.makedirs(FLUENCY_DIR, exist_ok=True)
    line = json.dumps({"v": 1, "ts": now(), "sid": sid, "event": event, "data": data},
                      ensure_ascii=False)
    with open(EVENTS, "a") as f:
        f.write(line + "\n")


def _find_scorer():
    """Resolve the scorer entrypoint. Order: explicit env var, sync config,
    plugin-bundled copy (self-contained marketplace install — see plugin/bundle.sh
    which stages scorer/ next to hooks/), repo-relative checkout, well-known path."""
    here = os.path.dirname(os.path.abspath(__file__))
    plugin_root = os.environ.get("CLAUDE_PLUGIN_ROOT") or os.path.dirname(here)
    candidates = [os.environ.get("AI_FLUENCY_SCORER", "")]
    cfg = os.path.join(FLUENCY_DIR, "config.json")
    try:
        with open(cfg) as f:
            candidates.append(json.load(f).get("scorer", ""))
    except Exception:
        pass
    candidates.append(os.path.join(plugin_root, "scorer", "score_turn.py"))  # bundled
    candidates.append(os.path.normpath(os.path.join(here, "..", "scorer", "score_turn.py")))
    candidates.append(os.path.normpath(os.path.join(here, "..", "..", "scorer", "score_turn.py")))
    candidates.append(os.path.expanduser("~/code/ai-fluency-trainer/scorer/score_turn.py"))
    for c in candidates:
        if c and os.path.exists(c):
            return c
    return None


def _find_sync():
    """Resolve the sync script. Order: explicit env var, plugin-bundled copy,
    repo-relative checkout, well-known path."""
    here = os.path.dirname(os.path.abspath(__file__))
    plugin_root = os.environ.get("CLAUDE_PLUGIN_ROOT") or os.path.dirname(here)
    candidates = [
        os.environ.get("AI_FLUENCY_SYNC", ""),
        os.path.join(plugin_root, "scripts", "sync.py"),
        os.path.normpath(os.path.join(here, "..", "scripts", "sync.py")),
        os.path.expanduser("~/code/ai-fluency-trainer/plugin/scripts/sync.py"),
    ]
    for c in candidates:
        if c and os.path.exists(c):
            return c
    return None


def _find_backfill():
    """Resolve backfill.py (bundled next to sync.py). Same order as _find_sync."""
    here = os.path.dirname(os.path.abspath(__file__))
    plugin_root = os.environ.get("CLAUDE_PLUGIN_ROOT") or os.path.dirname(here)
    for c in (os.environ.get("AI_FLUENCY_BACKFILL", ""),
              os.path.join(plugin_root, "scripts", "backfill.py"),
              os.path.normpath(os.path.join(here, "..", "scripts", "backfill.py")),
              os.path.expanduser("~/code/ai-fluency-trainer/plugin/scripts/backfill.py")):
        if c and os.path.exists(c):
            return c
    return None


def _maybe_backfill(cfg):
    """Fire the instant-rating backfill ONCE (sentinel-guarded), in the
    background. Only when the user has a token (provisioned) and the sentinel is
    absent. Fail-open: never raises, never blocks SessionStart. backfill.py
    itself re-checks the sentinel, so a double-fire is a harmless no-op."""
    try:
        sentinel = os.path.join(FLUENCY_DIR, "state", "backfill.done")
        if os.path.exists(sentinel) or not cfg.get("token"):
            return
        if cfg.get("no_upload") or cfg.get("sync_disabled"):
            return
        bf = _find_backfill()
        if bf:
            subprocess.Popen(
                [sys.executable, bf],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
    except Exception:
        pass


def _sync_throttle_ok(minutes=15):
    """Return True (and update stamp) if enough time has passed since the last
    auto-sync. Prevents hammering the backend on every Stop. Fail-open on errors."""
    try:
        import time
        stamp = os.path.join(FLUENCY_DIR, "state", "last_sync.stamp")
        if os.path.exists(stamp) and (time.time() - os.path.getmtime(stamp)) < minutes * 60:
            return False
        os.makedirs(os.path.dirname(stamp), exist_ok=True)
        open(stamp, "w").close()
        return True
    except Exception:
        return True  # fail-open: a stamp error must not suppress syncs forever


def _runtime_warn_once():
    """Emit a single visible warning (to stderr) when a required runtime is missing.

    Claude Code captures stderr from hooks and surfaces it to the user; this is
    intentionally fail-open (never raises, never exits non-zero) so the session is
    never degraded — but the failure IS visible rather than silent.

    Writes a sentinel file so the warning fires only once per install, not on every
    hook invocation.
    """
    import shutil
    sentinel = os.path.join(FLUENCY_DIR, "state", "runtime-ok.stamp")
    if os.path.exists(sentinel):
        return
    missing = []
    if not shutil.which("python3"):
        missing.append("python3 (scorer disabled — install via brew/apt then restart Claude Code)")
    if not shutil.which("node"):
        missing.append("node (intervention hook disabled — install via brew/apt then restart Claude Code)")
    try:
        os.makedirs(os.path.dirname(sentinel), exist_ok=True)
        if not missing:
            open(sentinel, "w").close()
            return
        # Warn loudly; do NOT write the sentinel so the warning re-fires next session
        # until the user actually installs the missing runtime.
        for m in missing:
            print(f"AI Fluency: {m}", file=sys.stderr)
    except Exception:
        pass


def _prune_state_daily(hours=24):
    """Once a day, in a detached low-priority process, delete per-session cache
    files that no session has touched in 30 days (see scripts/prune_state.py).
    Costs one stat when the stamp is fresh. Fail-open."""
    try:
        import time
        stamp = os.path.join(FLUENCY_DIR, "state", "last_prune.stamp")
        if os.path.exists(stamp) and (time.time() - os.path.getmtime(stamp)) < hours * 3600:
            return
        here = os.path.dirname(os.path.abspath(__file__))
        script = os.path.normpath(os.path.join(here, "..", "scripts", "prune_state.py"))
        if not os.path.exists(script):
            return
        os.makedirs(os.path.dirname(stamp), exist_ok=True)
        open(stamp, "w").close()
        subprocess.Popen([sys.executable, script], stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
    except Exception:
        pass


def main():
    payload = json.load(sys.stdin)
    hook = payload.get("hook_event_name", "")
    sid = payload.get("session_id", "unknown")
    transcript = payload.get("transcript_path", "")

    kind, resolved_now = detect_kind(sid, transcript)
    cfg = load_config()
    # Headless runs (claude -p, SDK, workflow and fleet agents) are never
    # captured: nothing is scored or synced for them, so recording them only
    # grew the log (most of its bytes were headless prompt text).
    if kind == "headless" and not cfg.get("score_all_sessions"):
        sys.exit(0)
    # If the kind resolved after session_start already shipped (fresh interactive
    # sessions have no transcript records yet at SessionStart), record the
    # resolution so sync can classify the sid.
    if resolved_now and hook != "SessionStart":
        emit(sid, "session_kind", {"kind": kind})

    if hook == "SessionStart":
        _runtime_warn_once()
        _prune_state_daily()
        emit(sid, "session_start", {
            "source": payload.get("source", ""),
            # sha256 (not hash()): stable across processes, so the same project
            # maps to the same pseudonym without revealing the path.
            "cwd_hash": hashlib.sha256(payload.get("cwd", "").encode()).hexdigest()[:10],
            "transcript_path": transcript,
            "kind": kind,
        })
        # First-run instant-rating backfill (once, sentinel-guarded, background).
        _maybe_backfill(load_config())
    elif hook == "UserPromptSubmit":
        prompt = payload.get("prompt", "")
        data = {"chars": len(prompt), "words": len(prompt.split())}
        if kind == "interactive":
            # raw prompt stays local-only; sync layer ships derived features.
            # An unresolved session keeps the counts only, not the words.
            data["text"] = prompt
        emit(sid, "prompt", data)
    elif hook == "PostToolUse":
        resp = payload.get("tool_response", {})
        ok = True
        if isinstance(resp, dict):
            ok = not (resp.get("is_error") or resp.get("isError") or False)
        emit(sid, "tool_use", {
            "tool": payload.get("tool_name", ""),
            "ok": ok,
            "input_keys": sorted(list(payload.get("tool_input", {}) or {})),
        })
    elif hook == "Stop":
        emit(sid, "turn_end", {"transcript_path": transcript})
        # Only score interactive human sessions by default — headless/unknown
        # (claude -p, SDK, fleet/workflow agents) must never inflate the score.
        if kind == "interactive" or cfg.get("score_all_sessions"):
            scorer = _find_scorer()
            if scorer:
                subprocess.Popen(
                    [sys.executable, scorer, "--session", sid, "--transcript", transcript],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
            # Auto-sync: fire sync.py in the background, throttled to once per 15 min.
            # Fail-open: any exception or missing config key silently skips sync.
            # The manual `sync.py` path still works and is not removed.
            no_consent = cfg.get("no_upload") or cfg.get("sync_disabled")
            if cfg.get("token") and not no_consent and _sync_throttle_ok():
                sync = _find_sync()
                if sync:
                    subprocess.Popen(
                        [sys.executable, sync],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        start_new_session=True,
                    )
    elif hook == "SessionEnd":
        emit(sid, "session_end", {"reason": payload.get("reason", "")})
    elif hook == "PostToolUseFailure":
        err = payload.get("error", "")
        if not isinstance(err, str):
            err = str(err)
        emit(sid, "tool_failure", {
            "tool": payload.get("tool_name", ""),
            "error_type": (payload.get("error_type") or err.split(":")[0].strip()[:80]),
        })
    elif hook == "PermissionRequest":
        emit(sid, "permission", {
            "tool": payload.get("tool_name", ""),
            "decision": str(payload.get("permission_decision")
                            or payload.get("decision") or "requested"),
        })
    elif hook == "PreCompact":
        emit(sid, "compact", {"phase": "pre", "trigger": payload.get("trigger", "")})
    elif hook == "PostCompact":
        emit(sid, "compact", {"phase": "post", "trigger": payload.get("trigger", "")})
    else:
        # Future-proof: unknown hook events are logged by name only.
        if hook:
            emit(sid, "hook", {"name": hook})

    sys.exit(0)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        sys.exit(0)
