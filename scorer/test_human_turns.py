#!/usr/bin/env python3
"""Only the person's own turns are scored.

Planted transcripts, synthetic text only:
  1. an interactive pane whose turns include a task notification, a slash-command
     echo, a compact summary and a harness-typed prompt: only the typed ask scores;
  2. an older transcript with no origin stamps: the CLI's markup still marks the
     machine turns;
  3. a subagent (sidechain) transcript: no turns at all;
  4. score_turn.py incremental on a planted headless/subagent session id: skipped,
     nothing appended.

Exit 0 = pass, 1 = fail. Stdlib only.
"""
import json
import os
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import engine  # noqa: E402

FAILURES = []


def check(name, ok, detail=""):
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    if not ok:
        FAILURES.append(name)


def user(text, uid, origin=None, entry="cli", **extra):
    rec = {"type": "user", "uuid": uid, "sessionId": "s1", "entrypoint": entry,
           "message": {"role": "user", "content": text}}
    if origin is not None:
        rec["origin"] = origin
    rec.update(extra)
    return rec


def assistant(uid, tools=(), entry="cli", **extra):
    content = [{"type": "text", "text": "ok"}]
    for i, (name, inp) in enumerate(tools):
        content.append({"type": "tool_use", "id": f"{uid}-t{i}", "name": name, "input": inp})
    rec = {"type": "assistant", "uuid": uid, "sessionId": "s1", "entrypoint": entry,
           "message": {"role": "assistant", "content": content}}
    rec.update(extra)
    return rec


def write(path, recs):
    with open(path, "w") as f:
        for r in recs:
            f.write(json.dumps(r) + "\n")


HUMAN = {"kind": "human"}
ASK = "Add a retry wrapper to client.py so the nightly import stops failing; done when the test passes"

with tempfile.TemporaryDirectory() as td:
    # ---- 1. stamped transcript (current CLI) ----
    t1 = os.path.join(td, "pane.jsonl")
    write(t1, [
        user("<command-name>/effort</command-name>", "u1"),
        assistant("a1"),
        user(ASK, "u2", origin=HUMAN, promptSource="typed"),
        assistant("a2", tools=[("Read", {"file_path": "client.py"}), ("Edit", {"file_path": "client.py"})]),
        user("<task-notification>\n<task-id>x</task-id>", "u3",
             origin={"kind": "task-notification", "producer": "session-task"}),
        assistant("a3", tools=[("Bash", {"command": "ls"})]),
        user("This session is being continued from a previous conversation", "u4", isCompactSummary=True),
        assistant("a4"),
        user("[system] You were restarted; carry on with the queue", "u5", origin=HUMAN),
        assistant("a5"),
    ])
    turns = engine.parse_transcript(t1, machine_prefixes=("[system]",))
    res = engine.score_session(turns)
    check("stamped: 5 turns parsed", len(turns) == 5, str(len(turns)))
    check("stamped: only the typed ask is scored", [r["uuid"] for r in res] == ["u2"],
          str([r["uuid"] for r in res]))
    check("stamped: the notification's tools stay out of the ask's turn",
          [t["name"] for t in turns[1]["tools"]] == ["Read", "Edit"])
    # a harness prefix is only excluded when configured
    res_noprefix = engine.score_session(engine.parse_transcript(t1))
    check("stamped: an unconfigured prefix is still treated as typed",
          [r["uuid"] for r in res_noprefix] == ["u2", "u5"])

    # ---- 2. unstamped transcript (older CLI) ----
    t2 = os.path.join(td, "old.jsonl")
    write(t2, [
        user(ASK, "v1"),
        assistant("b1", tools=[("Edit", {"file_path": "client.py"})]),
        user("<task-notification>\n<task-id>y</task-id>", "v2"),
        assistant("b2"),
        user("<local-command-stdout>Set model</local-command-stdout>", "v3"),
        assistant("b3"),
    ])
    res2 = engine.score_session(engine.parse_transcript(t2))
    check("unstamped: markup marks machine turns", [r["uuid"] for r in res2] == ["v1"],
          str([r["uuid"] for r in res2]))

    # ---- 3. subagent transcript: every record is a sidechain ----
    t3 = os.path.join(td, "agent-abc.jsonl")
    write(t3, [user(ASK, "w1", isSidechain=True), assistant("c1", isSidechain=True)])
    check("subagent: no turns", engine.parse_transcript(t3) == [])

    # ---- 4. the incremental scorer refuses a planted headless/subagent session ----
    fdir = os.path.join(td, "fluency")
    os.makedirs(fdir)
    t4 = os.path.join(td, "workflow-sub.jsonl")
    write(t4, [user(ASK, "x1", entry="sdk-cli", origin=HUMAN),
               assistant("d1", entry="sdk-cli", tools=[("Edit", {"file_path": "a.py"})])])
    env = dict(os.environ, AI_FLUENCY_DIR=fdir)
    env.pop("AI_FLUENCY_JUDGE", None)
    subprocess.run([sys.executable, os.path.join(HERE, "score_turn.py"),
                    "--session", "planted-subagent-0001", "--transcript", t4],
                   env=env, check=True, timeout=30)
    ev = os.path.join(fdir, "events.jsonl")
    check("headless/subagent sid: nothing appended", not os.path.exists(ev) or os.path.getsize(ev) == 0)
    log = open(os.path.join(fdir, "scorer.log")).read() if os.path.exists(os.path.join(fdir, "scorer.log")) else ""
    check("headless/subagent sid: skip logged", "skip sid=planted-subagent-0001" in log)

    # and an interactive pane with config prefixes scores only the typed ask
    with open(os.path.join(fdir, "config.json"), "w") as f:
        json.dump({"machine_prompt_prefixes": ["[system]"]}, f)
    subprocess.run([sys.executable, os.path.join(HERE, "score_turn.py"),
                    "--session", "s1", "--transcript", t1], env=env, check=True, timeout=30)
    scored = [json.loads(line) for line in open(ev)] if os.path.exists(ev) else []
    check("interactive pane: exactly one turn_score", len(scored) == 1 and scored[0]["event"] == "turn_score",
          str(len(scored)))

if FAILURES:
    print(f"FAILED: {FAILURES}")
    sys.exit(1)
print("ALL CHECKS PASSED")
