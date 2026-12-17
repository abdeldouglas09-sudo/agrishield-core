import { Router } from "express";
import { db } from "@workspace/db";
import { droneStatusTable, droneCommandsTable } from "@workspace/db";
import { desc, eq } from "drizzle-orm";
import { GetDroneAiQueryParams, SendDroneCommandBody } from "@workspace/api-zod";
import { simController } from "../lib/sim-controller";
import {
  FlightEngineError,
  toDashboardAi,
  toDashboardHealth,
  toDashboardModel,
  trackingModeFor,
  type EngineCommand,
  type FleetCommand,
} from "../lib/flight-engine";
import { logger } from "../lib/logger";

// ─── Drone routes ─────────────────────────────────────────────────────────────
//
// The drone belongs to the Python flight engine. Commands are forwarded to it
// and only recorded here; nothing in this server flies the drone.

const router = Router();

/** Dashboard command → engine command. Legacy names are kept for old clients. */
const ENGINE_COMMANDS: Record<string, EngineCommand> = {
  rtl: "rtl",
  return_home: "rtl",
  land: "land",
  hold: "hold",
  hover: "hold",
  abort: "abort",
  disarm: "disarm",
  force_disarm: "force_disarm",
};

async function ensureDroneStatus() {
  const existing = await db.select().from(droneStatusTable).limit(1);
  if (existing.length === 0) {
    const [status] = await db
      .insert(droneStatusTable)
      .values({
        isConnected: false,
        isTracking: false,
        trackingMode: "idle",
        latitude: null,
        longitude: null,
        altitude: null,
        batteryLevel: null,
        speed: 0,
        heading: 0,
      })
      .returning();
    return status;
  }
  return existing[0];
}

router.get("/status", async (_req, res) => {
  const status = await ensureDroneStatus();
  const engine = simController.engine;
  const s = engine.lastStatus;
  const t = s?.telemetry;
  if (engine.reachable && t) {
    // Live state straight from the engine (the DB row lags by up to 2 s).
    const mission = s.missions?.mission ?? null;
    res.json({
      ...status,
      isConnected: Boolean(t.connected),
      isTracking: mission != null,
      trackingMode: trackingModeFor(t.mode, mission?.state ?? null),
      latitude: t.lat,
      longitude: t.lon,
      altitude: t.rel_alt_m,
      batteryLevel: t.battery_pct,
      speed: t.groundspeed_ms,
      heading: t.heading_deg,
      lastUpdated: new Date(engine.lastOkAt ?? Date.now()).toISOString(),
    });
    return;
  }
  res.json({ ...status, isConnected: false });
});

/** Full flight-engine view: link health, flight mode, pilot override, mission, failsafe. */
router.get("/link", (_req, res) => {
  const engine = simController.engine;
  const s = engine.lastStatus;
  const t = engine.reachable ? s?.telemetry ?? null : null;
  res.json({
    engineReachable: engine.reachable,
    engineUrl: engine.baseUrl,
    engineError: engine.reachable ? null : engine.lastError,
    droneType: engine.reachable ? (s?.type ?? null) : null,
    connected: Boolean(t?.connected),
    armed: t?.armed ?? null,
    mode: t?.mode ?? null,
    modeSource: t?.mode_source ?? null,
    rcOverride: t?.rc_override ?? null,
    landed: t?.landed ?? null,
    sysid: t?.sysid ?? null,
    heartbeatAgeS: t?.heartbeat_age_s ?? null,
    gpsFix: t?.gps_fix ?? null,
    gpsSats: t?.gps_sats ?? null,
    batteryPct: t?.battery_pct ?? null,
    voltageV: t?.voltage_v ?? null,
    batteryTempC: t?.battery_temp_c ?? null,
    windSpeedMs: t?.wind_speed_ms ?? null,
    windDirDeg: t?.wind_dir_deg ?? null,
    lastMessage: t?.last_message || null,
    link: engine.reachable ? (s?.link ?? null) : null,
    mission: engine.reachable ? (s?.missions?.mission ?? null) : null,
    failsafe: engine.reachable ? (s?.failsafe ?? null) : null,
  });
});

/** Tactical AI brain: target, threat ranking, predicted escape, push, tactic, explanation feed. */
router.get("/ai", async (req, res) => {
  const engine = simController.engine;
  const q = GetDroneAiQueryParams.safeParse(req.query);
  const since = q.success ? (q.data.since ?? 0) : 0;
  if (!engine.reachable) {
    res.json(toDashboardAi(null, false));
    return;
  }
  try {
    res.json(toDashboardAi(await engine.ai(since), true));
  } catch (err) {
    // Fall back to the last 2 Hz poll (it carries the latest explanations).
    const cached = engine.lastStatus?.ai ?? null;
    const out = toDashboardAi(cached, engine.reachable);
    out.explanations = out.explanations.filter((e) => e.seq > since);
    logger.debug({ err: err instanceof Error ? err.message : String(err) }, "AI status from cache");
    res.json(out);
  }
});

/** Alert snapshot (JPEG) from the engine, for the AI Command alert list. */
router.get("/snapshots/:day/:name", async (req, res) => {
  const engine = simController.engine;
  const img = engine.reachable ? await engine.snapshot(String(req.params.day), String(req.params.name)) : null;
  if (!img) {
    res.status(404).json({ error: "snapshot not found" });
    return;
  }
  res.setHeader("content-type", "image/jpeg");
  res.setHeader("cache-control", "private, max-age=86400");
  res.end(img);
});

/** Failsafe + resilience: link quality, wind / gusts, battery heat, fence look-ahead, camera / thermal feeds. */
router.get("/health", (_req, res) => {
  const engine = simController.engine;
  res.json(toDashboardHealth(engine.reachable ? engine.lastStatus?.health : null, engine.reachable));
});

/** Detector model, dataset, training and benchmark (precision, recall, false-alarm rate). */
router.get("/model", async (_req, res) => {
  const engine = simController.engine;
  if (!engine.reachable) {
    res.json(toDashboardModel(null, false));
    return;
  }
  try {
    res.json(toDashboardModel(await engine.model(), true));
  } catch (err) {
    const status = err instanceof FlightEngineError ? (err.status === 409 ? 409 : 502) : 502;
    res.status(status).json({ error: err instanceof Error ? err.message : String(err) });
  }
});

router.post("/commands", async (req, res) => {
  const parsed = SendDroneCommandBody.safeParse(req.body);
  if (!parsed.success) {
    res.status(400).json({ error: "Unknown drone command. Use rtl, land, hold, abort, disarm or force_disarm.", issues: parsed.error.issues.slice(0, 3) });
    return;
  }
  const body = parsed.data;
  const engineCmd = ENGINE_COMMANDS[body.command];

  const [command] = await db
    .insert(droneCommandsTable)
    .values({ command: body.command, parameters: body.parameters ?? null, status: "pending" })
    .returning();

  const fail = async (status: number, error: string) => {
    const [row] = await db
      .update(droneCommandsTable)
      .set({ status: "failed" })
      .where(eq(droneCommandsTable.id, command.id))
      .returning();
    res.status(status).json({ error, command: row });
  };

  if (!engineCmd) {
    await fail(409, `"${body.command}" is not a flight-engine command. Use RTL, LAND, HOLD, ABORT or a dispatch.`);
    return;
  }
  try {
    let reason: string | undefined;
    try { reason = (JSON.parse(body.parameters ?? "{}") as { reason?: string }).reason; } catch { /* ignore */ }
    await simController.engine.command(engineCmd, { reason: reason ?? "dashboard operator" });
  } catch (err) {
    const status = err instanceof FlightEngineError ? (err.status === 409 ? 409 : 502) : 502;
    const msg = err instanceof Error ? err.message : String(err);
    logger.warn({ command: body.command, err: msg }, "Drone command failed");
    await fail(status, msg);
    return;
  }
  const [row] = await db
    .update(droneCommandsTable)
    .set({ status: "executed" })
    .where(eq(droneCommandsTable.id, command.id))
    .returning();
  void simController.engine.poll();
  res.json(row);
});

// ─── Fleet (up to 4 drones, run by the Python engine) ─────────────────────────

const FLEET_COMMANDS = new Set<FleetCommand>(["recall_all", "resume", "patrol_now", "rtl", "land", "hold", "clear_fault"]);
const PER_DRONE = new Set<FleetCommand>(["rtl", "land", "hold", "clear_fault"]);

router.get("/fleet", (_req, res) => {
  const engine = simController.engine;
  const fleet = engine.reachable ? (engine.lastStatus?.fleet ?? null) : null;
  res.json({ engineReachable: engine.reachable, enabled: fleet != null, fleet });
});

router.post("/fleet/command", async (req, res) => {
  const body = (req.body ?? {}) as { command?: unknown; drone?: unknown };
  const command = typeof body.command === "string" ? (body.command as FleetCommand) : null;
  const drone = typeof body.drone === "string" && /^[A-Za-z0-9_-]{1,32}$/.test(body.drone) ? body.drone : undefined;
  if (!command || !FLEET_COMMANDS.has(command)) {
    res.status(400).json({ error: `Unknown fleet command. Use ${[...FLEET_COMMANDS].join(", ")}.` });
    return;
  }
  if (PER_DRONE.has(command) && !drone) {
    res.status(400).json({ error: `"${command}" needs a drone id.` });
    return;
  }
  try {
    const out = await simController.engine.fleetCommand(command, drone);
    void simController.engine.poll();
    res.json(out);
  } catch (err) {
    const status = err instanceof FlightEngineError ? (err.status === 409 ? 409 : 502) : 502;
    const msg = err instanceof Error ? err.message : String(err);
    logger.warn({ command, drone, err: msg }, "Fleet command failed");
    res.status(status).json({ error: msg });
  }
});

router.get("/commands/history", async (_req, res) => {
  const commands = await db
    .select()
    .from(droneCommandsTable)
    .orderBy(desc(droneCommandsTable.createdAt))
    .limit(20);
  res.json(commands);
});

export default router;
