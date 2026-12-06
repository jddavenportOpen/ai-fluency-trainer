#!/usr/bin/env python3
"""Thin ~/.ai-fluency/state: delete per-session CACHE files no session touched in N days.

The capture hook writes one kind-<sid>.json per session it ever saw (headless runs
included, before they stopped being captured), so on a busy machine the folder grows
by thousands of files a day and never shrinks. Every file this removes is a cache that
is rebuilt on demand:

  kind-<sid>.json        session kind; re-read from the transcript if the sid comes back
  trainer-rl-<sid>.json  once-per-session coaching rate limit; a 30-day-idle session
                         getting one more nudge is harmless
  daily-<date>.json      the old once-a-day focus marker, keyed by a past date
  *.lock / *.tmp.<pid>   left by a process that died (only when older than a day)

It never removes <sid>.json (the scorer's record of turns already scored: deleting it
would re-score a resumed session and double its scores), the coach line's state, or any
stamp. Called once a day, detached, by the capture hook on SessionStart.

Usage: prune_state.py [--days 30] [--dry-run]     prints one summary line
Stdlib only. Fail-open: exits 0 on any error.
"""
import argparse
import os
import sys
import time

FLUENCY_DIR = os.path.expanduser(os.environ.get("AI_FLUENCY_DIR", "~/.ai-fluency"))
CACHE_PREFIXES = ("kind-", "trainer-rl-", "daily-")


def prunable(name, age_s, days):
    if name.endswith(".lock") or ".tmp." in name:
        return age_s > 86400
    if name.startswith(CACHE_PREFIXES) and name.endswith(".json"):
        return age_s > days * 86400
    return False


def prune(state_dir, days=30, dry_run=False, now=None):
    now = time.time() if now is None else now
    seen = removed = 0
    with os.scandir(state_dir) as it:
        for e in it:
            seen += 1
            try:
                if not e.is_file(follow_symlinks=False):
                    continue
                if prunable(e.name, now - e.stat(follow_symlinks=False).st_mtime, days):
                    if not dry_run:
                        os.unlink(e.path)
                    removed += 1
            except OSError:
                continue
    return seen, removed


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    try:
        os.nice(10)
    except OSError:
        pass
    state_dir = os.path.join(FLUENCY_DIR, "state")
    if not os.path.isdir(state_dir):
        print(f"prune_state: no {state_dir}")
        return 0
    seen, removed = prune(state_dir, args.days, args.dry_run)
    verb = "would remove" if args.dry_run else "removed"
    print(f"prune_state: {verb} {removed} of {seen} entries older than {args.days}d in {state_dir}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        sys.exit(0)
