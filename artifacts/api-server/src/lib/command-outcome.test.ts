// Safety review item 10: the dashboard shows what a command actually did.
// "accepted by flight engine" is only an acknowledgement; the outcome is
// confirmed only when telemetry shows the requested mode (or disarm).
import { test } from "node:test";
import assert from "node:assert/strict";

const { confirmModes, watchOutcome } = await import("./command-outcome");

test("expected telemetry for each command", () => {
  assert.deepEqual([...confirmModes("rtl")!].sort(), ["LAND", "RTL", "SMART_RTL"]);
  assert.deepEqual([...confirmModes("land")!], ["LAND"]);
  assert.ok(confirmModes("hold")!.has("BRAKE"));
  assert.equal(confirmModes("pause_patrol"), null);
});

test("confirmed when telemetry shows the mode, timed_out when it never does", async () => {
  let mode = "GUIDED";
  setTimeout(() => { mode = "RTL"; }, 50);
  assert.equal(await watchOutcome("rtl", () => ({ mode, armed: true }), { timeoutMs: 1000, pollMs: 10 }), "confirmed");
  assert.equal(await watchOutcome("land", () => ({ mode: "GUIDED", armed: true }), { timeoutMs: 80, pollMs: 10 }), "timed_out");
  assert.equal(await watchOutcome("disarm", () => ({ mode: "GUIDED", armed: false }), { timeoutMs: 80, pollMs: 10 }), "confirmed");
  assert.equal(await watchOutcome("rtl", () => null, { timeoutMs: 50, pollMs: 10 }), "timed_out");
});
