#!/usr/bin/env python3
"""sync.py: a backlog larger than the server's 1000-event cap drains in chunks, the
cursor moves after each accepted chunk, a rotation in progress is never raced, and
a rotated file never gets an old-numbering cursor.

Uses a local stdlib HTTP server that enforces the real route's cap. Synthetic data.
Exit 0 = pass, 1 = fail. Stdlib only.
"""
import importlib.util
import json
import os
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SYNC = os.path.join(ROOT, "plugin", "scripts", "sync.py")
FAILURES = []
POSTS = []


def check(name, ok, detail=""):
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    if not ok:
        FAILURES.append(name)


class Ingest(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        n = len(body["events"])
        POSTS.append(body["events"])
        code, out = (413, {"ok": False}) if n > 1000 else (200, {"ok": True, "stored": n})
        data = json.dumps(out).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


def load_sync(fdir):
    os.environ["AI_FLUENCY_DIR"] = fdir
    spec = importlib.util.spec_from_file_location(f"sync_{len(POSTS)}_{os.path.basename(fdir)}", SYNC)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def seed(fdir, url, n_scores):
    os.makedirs(fdir, exist_ok=True)
    with open(os.path.join(fdir, "config.json"), "w") as f:
        json.dump({"url": url, "token": "test-token", "handle": "t"}, f)
    with open(os.path.join(fdir, "events.jsonl"), "w") as f:
        f.write(json.dumps({"v": 1, "ts": "t", "sid": "s1", "event": "session_start",
                            "data": {"kind": "interactive"}}) + "\n")
        f.write(json.dumps({"v": 1, "ts": "t", "sid": "h1", "event": "session_start",
                            "data": {"kind": "headless"}}) + "\n")
        for i in range(n_scores):
            sid = "s1" if i % 10 else "h1"
            f.write(json.dumps({"v": 1, "ts": "t", "sid": sid, "event": "turn_score",
                                "data": {"turn": i, "dims": {"verification": 50}, "tip": "x"}}) + "\n")
            f.write(json.dumps({"v": 1, "ts": "t", "sid": sid, "event": "prompt",
                                "data": {"text": "private words", "chars": 13, "words": 2}}) + "\n")
    return 2 + 2 * n_scores


srv = HTTPServer(("127.0.0.1", 0), Ingest)
threading.Thread(target=srv.serve_forever, daemon=True).start()
URL = f"http://127.0.0.1:{srv.server_address[1]}"

with tempfile.TemporaryDirectory() as td:
    # ---- a 2,000-event backlog drains in chunks ----
    fdir = os.path.join(td, "a")
    lines = seed(fdir, URL, 2400)
    sys.argv = ["sync.py"]
    mod = load_sync(fdir)
    rc = mod.main()
    sizes = [len(p) for p in POSTS]
    sent = [e for p in POSTS for e in p]
    check("backlog: exit 0", rc == 0)
    check("backlog: every batch under the cap", sizes and max(sizes) <= 1000, str(sizes))
    scores = [e for e in sent if e["event"] == "turn_score"]
    check("backlog: every interactive score sent once, headless none",
          len(scores) == 2160 and len({e["data"]["turn"] for e in scores}) == 2160
          and all(e["sid"] == "s1" for e in sent), str(len(scores)))
    check("backlog: no prompt text and no tip leaves",
          all(e["event"] != "prompt" and "text" not in e["data"] and "tip" not in e["data"] for e in sent))
    cur = json.load(open(os.path.join(fdir, "sync_state.json")))["examined"]
    check("backlog: cursor at the end of the file", cur == lines, f"{cur} vs {lines}")
    POSTS.clear()
    check("backlog: a second run sends nothing", mod.main() == 0 and POSTS == [])

    # ---- a rotation in progress: skip the run, touch nothing ----
    fdir = os.path.join(td, "b")
    seed(fdir, URL, 50)
    open(os.path.join(fdir, ".rotate.lock"), "w").close()
    POSTS.clear()
    mod = load_sync(fdir)
    rc = mod.main()
    check("rotation lock: run skipped", rc == 0 and POSTS == [] and
          not os.path.exists(os.path.join(fdir, "sync_state.json")))

    # ---- the file is rotated mid-run: the cursor is left to the rotation ----
    fdir = os.path.join(td, "c")
    seed(fdir, URL, 1200)
    with open(os.path.join(fdir, "sync_state.json"), "w") as f:
        json.dump({"examined": 0}, f)
    POSTS.clear()
    mod = load_sync(fdir)
    real_post = mod.post

    def post_then_rotate(cfg, evs):
        out = real_post(cfg, evs)
        ev = os.path.join(fdir, "events.jsonl")
        if not os.path.exists(ev + ".rotating"):
            os.rename(ev, ev + ".rotating")       # what the rotation does first
            with open(ev, "w") as f:
                f.write("{}\n")
        return out

    mod.post = post_then_rotate
    rc = mod.main()
    cur = json.load(open(os.path.join(fdir, "sync_state.json")))["examined"]
    check("rotated mid-run: stops after the chunk in flight", rc == 0 and len(POSTS) == 1, str(len(POSTS)))
    check("rotated mid-run: cursor untouched for the rotation to map", cur == 0, str(cur))

    # ---- dry run uploads nothing and writes nothing ----
    fdir = os.path.join(td, "d")
    seed(fdir, URL, 30)
    POSTS.clear()
    sys.argv = ["sync.py", "--dry-run"]
    mod = load_sync(fdir)
    rc = mod.main()
    check("dry-run: nothing posted, no cursor", rc == 0 and POSTS == [] and
          not os.path.exists(os.path.join(fdir, "sync_state.json")))

srv.shutdown()
if FAILURES:
    print(f"FAILED: {FAILURES}")
    sys.exit(1)
print("ALL CHECKS PASSED")
