// Item 1 of the safety review: every dashboard route and the WebSocket need a
// logged-in operator with the right role; production fails closed.
// Before this change every route, including force_disarm, was anonymous.
import { test, before, after } from "node:test";
import assert from "node:assert/strict";
import http from "http";
import type { AddressInfo } from "net";
import { WebSocket } from "ws";

process.env["DATABASE_URL"] ??= "postgres://unused:unused@127.0.0.1:1/unused"; // never queried by these tests
process.env["SESSION_SECRET"] = "test-secret";
process.env["AGRISHIELD_ENV"] = "production";

const { hashPassword, securityProblems, resetAuthCache } = await import("../lib/auth");
process.env["AGRISHIELD_OPERATORS"] = JSON.stringify([
  { username: "abdel", passwordHash: hashPassword("farm-owner-pw"), role: "admin", emergency: true },
  { username: "hand", passwordHash: hashPassword("operator-pw"), role: "operator" },
  { username: "guest", passwordHash: hashPassword("viewer-pw"), role: "viewer" },
]);
resetAuthCache();

const { default: app } = await import("../app");
const { TelemetryBroadcaster } = await import("../lib/telemetry-broadcaster");

let server: http.Server;
let broadcaster: InstanceType<typeof TelemetryBroadcaster>;
let base = "";

before(async () => {
  server = http.createServer(app);
  broadcaster = new TelemetryBroadcaster();
  broadcaster.attach(server);
  await new Promise<void>((r) => server.listen(0, "127.0.0.1", r));
  base = `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
});

after(async () => {
  broadcaster.stop();
  server.closeAllConnections?.();
  server.close();
  const { pool } = await import("@workspace/db");
  await pool.end();
});

const CSRF = { "x-requested-with": "agrishield" };

async function login(username: string, password: string): Promise<string> {
  const r = await fetch(`${base}/api/auth/login`, {
    method: "POST",
    headers: { "content-type": "application/json", ...CSRF },
    body: JSON.stringify({ username, password }),
  });
  assert.equal(r.status, 200, await r.clone().text());
  const cookie = r.headers.get("set-cookie") ?? "";
  assert.match(cookie, /HttpOnly/i);
  assert.match(cookie, /SameSite=Strict/i);
  return cookie.split(";")[0];
}

function post(path: string, cookie: string | null, body: unknown, csrf = true) {
  return fetch(`${base}${path}`, {
    method: "POST",
    headers: { "content-type": "application/json", ...(csrf ? CSRF : {}), ...(cookie ? { cookie } : {}) },
    body: JSON.stringify(body),
  });
}

test("anonymous requests are refused on every flight and data route", async () => {
  assert.equal((await fetch(`${base}/api/healthz`)).status, 200);
  for (const path of ["/api/drone/status", "/api/drone/link", "/api/drone/fleet", "/api/cameras", "/api/detections",
    "/api/dispatches", "/api/sim/status", "/api/drone/commands/history"]) {
    assert.equal((await fetch(`${base}${path}`)).status, 401, path);
  }
  assert.equal((await post("/api/drone/commands", null, { command: "force_disarm" })).status, 401);
  assert.equal((await post("/api/drone/fleet/command", null, { command: "recall_all" })).status, 401);
  assert.equal((await post("/api/sim/start", null, {})).status, 401);
  assert.equal((await post("/api/dispatches/1/cancel", null, {})).status, 401);
});

test("wrong password is refused and a forged cookie is ignored", async () => {
  assert.equal((await post("/api/auth/login", null, { username: "abdel", password: "nope" })).status, 401);
  assert.equal((await post("/api/auth/login", null, { username: "nobody", password: "x" })).status, 401);
  const r = await fetch(`${base}/api/drone/status`, { headers: { cookie: "agrishield_session=eyJ1IjoiYWJkZWwifQ.deadbeef" } });
  assert.equal(r.status, 401);
});

test("viewer can read but cannot command", async () => {
  const c = await login("guest", "viewer-pw");
  const me = await (await fetch(`${base}/api/auth/me`, { headers: { cookie: c } })).json() as { username: string; role: string };
  assert.deepEqual([me.username, me.role], ["guest", "viewer"]);
  assert.equal((await post("/api/drone/commands", c, { command: "rtl" })).status, 403);
  assert.equal((await post("/api/drone/fleet/command", c, { command: "recall_all" })).status, 403);
});

test("state-changing requests need the CSRF header", async () => {
  const c = await login("hand", "operator-pw");
  assert.equal((await post("/api/drone/commands", c, { command: "rtl" }, false)).status, 403);
});

test("operator cannot force-disarm or edit cameras; admin needs the emergency workflow", async () => {
  const op = await login("hand", "operator-pw");
  const r = await post("/api/drone/commands", op, {
    command: "force_disarm", parameters: JSON.stringify({ reason: "test", confirm: "FORCE DISARM" }),
  });
  assert.equal(r.status, 403);
  assert.equal((await post("/api/cameras", op, { name: "x", streamUrl: "rtsp://a" })).status, 403);

  const owner = await login("abdel", "farm-owner-pw");
  const noConfirm = await post("/api/drone/commands", owner, { command: "force_disarm", parameters: JSON.stringify({ reason: "x" }) });
  assert.equal(noConfirm.status, 400);
  const noReason = await post("/api/drone/commands", owner, {
    command: "force_disarm", parameters: JSON.stringify({ confirm: "FORCE DISARM" }),
  });
  assert.equal(noReason.status, 400);
});

test("WebSocket needs a session cookie", async () => {
  const wsBase = base.replace("http", "ws");
  const refused = await new Promise<number>((resolve) => {
    const ws = new WebSocket(`${wsBase}/api/ws`);
    ws.on("unexpected-response", (_req, res) => resolve(res.statusCode ?? 0));
    ws.on("open", () => { ws.close(); resolve(101); });
    ws.on("error", () => resolve(-1));
  });
  assert.equal(refused, 401);
  const c = await login("guest", "viewer-pw");
  const ok = await new Promise<number>((resolve) => {
    const ws = new WebSocket(`${wsBase}/api/ws`, { headers: { cookie: c } });
    ws.on("open", () => { ws.close(); resolve(101); });
    ws.on("unexpected-response", (_req, res) => resolve(res.statusCode ?? 0));
    ws.on("error", () => resolve(-1));
  });
  assert.equal(ok, 101);
});

test("cross-origin browsers are not granted CORS access", async () => {
  const r = await fetch(`${base}/api/healthz`, { headers: { origin: "https://evil.example" } });
  assert.equal(r.headers.get("access-control-allow-origin"), null);
});

test("production configuration problems are reported (server refuses to start)", () => {
  const saved = { s: process.env["SESSION_SECRET"], o: process.env["AGRISHIELD_OPERATORS"] };
  try {
    delete process.env["SESSION_SECRET"];
    delete process.env["AGRISHIELD_OPERATORS"];
    resetAuthCache();
    const problems = securityProblems();
    assert.ok(problems.some((p) => p.includes("SESSION_SECRET")), problems.join("; "));
    assert.ok(problems.some((p) => p.includes("operator")), problems.join("; "));
  } finally {
    process.env["SESSION_SECRET"] = saved.s;
    process.env["AGRISHIELD_OPERATORS"] = saved.o;
    resetAuthCache();
  }
});
