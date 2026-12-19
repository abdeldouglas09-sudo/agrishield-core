// Safety review item 10 (dashboard hardening), against a real Postgres
// (DATABASE_URL). Before:
//   * GET/POST/PATCH /api/cameras returned streamUrl with the password in it,
//     and it was stored in plain text;
//   * a failed snapshot answered "HTTP 401 from http://user:password@cam/...";
//   * /api/drone/status served the last DB row (lat, lon, battery) with only
//     isConnected:false when the engine was down, so old values looked live;
//   * a command row said "executed" when the engine only acknowledged it.
import { test, before, after } from "node:test";
import assert from "node:assert/strict";
import http from "http";
import type { AddressInfo } from "net";
import { createHmac } from "crypto";

process.env["SESSION_SECRET"] = "test-secret";
process.env["AGRISHIELD_ENV"] = "production";
process.env["VISION_ENGINE_URL"] = "http://127.0.0.1:1";      // nothing listens: engine unreachable

const { hashPassword, resetAuthCache } = await import("../lib/auth");
process.env["AGRISHIELD_OPERATORS"] = JSON.stringify([
  { username: "abdel", passwordHash: hashPassword("farm-owner-pw"), role: "admin", emergency: true },
  { username: "hand", passwordHash: hashPassword("operator-pw"), role: "operator" },
]);
resetAuthCache();

const { default: app } = await import("../app");
const { db, camerasTable, pool } = await import("@workspace/db");
const { eq } = await import("drizzle-orm");

let server: http.Server;
let base = "";
const created: number[] = [];

before(async () => {
  server = http.createServer(app);
  await new Promise<void>((r) => server.listen(0, "127.0.0.1", r));
  base = `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
});

after(async () => {
  for (const id of created) await db.delete(camerasTable).where(eq(camerasTable.id, id));
  server.closeAllConnections?.();
  server.close();
  await pool.end();
});

const CSRF = { "x-requested-with": "agrishield" };
const SECRET_PW = "Farm@Pass:42";

async function login(username: string, password: string): Promise<string> {
  const r = await fetch(`${base}/api/auth/login`, {
    method: "POST", headers: { "content-type": "application/json", ...CSRF }, body: JSON.stringify({ username, password }),
  });
  assert.equal(r.status, 200);
  return (r.headers.get("set-cookie") ?? "").split(";")[0];
}

function send(method: string, path: string, cookie: string, body?: unknown) {
  return fetch(`${base}${path}`, {
    method, headers: { "content-type": "application/json", ...CSRF, cookie }, body: body === undefined ? undefined : JSON.stringify(body),
  });
}

test("camera passwords never appear in responses and are not stored in plain text", async () => {
  const c = await login("abdel", "farm-owner-pw");
  const url = `http://admin:${SECRET_PW}@127.0.0.1:1/snapshot.jpg`;
  const r = await send("POST", "/api/cameras", c, { name: "gate cam", streamType: "http_snapshot", streamUrl: url });
  assert.equal(r.status, 201);
  const text = await r.text();
  const cam = JSON.parse(text) as { id: number; streamUrl: string; hasCredentials: boolean; streamUrlRedacted: string };
  created.push(cam.id);
  assert.ok(!text.includes("Farm@Pass") && !text.includes("Pass:42"), text);
  assert.equal(cam.hasCredentials, true);
  assert.equal(cam.streamUrl, cam.streamUrlRedacted);

  for (const path of ["/api/cameras", `/api/cameras/${cam.id}`]) {
    const body = await (await send("GET", path, c)).text();
    assert.ok(!body.includes("Farm@Pass") && !body.includes("Pass:42"), path);
  }
  const [row] = await db.select().from(camerasTable).where(eq(camerasTable.id, cam.id));
  assert.ok(!row.streamUrl.includes("Farm@Pass"), "stored in plain text");

  // Editing another field keeps the stored credentials (the redacted URL is never written back).
  const p = await send("PATCH", `/api/cameras/${cam.id}`, c, { name: "gate cam 2", streamUrl: cam.streamUrl });
  assert.equal(p.status, 200);
  assert.ok(!(await p.text()).includes("Farm@Pass"));

  // The engine (shared-token internal route) still gets the real URL to open the stream.
  const token = createHmac("sha256", "test-secret").update("hog-tracker-vision-engine").digest("hex");
  await db.update(camerasTable).set({ visionEnabled: true }).where(eq(camerasTable.id, cam.id));
  const src = await (await fetch(`${base}/api/internal/vision/sources`, { headers: { "x-vision-token": token } })).json() as
    { cameraId: number; streamUrl: string }[];
  assert.equal(src.find((s) => s.cameraId === cam.id)?.streamUrl, url);

  // A failed snapshot must not echo the URL with its password.
  const snap = await send("POST", `/api/cameras/${cam.id}/snapshot`, c, {});
  assert.equal(snap.status, 502);
  const err = await snap.text();
  assert.ok(!err.includes("Farm@Pass") && !err.includes("Pass:42"), err);
});

test("status served from the database is marked cached with its age, origin and stale flag", async () => {
  const c = await login("hand", "operator-pw");
  const s = await (await send("GET", "/api/drone/status", c)).json() as Record<string, unknown>;
  assert.equal(s["cached"], true);
  assert.equal(s["stale"], true);
  assert.ok("ageS" in s && "origin" in s && "fieldAges" in s, JSON.stringify(s));
  const link = await (await send("GET", "/api/drone/link", c)).json() as Record<string, unknown>;
  assert.ok("dataOrigin" in link);
});

test("a command the engine could not take is recorded as failed with its outcome", async () => {
  const c = await login("hand", "operator-pw");
  const r = await send("POST", "/api/drone/commands", c, { command: "rtl" });
  assert.equal(r.status, 502);
  const body = await r.json() as { command: { status: string; outcome: string | null } };
  assert.equal(body.command.status, "failed");
  assert.ok(body.command.outcome);
  const hist = await (await send("GET", "/api/drone/commands/history", c)).json() as { status: string; outcome?: string | null }[];
  assert.ok(hist.length > 0 && "outcome" in hist[0]);
});
