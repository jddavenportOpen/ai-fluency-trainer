#!/usr/bin/env python3
"""capture.py: headless sessions are never captured, prompt words are kept only for
interactive sessions, a failing scorer adds nothing to the hook's output or time,
and prune_state.py removes only stale caches.

Runs the real hook as a subprocess against a scratch AI_FLUENCY_DIR. Synthetic
data only. Exit 0 = pass, 1 = fail. Stdlib only.
"""
import json
import os
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CAPTURE = os.path.join(ROOT, "plugin", "hooks", "capture.py")
PRUNE = os.path.join(ROOT, "plugin", "scripts", "prune_state.py")
FAILURES = []


def check(name, ok, detail=""):
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    if not ok:
        FAILURES.append(name)


def transcript(path, entry):
    with open(path, "w") as f:
        f.write(json.dumps({"type": "user", "entrypoint": entry, "uuid": "u",
                            "message": {"role": "user", "content": "hi"}}) + "\n")


def hook(fdir, payload, env_extra=None):
    env = {k: v for k, v in os.environ.items() if k not in ("CLAUDE_CODE_ENTRYPOINT", "CLAUDE_PLUGIN_ROOT")}
    env["AI_FLUENCY_DIR"] = fdir
    env.update(env_extra or {})
    t0 = time.time()
    r = subprocess.run([sys.executable, CAPTURE], input=json.dumps(payload), text=True,
                       capture_output=True, env=env, timeout=30)
    return r, time.time() - t0


def events(fdir):
    p = os.path.join(fdir, "events.jsonl")
    return [json.loads(x) for x in open(p)] if os.path.exists(p) else []


with tempfile.TemporaryDirectory() as td:
    # ---- headless: nothing captured, on any hook ----
    fdir = os.path.join(td, "f1")
    th = os.path.join(td, "headless.jsonl")
    transcript(th, "sdk-cli")
    for ev in ("SessionStart", "UserPromptSubmit", "PostToolUse", "Stop", "SessionEnd"):
        r, _ = hook(fdir, {"hook_event_name": ev, "session_id": "planted-subagent-0002",
                           "transcript_path": th, "prompt": "write the report", "tool_name": "Bash"})
        check(f"headless {ev}: exit 0, no output", r.returncode == 0 and r.stdout == "")
    check("headless: no event captured", events(fdir) == [], str(len(events(fdir))))

    # the env signal alone (no transcript yet) also marks headless
    fdir_env = os.path.join(td, "f1env")
    hook(fdir_env, {"hook_event_name": "UserPromptSubmit", "session_id": "h2",
                    "transcript_path": os.path.join(td, "missing.jsonl"), "prompt": "x y z"},
         {"CLAUDE_CODE_ENTRYPOINT": "sdk-py"})
    check("headless by env: no event captured", events(fdir_env) == [])

    # ---- interactive: captured, prompt words kept ----
    fdir2 = os.path.join(td, "f2")
    ti = os.path.join(td, "pane.jsonl")
    transcript(ti, "cli")
    hook(fdir2, {"hook_event_name": "UserPromptSubmit", "session_id": "p1",
                 "transcript_path": ti, "prompt": "add a retry wrapper"})
    evs = events(fdir2)
    check("interactive: prompt captured with text",
          len(evs) >= 1 and evs[-1]["event"] == "prompt" and evs[-1]["data"].get("text") == "add a retry wrapper")

    # ---- unknown (no transcript, no env): counts only ----
    fdir3 = os.path.join(td, "f3")
    hook(fdir3, {"hook_event_name": "UserPromptSubmit", "session_id": "u1",
                 "transcript_path": os.path.join(td, "nope.jsonl"), "prompt": "some words here"})
    evs = events(fdir3)
    check("unknown: prompt counted, words not kept",
          len(evs) == 1 and "text" not in evs[0]["data"] and evs[0]["data"]["words"] == 3)

    # ---- a failing scorer adds nothing and delays nothing ----
    fdir4 = os.path.join(td, "f4")
    os.makedirs(fdir4)
    bad = os.path.join(td, "bad_scorer.py")
    with open(bad, "w") as f:
        f.write("import time, sys\ntime.sleep(3)\nraise SystemExit(2)\n")
    with open(os.path.join(fdir4, "config.json"), "w") as f:
        json.dump({"scorer": bad}, f)
    r, dt = hook(fdir4, {"hook_event_name": "Stop", "session_id": "p2", "transcript_path": ti})
    check("failing scorer: Stop hook exits 0 with no output", r.returncode == 0 and r.stdout == "" and r.stderr == "")
    check("failing scorer: Stop hook does not wait for it", dt < 2.0, f"{dt:.2f}s")
    r, dt = hook(fdir4, {"hook_event_name": "UserPromptSubmit", "session_id": "p2",
                         "transcript_path": ti, "prompt": "fix it"})
    check("failing scorer: prompt hook adds nothing", r.returncode == 0 and r.stdout == "")

    # ---- a broken config / payload never raises ----
    r = subprocess.run([sys.executable, CAPTURE], input="not json", text=True, capture_output=True,
                       env=dict(os.environ, AI_FLUENCY_DIR=fdir4), timeout=30)
    check("garbage payload: exit 0, silent", r.returncode == 0 and r.stdout == "")

    # ---- prune_state: stale caches go, scored-turn records and fresh files stay ----
    fdir5 = os.path.join(td, "f5")
    sd = os.path.join(fdir5, "state")
    os.makedirs(sd)
    old = time.time() - 40 * 86400
    files = {"kind-old.json": old, "kind-new.json": time.time(), "trainer-rl-old.json": old,
             "daily-2026-01-01.json": old, "sess-old.json": old, "x.json.lock": old,
             "last_sync.stamp": old}
    for name, mt in files.items():
        p = os.path.join(sd, name)
        open(p, "w").close()
        os.utime(p, (mt, mt))
    r = subprocess.run([sys.executable, PRUNE], capture_output=True, text=True,
                       env=dict(os.environ, AI_FLUENCY_DIR=fdir5), timeout=30)
    left = sorted(os.listdir(sd))
    check("prune: exit 0", r.returncode == 0, r.stdout.strip())
    check("prune: keeps scored record, fresh cache and stamps",
          left == ["kind-new.json", "last_sync.stamp", "sess-old.json"], str(left))

    # ---- SessionStart fires the prune at most once a day ----
    fdir6 = os.path.join(td, "f6")
    os.makedirs(os.path.join(fdir6, "state"))
    hook(fdir6, {"hook_event_name": "SessionStart", "session_id": "p3", "transcript_path": ti})
    stamp = os.path.join(fdir6, "state", "last_prune.stamp")
    check("SessionStart: prune stamp written", os.path.exists(stamp))
    m1 = os.path.getmtime(stamp)
    time.sleep(0.05)
    hook(fdir6, {"hook_event_name": "SessionStart", "session_id": "p4", "transcript_path": ti})
    check("SessionStart: throttled the second time", os.path.getmtime(stamp) == m1)

if FAILURES:
    print(f"FAILED: {FAILURES}")
    sys.exit(1)
print("ALL CHECKS PASSED")
