"use strict";
/* intervene.js daily line, end to end: runs the real hook as a subprocess against a
 * scratch CLAWDACADEMY_DIR. Synthetic prompts only. Run: node tests/test_intervene.js */
const assert = require("node:assert");
const cp = require("node:child_process");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");

const ROOT = path.join(__dirname, "..");
const HOOK = path.join(ROOT, "plugin", "hooks", "intervene.js");
const BUILD = "Build a csv export for the invoices page so the monthly close is faster";
const BUILD2 = "Add a retry wrapper around the flaky payments client and wire it into checkout";

function scratch() {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "coachline-"));
  fs.mkdirSync(path.join(dir, "state"));
  return dir;
}
function config(dir, cfg) { fs.writeFileSync(path.join(dir, "config.json"), JSON.stringify(cfg)); }
function kind(dir, sid, k) { fs.writeFileSync(path.join(dir, "state", `kind-${sid}.json`), JSON.stringify({ kind: k })); }
function run(dir, payload, env = {}) {
  const e = { ...process.env, CLAWDACADEMY_DIR: dir, ...env };
  delete e.AI_FLUENCY_DIR;
  if (!("CLAUDE_CODE_ENTRYPOINT" in env)) delete e.CLAUDE_CODE_ENTRYPOINT;
  const t0 = Date.now();
  const r = cp.spawnSync("node", [HOOK], { input: JSON.stringify(payload), env: e, encoding: "utf8", timeout: 10000 });
  return { ...r, ms: Date.now() - t0 };
}
const ask = (sid, prompt) => ({ hook_event_name: "UserPromptSubmit", session_id: sid, prompt, transcript_path: "/nonexistent" });
const ctx = (r) => (r.stdout ? JSON.parse(r.stdout).hookSpecificOutput.additionalContext : "");

// 1. first build ask in an interactive pane: one line, about the ask, with his count
let dir = scratch();
config(dir, { daily_line: true });
kind(dir, "pane1", "interactive");
let r = run(dir, ask("pane1", BUILD));
assert.equal(r.status, 0);
let c = ctx(r);
assert.ok(c.startsWith("[Clawdacademy coach]"), "a line is shown: " + r.stdout);
assert.ok(/Coach: This ask doesn't say/.test(c) && /1 of 1|0 of 1/.test(c), c);
assert.ok(!c.includes("invoices"), "the line never quotes the ask");
const st = JSON.parse(fs.readFileSync(path.join(dir, "coach-line.json"), "utf8"));
assert.equal(st.shown.length, 1);
assert.ok(!JSON.stringify(st).includes("invoices"), "the ledger keeps booleans, not words");

// 2. a second build ask the same day, in ANOTHER pane: no line, but the ask is counted
kind(dir, "pane2", "interactive");
r = run(dir, ask("pane2", BUILD2));
assert.equal(r.status, 0);
assert.equal(r.stdout, "", "second build ask in 24h gets no line");
assert.equal(JSON.parse(fs.readFileSync(path.join(dir, "coach-line.json"), "utf8")).asks.length, 2);

// 3. quiet state: a non-build prompt never gets a line, even on a fresh day
dir = scratch();
config(dir, { daily_line: true });
kind(dir, "p", "interactive");
assert.equal(run(dir, ask("p", "where did we land on the invoices thing?")).stdout, "");
assert.ok(!fs.existsSync(path.join(dir, "coach-line.json")), "nothing recorded for a non-build prompt");

// 4. the off switch silences it (one command: touch coach-line.off)
dir = scratch();
config(dir, { daily_line: true });
kind(dir, "p", "interactive");
fs.writeFileSync(path.join(dir, "coach-line.off"), "");
assert.equal(run(dir, ask("p", BUILD)).stdout, "", "off file = silent");
// ... and so does coach_off, and so does never having turned it on
config(dir, { daily_line: true, coach_off: true });
fs.unlinkSync(path.join(dir, "coach-line.off"));
assert.equal(run(dir, ask("p", BUILD)).stdout, "", "coach_off = silent");
config(dir, {});
assert.equal(run(dir, ask("p", BUILD)).stdout, "", "default is off");

// 5. never in a headless, subagent or unknown session
dir = scratch();
config(dir, { daily_line: true });
kind(dir, "planted-subagent-0003", "headless");
assert.equal(run(dir, ask("planted-subagent-0003", BUILD)).stdout, "", "headless sid");
assert.equal(run(dir, ask("unknown-sid", BUILD)).stdout, "", "unknown sid (no cache, no transcript)");
kind(dir, "p", "interactive");
assert.equal(run(dir, ask("p", BUILD), { CLAUDE_CODE_ENTRYPOINT: "sdk-cli" }).stdout, "", "sdk entrypoint");
// a harness-typed prompt in an interactive pane
config(dir, { daily_line: true, machine_prompt_prefixes: ["[relay]"] });
assert.equal(run(dir, ask("p", "[relay] " + BUILD)).stdout, "", "configured machine prefix");
assert.equal(run(dir, ask("p", "You are the builder agent. " + BUILD)).stdout, "", "agent bootstrap");

// 6. failures add nothing and delay nothing
dir = scratch();
config(dir, { daily_line: true });
kind(dir, "p", "interactive");
fs.writeFileSync(path.join(dir, "coach-line.json"), "{not json");      // corrupt state
r = run(dir, ask("p", BUILD));
assert.equal(r.status, 0);
assert.ok(r.stdout === "" || ctx(r).startsWith("[Clawdacademy coach]"), "corrupt state: fail-open");
fs.writeFileSync(path.join(dir, "coach-line.lock"), "");                // another session holds the lock
fs.rmSync(path.join(dir, "coach-line.json"), { force: true });
r = run(dir, ask("p", BUILD));
assert.equal(r.status, 0);
assert.equal(r.stdout, "", "lock held: say nothing, never wait");
assert.ok(r.ms < 2000, `returned in ${r.ms}ms`);
r = cp.spawnSync("node", [HOOK], { input: "garbage", env: { ...process.env, CLAWDACADEMY_DIR: dir }, encoding: "utf8" });
assert.equal(r.status, 0);
assert.equal(r.stdout, "", "garbage payload: silent");

// 7. the tool path never reads the event log unless live coaching is on
dir = scratch();
config(dir, { daily_line: true });
kind(dir, "p", "interactive");
fs.mkdirSync(path.join(dir, "events.jsonl"));  // reading it would throw EISDIR
r = run(dir, { hook_event_name: "PreToolUse", session_id: "p", tool_name: "Write", tool_input: {} });
assert.equal(r.status, 0);
assert.equal(r.stdout, "", "observe mode: PreToolUse does nothing");
r = run(dir, { hook_event_name: "Stop", session_id: "p" });
assert.equal(r.stdout, "", "observe mode: Stop does nothing");

console.log("intervene daily line: all assertions pass");
