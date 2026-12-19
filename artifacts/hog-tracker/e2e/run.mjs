// End-to-end check of the dashboard in simulation (safety review item 10).
//
// Starts the Python flight engine (built-in simulated drone, demo mission),
// the api-server (production mode, real Postgres) and the dashboard (Vite),
// then drives a real browser:
//
//   1. login            operator login form, then the app
//   2. origin badge     header says "Simulation" (data_origin from the engine)
//   3. live telemetry   Drone Control shows fresh values (no stale banner)
//   4. refused command  DISARM while airborne -> history row "REJECTED"
//   5. confirmed        HOLD -> row "CONFIRMED" once telemetry shows BRAKE
//   6. engine stops     header "Flight engine offline", telemetry greyed as cached
//   7. engine restarts  badge back to "Simulation", telemetry live again
//   8. api restarts     dashboard WebSocket reconnects and gets telemetry again
//
// Usage (from the repo root, Postgres reachable, schema pushed):
//   DATABASE_URL=postgres://... node artifacts/hog-tracker/e2e/run.mjs
// Needs: python deps of artifacts/vision-engine, `pnpm install`, Chromium + Playwright.
// Simulation only: passing this says nothing about real hardware.

import { spawn, execFileSync } from "node:child_process";
import { createRequire } from "node:module";
import { mkdtempSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve, dirname } from "node:path";
import { fileURLToPath } from "node:url";
import { randomBytes, scryptSync } from "node:crypto";

const require = createRequire(import.meta.url);
let chromium;
try { ({ chromium } = require("playwright")); } catch { ({ chromium } = require("@playwright/test")); }

const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), "../../..");
const ENGINE_DIR = join(ROOT, "artifacts/vision-engine");
const API_DIR = join(ROOT, "artifacts/api-server");
const WEB_DIR = join(ROOT, "artifacts/hog-tracker");
const PY = process.env.PYTHON ?? "python3";
const PORTS = { engine: 18090, api: 18081, web: 15174 };
const SECRET = `e2e-${randomBytes(8).toString("hex")}`;
const PW = "e2e-owner-password";
const tmp = mkdtempSync(join(tmpdir(), "agrishield-e2e-"));

if (!process.env.DATABASE_URL) { console.error("DATABASE_URL is required"); process.exit(2); }

function hash(pw) {
  const salt = randomBytes(16);
  return `scrypt$16384$8$1$${salt.toString("base64")}$${scryptSync(pw, salt, 32, { N: 16384, r: 8, p: 1 }).toString("base64")}`;
}

const baseEnv = {
  ...process.env,
  SESSION_SECRET: SECRET,
  AGRISHIELD_ENV: "production",
  AGRISHIELD_OPERATORS: JSON.stringify([{ username: "abdel", passwordHash: hash(PW), role: "admin", emergency: true }]),
};

const procs = {};
function start(name, cmd, args, opts) {
  const p = spawn(cmd, args, { ...opts, env: { ...baseEnv, ...(opts.env ?? {}) }, stdio: ["ignore", "pipe", "pipe"], detached: true });
  const log = [];
  p.stdout.on("data", (d) => log.push(d.toString()));
  p.stderr.on("data", (d) => log.push(d.toString()));
  p.log = log;
  procs[name] = p;
  return p;
}
function stop(name) {
  const p = procs[name];
  if (p && p.exitCode === null) { try { process.kill(-p.pid, "SIGTERM"); } catch { /* gone */ } }
  delete procs[name];
}
function stopAll() { for (const n of Object.keys(procs)) stop(n); }
process.on("exit", stopAll);
process.on("SIGINT", () => { stopAll(); process.exit(130); });

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
async function until(what, fn, timeoutMs) {
  const end = Date.now() + timeoutMs;
  let last;
  while (Date.now() < end) {
    try { const v = await fn(); if (v) return v; } catch (e) { last = e; }
    await sleep(250);
  }
  throw new Error(`timed out: ${what}${last ? ` (${last.message})` : ""}`);
}
async function httpOk(url) { try { const r = await fetch(url); return r.status < 500; } catch { return false; } }

function startEngine() {
  return start("engine", PY, ["tools/demo_texas_hog_mission.py", "--drone", "sim", "--host", "127.0.0.1",
    "--port", String(PORTS.engine), "--loop", "--linger", "5", "--data", join(tmp, "engine")], { cwd: ENGINE_DIR });
}
function startApi() {
  return start("api", "node", ["--enable-source-maps", "./dist/index.mjs"], {
    cwd: API_DIR,
    env: { PORT: String(PORTS.api), NODE_ENV: "production", VISION_ENGINE_URL: `http://127.0.0.1:${PORTS.engine}` },
  });
}

const results = [];
async function step(name, fn) {
  const t0 = Date.now();
  try {
    await fn();
    results.push({ name, ok: true, ms: Date.now() - t0 });
    console.log(`ok   ${name} (${((Date.now() - t0) / 1000).toFixed(1)} s)`);
  } catch (err) {
    results.push({ name, ok: false, error: err.message });
    console.log(`FAIL ${name}: ${err.message}`);
    throw err;
  }
}

let browser;
try {
  console.log("building api-server...");
  execFileSync("pnpm", ["run", "build"], { cwd: API_DIR, stdio: "ignore", env: process.env });

  startEngine();
  startApi();
  start("web", "pnpm", ["exec", "vite", "--config", "vite.config.ts", "--port", String(PORTS.web), "--strictPort"], {
    cwd: WEB_DIR, env: { PORT: String(PORTS.web), BASE_PATH: "/", API_URL: `http://127.0.0.1:${PORTS.api}` },
  });
  await until("engine API", () => httpOk(`http://127.0.0.1:${PORTS.engine}/api/drone`), 120_000);
  await until("api-server", () => httpOk(`http://127.0.0.1:${PORTS.api}/api/healthz`), 60_000);
  await until("dashboard", () => httpOk(`http://127.0.0.1:${PORTS.web}/`), 60_000);

  browser = await chromium.launch();
  const page = await browser.newPage({ viewport: { width: 1280, height: 900 } });
  const sockets = [];
  page.on("websocket", (ws) => { if (ws.url().includes("/api/ws")) sockets.push({ ws, frames: 0, closed: false }); });
  page.on("websocket", (ws) => {
    const rec = () => sockets.find((s) => s.ws === ws);
    ws.on("framereceived", () => { const s = rec(); if (s) s.frames += 1; });
    ws.on("close", () => { const s = rec(); if (s) s.closed = true; });
  });
  const api = async (path) => page.evaluate(async (p) => (await fetch(p)).json(), path);
  // [text, status, id] of each history row; only rows newer than `after` count.
  const rowStatuses = (after = 0) => page.$$eval('[data-testid="command-row"]', (rows, a) =>
    rows.map((r) => [r.textContent, r.getAttribute("data-status"), Number(r.getAttribute("data-id"))]).filter((x) => x[2] > a), after);
  const lastRowId = async () => Math.max(0, ...(await api("/api/drone/commands/history")).map((c) => c.id));

  await step("login", async () => {
    await page.goto(`http://127.0.0.1:${PORTS.web}/drone`);
    await page.getByPlaceholder("user name").fill("abdel");
    await page.getByPlaceholder("password").fill(PW);
    await page.keyboard.press("Enter");
    await page.getByText("Tactical Drone Control").waitFor({ timeout: 20_000 });
  });

  await step("origin badge says Simulation", async () => {
    await until("badge simulation", async () => (await page.getAttribute('[data-testid="origin-badge"]', "data-origin")) === "simulation", 30_000);
  });

  await step("live telemetry (fresh, drone airborne)", async () => {
    await until("airborne", async () => {
      const s = await api("/api/drone/status");
      return s.cached === false && s.stale === false && (s.altitude ?? 0) > 3;
    }, 180_000);
    await until("no stale banner", async () => (await page.$('[data-testid="telemetry-stale"]')) === null, 10_000);
  });

  await step("refused command shows REJECTED", async () => {
    const after = await lastRowId();
    await page.getByText("DISARM (ON GROUND)").click();
    await until("new rejected row", async () => (await rowStatuses(after)).some(([t, s]) => s === "rejected" && /DISARM/.test(t)), 15_000);
  });

  await step("HOLD is CONFIRMED by telemetry", async () => {
    const after = await lastRowId();
    await page.getByText("HOLD (BRAKE)").click();
    await until("new acknowledged-then-confirmed row", async () =>
      (await rowStatuses(after)).some(([t, s]) => s === "confirmed" && /HOLD/.test(t)), 20_000);
    if (process.env.E2E_SCREENSHOTS) await page.screenshot({ path: join(process.env.E2E_SCREENSHOTS, "commands.png") });
  });

  await step("engine stop: offline badge and cached, greyed telemetry", async () => {
    stop("engine");
    await until("engine process gone", async () => !(await httpOk(`http://127.0.0.1:${PORTS.engine}/api/drone`)), 15_000);
    await until("badge offline", async () => (await page.getAttribute('[data-testid="origin-badge"]', "data-origin")) === "offline", 20_000);
    await page.locator('[data-testid="telemetry-stale"]').waitFor({ timeout: 10_000 });
    const text = await page.textContent('[data-testid="telemetry-stale"]');
    if (!/cached values, last seen/.test(text ?? "")) throw new Error(`banner: ${text}`);
    const s = await api("/api/drone/status");
    if (!(s.cached === true && s.stale === true)) throw new Error(JSON.stringify(s));
    if (process.env.E2E_SCREENSHOTS) await page.screenshot({ path: join(process.env.E2E_SCREENSHOTS, "engine-offline.png") });
  });

  await step("engine restart: live again", async () => {
    startEngine();
    await until("badge simulation", async () => (await page.getAttribute('[data-testid="origin-badge"]', "data-origin")) === "simulation", 120_000);
    await until("fresh status", async () => { const s = await api("/api/drone/status"); return s.cached === false; }, 30_000);
  });

  await step("api-server restart: WebSocket reconnects", async () => {
    await until("first socket open", async () => sockets.length > 0 && sockets.some((s) => !s.closed && s.frames > 0), 20_000);
    const before = sockets.length;
    stop("api");
    await until("socket closed", async () => sockets.every((s) => s.closed), 15_000);
    startApi();
    await until("api back", () => httpOk(`http://127.0.0.1:${PORTS.api}/api/healthz`), 60_000);
    await until("new socket with frames", async () => sockets.length > before && sockets[sockets.length - 1].frames > 0, 30_000);
  });

  console.log(`\n${results.filter((r) => r.ok).length}/${results.length} e2e steps passed`);
} catch (err) {
  console.log(`\n${results.filter((r) => r.ok).length}/${results.length} e2e steps passed; stopped at a failure`);
  for (const [name, p] of Object.entries(procs)) {
    console.log(`--- ${name} log (tail) ---\n${p.log.join("").split("\n").slice(-25).join("\n")}`);
  }
  process.exitCode = 1;
} finally {
  if (browser) await browser.close();
  stopAll();
}
