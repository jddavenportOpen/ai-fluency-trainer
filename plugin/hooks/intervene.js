#!/usr/bin/env node
"use strict";
/*
 * Clawdacademy intervention hook (PRD-03) - the coaching baked INTO Claude Code's
 * harness. Claude Code calls this at decision points (PreToolUse / PostToolUse /
 * UserPromptSubmit); it asks trainer-core what to do and either just LOGS it
 * (observe) or emits the CLI hook JSON to act (live).
 *
 * Non-negotiable safety (a nag gets uninstalled and trains nobody):
 *   - The forcing-function rules (PreToolUse / Stop) run only when
 *     config.coach_mode === "live". Otherwise they exit at once: they never read
 *     the event log on the tool path.
 *   - The daily line (UserPromptSubmit) runs only when config.daily_line === true,
 *     and is silenced by `touch ~/.ai-fluency/coach-line.off` (or coach_off).
 *     At most ONE line in 24 hours across every session, shown only right after a
 *     build-shaped ask the person typed, naming which of four sentences the ask
 *     left out and the person's own count for it over 7 days. It reads two small
 *     files, never the event log, and never calls a model.
 *   - Interactive human sessions only (capture.py's kind cache, else the
 *     transcript's entrypoint); agents/headless never get coached.
 *   - Once per session per rule; per-rule + global dismissal honored.
 *   - Fail-open: ANY error exits 0 with no decision. The session is never degraded.
 */
const fs = require("node:fs");
const path = require("node:path");
const os = require("node:os");

const DIR = process.env.CLAWDACADEMY_DIR || process.env.AI_FLUENCY_DIR || path.join(os.homedir(), ".ai-fluency");
const STATE = path.join(DIR, "state");

function readJson(p) { try { return JSON.parse(fs.readFileSync(p, "utf8")); } catch { return null; } }
function writeJson(p, o) { try { fs.mkdirSync(path.dirname(p), { recursive: true }); fs.writeFileSync(p, JSON.stringify(o)); } catch {} }
function today() { return new Date().toISOString().slice(0, 10); }
function nowIso() { return new Date().toISOString(); }
function out(obj) { try { fs.writeSync(1, JSON.stringify(obj)); } catch {} } // sync: exit() follows at once

// Resolve the shared engines in dev checkout OR bundled beside the plugin.
function engine(name) {
  for (const c of [
    path.join(__dirname, "..", "..", name),   // dev: repo/plugin/hooks -> repo/<name>
    path.join(__dirname, "..", name),         // bundled: plugin/<name>
    path.join(__dirname, name),
    path.join(os.homedir(), "code/ai-fluency-trainer", name),
  ]) { try { return require(path.join(c, "index.js")); } catch {} }
  return null;
}

function emit(sid, event, data) {
  try {
    fs.mkdirSync(DIR, { recursive: true });
    fs.appendFileSync(path.join(DIR, "events.jsonl"),
      JSON.stringify({ v: 1, ts: nowIso(), sid, event, data }) + "\n");
  } catch {}
}

// Interactive-only: reuse the kind capture.py already cached per sid; on a cache
// miss (capture.py runs beside this hook, so the first prompt can race it) read
// the transcript's entrypoint the same way capture.py does. Unknown = not coached.
function peekKind(transcript) {
  let fd;
  try {
    fd = fs.openSync(transcript, "r");
    const buf = Buffer.alloc(256 * 1024); // the head only: a resumed transcript can be huge
    const n = fs.readSync(fd, buf, 0, buf.length, 0);
    const head = buf.subarray(0, n).toString("utf8").split("\n", 101);
    for (const line of head) {
      try {
        const ep = JSON.parse(line).entrypoint;
        if (ep) return ep === "cli" ? "interactive" : "headless";
      } catch {}
    }
  } catch {} finally {
    if (fd !== undefined) try { fs.closeSync(fd); } catch {}
  }
  return "unknown";
}
function isInteractive(sid, transcript, cfg) {
  if ((cfg || {}).coach_all_sessions) return true;
  const env = process.env.CLAUDE_CODE_ENTRYPOINT || "";
  if (env && env !== "cli") return false;
  const safe = (String(sid).replace(/[^a-zA-Z0-9._-]/g, "_") || "unknown");
  const k = readJson(path.join(STATE, `kind-${safe}.json`));
  if (k && (k.kind === "interactive" || k.kind === "headless")) return k.kind === "interactive";
  return transcript ? peekKind(transcript) === "interactive" : false;
}

/* ---- the daily line: one shared state file, one lock, across every session ---- */
const LINE_STATE = path.join(DIR, "coach-line.json");
const LINE_LOCK = path.join(DIR, "coach-line.lock");
const LINE_OFF = path.join(DIR, "coach-line.off");
const DAY_MS = 24 * 3600 * 1000;
const WEEK_MS = 7 * DAY_MS;

// Returns the line to show, or null. Records the ask (four booleans and a time,
// never the text) whether or not a line is shown, so the 7-day count is real.
function dailyLine(trainer, prompt, cfg, now = Date.now()) {
  if (cfg.daily_line !== true || cfg.coach_off || fs.existsSync(LINE_OFF)) return null;
  const prefixes = Array.isArray(cfg.machine_prompt_prefixes) ? cfg.machine_prompt_prefixes : [];
  if (!trainer.isBuildAsk(prompt, { machinePrefixes: prefixes })) return null;
  const has = trainer.briefCheck(prompt);
  let fd;
  try { fd = fs.openSync(LINE_LOCK, "wx"); } catch {
    // Another session holds it. Never wait on the prompt path: break a stale
    // lock for next time and say nothing now.
    try { if (now - fs.statSync(LINE_LOCK).mtimeMs > 10000) fs.unlinkSync(LINE_LOCK); } catch {}
    return null;
  }
  try {
    const st = readJson(LINE_STATE) || {};
    const asks = (Array.isArray(st.asks) ? st.asks : []).filter((a) => a && now - Date.parse(a.ts) < WEEK_MS);
    asks.push({ ts: new Date(now).toISOString(), has });
    const shown = (Array.isArray(st.shown) ? st.shown : []).filter((t) => now - Date.parse(t) < 30 * DAY_MS);
    const last = shown.length ? Date.parse(shown[shown.length - 1]) : 0;
    let line = null;
    if (!(now - last < DAY_MS)) {
      line = trainer.dailyLine(has, asks);
      if (line) shown.push(new Date(now).toISOString());
    }
    const tmp = `${LINE_STATE}.tmp.${process.pid}`;
    fs.writeFileSync(tmp, JSON.stringify({ asks, shown }));
    fs.renameSync(tmp, LINE_STATE);
    return line;
  } finally {
    try { fs.closeSync(fd); } catch {}
    try { fs.unlinkSync(LINE_LOCK); } catch {}
  }
}

// Map a decision from trainer-core onto the current CLI's hook-output schema.
// This is the ONE version-pinned shim (fail-open on anything unexpected).
function shim(hook, decision) {
  if (decision.type === "block_tool" && hook === "PreToolUse") {
    return { hookSpecificOutput: { hookEventName: "PreToolUse", permissionDecision: "deny", permissionDecisionReason: decision.reason } };
  }
  if (hook === "Stop") {
    // Stop's documented control is decision:block (force Claude to continue with
    // the reason) - the right lever for "don't finish until you verify".
    return { decision: "block", reason: `[Clawdacademy coach] ${decision.reason}` };
  }
  // UserPromptSubmit / PostToolUse -> a system reminder the model reads (and relays).
  return { hookSpecificOutput: { hookEventName: hook, additionalContext: `[Clawdacademy coach] ${decision.reason}` } };
}

function main() {
  let p = {};
  try { p = JSON.parse(fs.readFileSync(0, "utf8")); } catch { process.exit(0); }
  const hook = p.hook_event_name || "";
  const sid = p.session_id || "unknown";
  const tool = p.tool_name || "";

  const cfg = readJson(path.join(DIR, "config.json")) || {};
  const mode = cfg.coach_mode === "live" ? "live" : "observe"; // safe default
  // Nothing to do on this hook: leave before loading anything.
  if (hook === "UserPromptSubmit" ? cfg.daily_line !== true : mode !== "live") process.exit(0);

  const trainer = engine("trainer-core");
  const core = engine("coach-core");
  if (!trainer || !core) process.exit(0);
  if (!isInteractive(sid, p.transcript_path, cfg)) process.exit(0);

  // The daily line: right after a build-shaped ask, at most once in 24 hours.
  if (hook === "UserPromptSubmit") {
    const line = dailyLine(trainer, p.prompt || "", cfg);
    if (line) {
      emit(sid, "coach_line", { date: today() });
      out({ hookSpecificOutput: { hookEventName: "UserPromptSubmit", additionalContext:
        "[Clawdacademy coach] Show the user this one line, word for word, as the first line of " +
        "your reply, then carry on with their request as you otherwise would. Do not rewrite " +
        `their ask, and do not mention this note again: "Coach: ${line}"` } });
    }
    process.exit(0);
  }

  const events = core.readEvents(path.join(DIR, "events.jsonl")).filter((e) => e.sid === sid);

  // The 3 forcing-function rules.
  const decisions = trainer.evaluate(events, { hook, tool, toolInput: p.tool_input });
  const rlP = path.join(STATE, `trainer-rl-${(String(sid).replace(/[^a-zA-Z0-9._-]/g, "_") || "unknown")}.json`);
  const st = readJson(rlP) || { fired: {}, dismissed: {} };
  const globalDismiss = (readJson(path.join(DIR, "config.json")) || {}).coach_off;
  for (const d of decisions) {
    if (globalDismiss || st.dismissed[d.rule] || st.fired[d.rule]) continue; // once/session + dismissible
    const fired = mode === "live";
    emit(sid, "intervention", { rule: d.rule, dim: d.dim, lesson_id: d.lesson_id, mode, fired });
    if (fired) {
      st.fired[d.rule] = nowIso();
      writeJson(rlP, st);
      out(shim(hook, d.decision)); // one decision per hook invocation
      process.exit(0);
    }
  }
  process.exit(0);
}

if (require.main === module) { try { main(); } catch { process.exit(0); } }
module.exports = { dailyLine, isInteractive };
