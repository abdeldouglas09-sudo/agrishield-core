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
  type EngineDroneStatus,
  type FleetCommand,
} from "../lib/flight-engine";
import { scrubText } from "../lib/credentials";
import { confirmModes, watchOutcome } from "../lib/command-outcome";
import { logger } from "../lib/logger";
import { randomUUID } from "crypto";
import { EMERGENCY_REAUTH_MS, FORCE_DISARM_PHRASE, actorFor } from "../lib/auth";
import { DEFAULT_TTL_MS } from "../lib/command-envelope";
import { siteId } from "../lib/runtime-env";

// ─── Drone routes ─────────────────────────────────────────────────────────────
//
// The drone belongs to the Python flight engine. Commands are forwarded to it
// and only recorded here; nothing in this server flies the drone.

const router = Router();

/** How long a command waits for telemetry to confirm it (item 10). */
const COMMAND_CONFIRM_MS = Number(process.env["AGRISHIELD_COMMAND_CONFIRM_MS"] ?? 12_000);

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

// Safety review item 10: telemetry is labelled with how old it is and where
// it comes from, so cached or frozen values are never shown as live. Limits
// match the engine's safety.max_*_age_s defaults (item 3).
const AGE_LIMITS_S = { position: 3, battery: 5, gps: 3, poll: 5 };
let lastOrigin: string = "unknown";

type Origin = "simulation" | "sitl" | "real" | "none" | "unknown";
function originOf(s: EngineDroneStatus | null | undefined): Origin {
  if (!s) return "unknown";
  const o = s.data_origin;
  if (o === "simulation" || o === "sitl" || o === "real" || o === "none") return o;
  if (s.type === "sim") return "simulation";
  if (s.type === "off") return "none";
  return "unknown";   // an older engine that does not say whether MAVLink is SITL or a real drone
}

function round1(x: number | null | undefined): number | null {
  return typeof x === "number" && Number.isFinite(x) ? Math.round(x * 10) / 10 : null;
}

router.get("/status", async (_req, res) => {
  const status = await ensureDroneStatus();
  const engine = simController.engine;
  const s = engine.lastStatus;
  const t = s?.telemetry;
  if (engine.reachable && t) {
    // Live state straight from the engine (the DB row lags by up to 2 s).
    const mission = s.missions?.mission ?? null;
    const origin = originOf(s);
    lastOrigin = origin;
    const ageS = round1(((Date.now() - (engine.lastOkAt ?? Date.now())) / 1000));
    const fieldAges = {
      positionS: round1(t.position_age_s), batteryS: round1(t.battery_age_s), gpsS: round1(t.gps_age_s),
      heartbeatS: round1(t.heartbeat_age_s),
    };
    const over = (v: number | null, lim: number) => v !== null && v > lim;
    const stale = !t.connected || over(ageS, AGE_LIMITS_S.poll) || over(fieldAges.positionS, AGE_LIMITS_S.position)
      || over(fieldAges.batteryS, AGE_LIMITS_S.battery) || over(fieldAges.gpsS, AGE_LIMITS_S.gps);
    res.json({
      ...status,
      cached: false,
      stale,
      ageS,
      origin,
      fieldAges,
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
  // Engine down (or no drone): these are the last values written to the
  // database. They are marked cached and stale with their age, never as live.
  const since = engine.lastOkAt ?? (status.lastUpdated ? new Date(status.lastUpdated).getTime() : null);
  res.json({
    ...status,
    isConnected: false,
    cached: true,
    stale: true,
    ageS: since === null ? null : round1((Date.now() - since) / 1000),
    origin: engine.reachable ? originOf(s) : lastOrigin,
    fieldAges: { positionS: null, batteryS: null, gpsS: null, heartbeatS: null },
  });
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
    dataOrigin: engine.reachable ? originOf(s) : lastOrigin,
    controller: engine.reachable ? (s?.controller ?? (s?.enabled ? "standalone" : "off")) : null,
    positionAgeS: t?.position_age_s ?? null,
    batteryAgeS: t?.battery_age_s ?? null,
    gpsAgeS: t?.gps_age_s ?? null,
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
  const op = req.operator!;
  let params: { reason?: unknown; confirm?: unknown } = {};
  try { params = JSON.parse(body.parameters ?? "{}") as typeof params; } catch { /* ignore */ }
  const reason = typeof params.reason === "string" ? params.reason.trim() : "";
  const confirm = typeof params.confirm === "string" ? params.confirm.trim() : "";

  // Safety review item 1: the emergency motor stop is its own workflow.
  if (body.command === "force_disarm") {
    const refuse = (status: number, error: string) => {
      logger.warn({ user: op.username, command: body.command, error }, "Emergency command refused");
      res.status(status).json({ error });
    };
    if (!op.emergency) { refuse(403, "force_disarm needs the emergency grant"); return; }
    if (confirm !== FORCE_DISARM_PHRASE) { refuse(400, `type "${FORCE_DISARM_PHRASE}" to confirm`); return; }
    if (!reason) { refuse(400, "force_disarm needs a reason"); return; }
    if (Date.now() - op.authTimeMs > EMERGENCY_REAUTH_MS) {
      refuse(403, "re-enter your password (POST /api/auth/reauth): force_disarm needs a login from the last 5 minutes");
      return;
    }
    logger.error({ user: op.username, reason }, "EMERGENCY force_disarm requested");
  }

  const commandId = randomUUID();
  const [command] = await db
    .insert(droneCommandsTable)
    .values({
      command: body.command, parameters: body.parameters ?? null, status: "requested",
      operator: op.username, role: op.role, siteId: siteId(), commandId,
      expiresAt: new Date(Date.now() + DEFAULT_TTL_MS),
    })
    .returning();

  const fail = async (status: number, error: string) => {
    // Item 10: "rejected" = the engine / autopilot refused it; "failed" = no answer.
    const [row] = await db
      .update(droneCommandsTable)
      .set({ status: status === 409 || status === 400 || status === 403 ? "rejected" : "failed", outcome: scrubText(error) })
      .where(eq(droneCommandsTable.id, command.id))
      .returning();
    res.status(status).json({ error, command: row });
  };

  if (!engineCmd) {
    await fail(409, `"${body.command}" is not a flight-engine command. Use RTL, LAND, HOLD, ABORT or a dispatch.`);
    return;
  }
  try {
    await simController.engine.command(engineCmd, actorFor(op), {
      reason: reason || `dashboard operator ${op.username}`, confirm: confirm || undefined, commandId,
    });
  } catch (err) {
    const status = err instanceof FlightEngineError ? (err.status === 409 ? 409 : 502) : 502;
    const msg = err instanceof Error ? err.message : String(err);
    logger.warn({ command: body.command, user: op.username, commandId, err: msg }, "Drone command failed");
    await fail(status, msg);
    return;
  }
  const [row] = await db
    .update(droneCommandsTable)
    .set({ status: "acknowledged", outcome: "accepted by the flight engine, waiting for telemetry to confirm" })
    .where(eq(droneCommandsTable.id, command.id))
    .returning();
  void simController.engine.poll();
  res.json(row);
  // Item 10: confirmed only when telemetry shows it (mode or disarm), else timed_out.
  if (confirmModes(engineCmd) || engineCmd === "disarm" || engineCmd === "force_disarm") {
    void (async () => {
      const engine = simController.engine;
      const result = await watchOutcome(engineCmd, () => (engine.reachable ? engine.lastStatus?.telemetry ?? null : null),
        { timeoutMs: COMMAND_CONFIRM_MS });
      const t = engine.lastStatus?.telemetry;
      const outcome = result === "confirmed"
        ? `confirmed by telemetry (mode ${t?.mode ?? "?"}, armed ${t?.armed ?? "?"})`
        : `not confirmed within ${COMMAND_CONFIRM_MS / 1000} s (mode ${t?.mode ?? "unknown"}): check the drone`;
      try {
        await db.update(droneCommandsTable).set({ status: result, outcome }).where(eq(droneCommandsTable.id, command.id));
        simController.broadcaster.broadcast("command_ack", { id: command.id, status: result, outcome });
      } catch (err) {
        logger.error({ err, commandId }, "Could not record the command outcome");
      }
    })();
  }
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
  const op = req.operator!;
  const commandId = randomUUID();
  const audit = async (status: string, outcome: string) => {
    try {
      await db.insert(droneCommandsTable).values({
        command: `fleet:${command}`, parameters: drone ? JSON.stringify({ drone }) : null, status, outcome,
        operator: op.username, role: op.role, siteId: siteId(), commandId, expiresAt: new Date(Date.now() + DEFAULT_TTL_MS),
      });
    } catch (err) {
      logger.error({ err, commandId }, "Could not record the fleet command in the audit table");
    }
  };
  try {
    const out = await simController.engine.fleetCommand(command, actorFor(op), drone, commandId);
    await audit("acknowledged", out.message ?? "accepted by flight engine");
    void simController.engine.poll();
    res.json(out);
  } catch (err) {
    const status = err instanceof FlightEngineError ? (err.status === 409 ? 409 : 502) : 502;
    const msg = err instanceof Error ? err.message : String(err);
    await audit(status === 409 ? "rejected" : "failed", scrubText(msg));
    logger.warn({ command, drone, user: op.username, err: msg }, "Fleet command failed");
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
