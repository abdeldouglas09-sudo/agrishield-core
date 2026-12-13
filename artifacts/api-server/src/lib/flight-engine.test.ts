import { test } from "node:test";
import assert from "node:assert/strict";
import http from "http";
import type { AddressInfo } from "net";
import { FlightEngineClient, FlightEngineError, toDashboardTelemetry, trackingModeFor, type EngineDroneStatus } from "./flight-engine";
import { VISION_TOKEN_HEADER, visionEngineToken } from "./vision-engine";

process.env["SESSION_SECRET"] = "test-secret";

function status(over: Partial<EngineDroneStatus> = {}): EngineDroneStatus {
  return {
    enabled: true,
    type: "mavlink",
    telemetry: {
      connected: true, lat: 31.95, lon: 35.93, rel_alt_m: 22, heading_deg: 90, groundspeed_ms: 7.5,
      battery_pct: 81, voltage_v: 15.9, gps_fix: 3, gps_sats: 12, armed: true, mode: "GUIDED",
      home_lat: 31.95, home_lon: 35.93, last_message: "", rc_override: false, mode_source: "agrishield",
    },
    link: { loss_pct: 0 },
    missions: { busy: false, mission: null, cooldown_s: 0, history: [] },
    failsafe: null,
    ...over,
  };
}

/** A stand-in for the Python engine's /api/drone endpoints. */
async function fakeEngine(state: { status: EngineDroneStatus; commands: unknown[]; dispatches: unknown[]; tokens: string[] }) {
  const server = http.createServer((req, res) => {
    state.tokens.push(String(req.headers[VISION_TOKEN_HEADER] ?? ""));
    let body = "";
    req.on("data", (c) => (body += c));
    req.on("end", () => {
      res.setHeader("content-type", "application/json");
      if (req.method === "GET" && req.url === "/api/drone") {
        res.end(JSON.stringify(state.status));
      } else if (req.method === "POST" && req.url === "/api/drone/command") {
        const b = JSON.parse(body);
        state.commands.push(b);
        if (b.command === "disarm") {
          res.statusCode = 409;
          res.end(JSON.stringify({ detail: "drone did not accept 'disarm'" }));
          return;
        }
        res.end(JSON.stringify({ ok: true }));
      } else if (req.method === "POST" && req.url === "/api/drone/dispatch") {
        state.dispatches.push(JSON.parse(body));
        res.end(JSON.stringify({ ok: true, mission: { id: 4, state: "launching" } }));
      } else {
        res.statusCode = 404;
        res.end("{}");
      }
    });
  });
  await new Promise<void>((r) => server.listen(0, "127.0.0.1", r));
  return { server, url: `http://127.0.0.1:${(server.address() as AddressInfo).port}` };
}

test("tracking mode mapping", () => {
  assert.equal(trackingModeFor("RTL", null), "return_home");
  assert.equal(trackingModeFor("BRAKE", null), "hover");
  assert.equal(trackingModeFor("GUIDED", "transit"), "dispatch");
  assert.equal(trackingModeFor("GUIDED", "on_station"), "orbit");
  assert.equal(trackingModeFor("STABILIZE", null), "idle");
});

test("engine telemetry maps to dashboard telemetry", () => {
  const t = toDashboardTelemetry(status())!;
  assert.equal(t.latitude, 31.95);
  assert.equal(t.altitudeM, 22);
  assert.equal(t.batteryPct, 81);
  assert.equal(t.trackingMode, "follow");
  assert.equal(toDashboardTelemetry(status({ telemetry: null })), null);
});

test("polls, forwards commands with the shared token, and reports mission changes", async () => {
  const state = { status: status(), commands: [] as unknown[], dispatches: [] as unknown[], tokens: [] as string[] };
  const { server, url } = await fakeEngine(state);
  const client = new FlightEngineClient(url, 50);
  const seen: string[] = [];
  const telemetry: number[] = [];
  client.on("mission", (m) => seen.push(`${m.id}:${m.state}`));
  client.on("telemetry", (t) => telemetry.push(t.latitude));
  try {
    await client.poll();
    assert.equal(client.reachable, true);
    assert.equal(client.droneConnected, true);
    assert.equal(telemetry.length, 1);
    assert.equal(state.tokens[0], visionEngineToken());

    await client.command("rtl", { reason: "test" });
    assert.deepEqual(state.commands[0], { command: "rtl", reason: "test" });
    await assert.rejects(client.command("disarm"), (e: unknown) => e instanceof FlightEngineError && e.status === 409);

    const r = await client.dispatch({ lat: 1, lon: 2, label: "boar", camera: "c", ref: "ts-dispatch:9", confidence: 0.9, manual: false });
    assert.equal(r.mission.id, 4);

    const mission = { id: 4, state: "transit", reason: "", target: { lat: 1, lon: 2, label: "boar", camera: "c", event_id: "ts-dispatch:9", confidence: 0.9 }, created_at: 0, launched_at: 0, arrived_at: null, ended_at: null, distance_m: 100 };
    state.status = status({ missions: { busy: true, mission, cooldown_s: 0, history: [] } });
    await client.poll();
    await client.poll(); // unchanged state is not re-emitted
    state.status = status({ missions: { busy: false, mission: null, cooldown_s: 0, history: [{ ...mission, state: "completed", ended_at: 10 }] } });
    await client.poll();
    assert.deepEqual(seen, ["4:transit", "4:completed"]);
  } finally {
    client.stop();
    server.close();
  }
});

test("marks the engine unreachable after repeated failures", async () => {
  const client = new FlightEngineClient("http://127.0.0.1:9", 50); // discard port: connection refused
  let flips = 0;
  client.on("reachable", () => flips++);
  for (let i = 0; i < 3; i++) await client.poll();
  assert.equal(client.reachable, false);
  assert.equal(flips, 0, "it was never reachable, so no edge");
  assert.match(client.lastError ?? "", /not reachable/);
  await assert.rejects(client.command("rtl"), (e: unknown) => e instanceof FlightEngineError && e.status === 503);
});
