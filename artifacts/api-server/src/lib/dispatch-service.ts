import { db, dispatchesTable, droneCommandsTable, type Dispatch } from "@workspace/db";
import { desc, eq, inArray } from "drizzle-orm";
import { simController } from "./sim-controller";
import { haversineDistance } from "./drone-simulator";
import { FlightEngineError, type EngineMission } from "./flight-engine";
import { logger } from "./logger";
import { SYSTEM_ACTOR, type CommandActor } from "./command-envelope";

// ─── Dispatch service ─────────────────────────────────────────────────────────
//
// Turns high-confidence vision detections into drone missions. The mission is
// flown by the Python flight engine (simulated or real drone, whichever it is
// configured for), which also runs every preflight check and failsafe. This
// file only records the dispatch and mirrors the engine's mission state:
//   en_route → on_station (watching the target) → completed
// with cancelled (operator recall) and failed (refused / aborted) exits.

const REF_PREFIX = "ts-dispatch:";
/** GUESS: engine default drone.cruise_speed_ms; only used for the ETA estimate. */
const ENGINE_CRUISE_SPEED_MS = 8;

/** Engine mission state → dashboard dispatch status. */
const MISSION_TO_DISPATCH: Record<string, Dispatch["status"] | null> = {
  queued: "en_route",
  launching: "en_route",
  transit: "en_route",
  on_station: "on_station",
  returning: null, // keep on_station until the engine reports the end
  completed: "completed",
  cancelled: "cancelled",
  failed: "failed",
};

const ACTIVE_STATUSES = ["en_route", "on_station"] as const;

export interface DispatchRequest {
  cameraId: number | null;
  cameraName: string | null;
  detectionId: number | null;
  trackId: number | null;
  confidence: number;
  targetLatitude: number | null;
  targetLongitude: number | null;
  targetLabel: string | null;
}

export type DispatchOutcome =
  | { created: true; dispatch: Dispatch }
  | { created: false; reason: string; dispatch: Dispatch | null };

function broadcast(d: Dispatch): void {
  simController.broadcaster.broadcast("dispatch", d);
}

async function setStatus(
  id: number,
  patch: Partial<typeof dispatchesTable.$inferInsert>,
): Promise<Dispatch | null> {
  const [row] = await db.update(dispatchesTable).set(patch).where(eq(dispatchesTable.id, id)).returning();
  if (row) broadcast(row);
  return row ?? null;
}

export async function getActiveDispatch(): Promise<Dispatch | null> {
  const [row] = await db
    .select()
    .from(dispatchesTable)
    .where(inArray(dispatchesTable.status, [...ACTIVE_STATUSES]))
    .orderBy(desc(dispatchesTable.createdAt))
    .limit(1);
  return row ?? null;
}

/** Create a dispatch and send the simulated drone, unless one is already in progress. */
export async function requestDispatch(req: DispatchRequest): Promise<DispatchOutcome> {
  const active = await getActiveDispatch();
  if (active) {
    return { created: false, reason: `Dispatch #${active.id} already in progress`, dispatch: active };
  }

  const base = {
    cameraId: req.cameraId,
    cameraName: req.cameraName,
    detectionId: req.detectionId,
    trackId: req.trackId,
    confidence: req.confidence,
    targetLabel: req.targetLabel,
  };

  const failWith = async (reason: string): Promise<DispatchOutcome> => {
    const [row] = await db
      .insert(dispatchesTable)
      .values({
        ...base,
        targetLatitude: req.targetLatitude ?? 0,
        targetLongitude: req.targetLongitude ?? 0,
        status: "failed",
        statusReason: reason,
        completedAt: new Date(),
      })
      .returning();
    broadcast(row);
    logger.warn({ dispatchId: row.id, reason }, "Dispatch failed");
    return { created: true, dispatch: row };
  };

  if (req.targetLatitude == null || req.targetLongitude == null) {
    return failWith("Camera has no coordinates. Set a latitude and longitude on the camera to enable dispatch.");
  }
  const engine = simController.engine;
  if (!engine.reachable) {
    return failWith("The AgriShield flight engine (Python) is not reachable, so no drone can be sent.");
  }
  if (!engine.droneConnected) {
    return failWith("The flight engine has no drone link right now (no heartbeat).");
  }

  const t = simController.lastTelemetry;
  const distanceM = t ? haversineDistance(t.latitude, t.longitude, req.targetLatitude, req.targetLongitude) : null;
  const etaSeconds = distanceM != null ? distanceM / ENGINE_CRUISE_SPEED_MS : null;

  const [row] = await db
    .insert(dispatchesTable)
    .values({
      ...base,
      targetLatitude: req.targetLatitude,
      targetLongitude: req.targetLongitude,
      status: "en_route",
      distanceM,
      etaSeconds,
    })
    .returning();

  const params = JSON.stringify({
    dispatchId: row.id,
    cameraId: req.cameraId,
    latitude: req.targetLatitude,
    longitude: req.targetLongitude,
    confidence: Number(req.confidence.toFixed(3)),
    trackId: req.trackId,
  });

  try {
    const res = await engine.dispatch({
      lat: req.targetLatitude,
      lon: req.targetLongitude,
      label: req.targetLabel ?? "hog sighting",
      camera: req.cameraName ?? (req.cameraId != null ? `camera ${req.cameraId}` : "dashboard"),
      ref: `${REF_PREFIX}${row.id}`,
      confidence: Math.max(0, Math.min(1, req.confidence)),
      manual: false,
    });
    await db.insert(droneCommandsTable).values({ command: "dispatch", parameters: params, status: "executed",
      operator: SYSTEM_ACTOR.operator, role: SYSTEM_ACTOR.role });
    broadcast(row);
    logger.info(
      { dispatchId: row.id, missionId: res.mission.id, cameraId: req.cameraId, confidence: req.confidence,
        distanceM: distanceM != null ? Math.round(distanceM) : null },
      "Drone dispatched to hog sighting (flight engine mission)",
    );
    return { created: true, dispatch: row };
  } catch (err) {
    const reason = err instanceof FlightEngineError ? `Flight engine refused: ${err.message}` : `Flight engine error: ${String(err)}`;
    await db.insert(droneCommandsTable).values({ command: "dispatch", parameters: params, status: "failed",
      operator: SYSTEM_ACTOR.operator, role: SYSTEM_ACTOR.role, outcome: reason });
    const failed = await setStatus(row.id, { status: "failed", statusReason: reason, completedAt: new Date() });
    logger.warn({ dispatchId: row.id, reason }, "Dispatch refused by flight engine");
    return { created: true, dispatch: failed ?? row };
  }
}

/** Operator recall. Returns null when the dispatch does not exist. */
export async function cancelDispatch(id: number, actor: CommandActor): Promise<{ dispatch: Dispatch | null; conflict: boolean; error?: string }> {
  const [row] = await db.select().from(dispatchesTable).where(eq(dispatchesTable.id, id)).limit(1);
  if (!row) return { dispatch: null, conflict: false };
  if (!ACTIVE_STATUSES.includes(row.status as (typeof ACTIVE_STATUSES)[number])) {
    return { dispatch: row, conflict: true };
  }
  let recalled = true;
  try {
    await simController.engine.command("recall", actor, { reason: `dispatch ${id} cancelled by ${actor.operator}` });
  } catch (err) {
    // 409 = the engine has no mission running (already ended): still close the row.
    recalled = err instanceof FlightEngineError && err.status === 409;
    if (!recalled) logger.error({ err, id }, "Recall could not reach the flight engine");
  }
  await db.insert(droneCommandsTable).values({
    command: "recall",
    operator: actor.operator,
    role: actor.role,
    parameters: JSON.stringify({ dispatchId: id }),
    status: recalled ? "executed" : "failed",
  });
  if (!recalled) {
    return { dispatch: row, conflict: false, error: "Flight engine not reachable: recall NOT delivered. Use the RC transmitter." };
  }
  const updated = await setStatus(id, {
    status: "cancelled",
    statusReason: "Recalled by operator",
    completedAt: new Date(),
  });
  return { dispatch: updated, conflict: false };
}

/** Mirror flight-engine mission state onto dispatch rows. Call once at startup. */
export function initDispatchService(): void {
  simController.engine.on("mission", (m: EngineMission) => {
    const ref = m.target?.event_id ?? "";
    if (!ref.startsWith(REF_PREFIX)) return; // a mission the engine started itself (its own cameras)
    const id = Number(ref.slice(REF_PREFIX.length));
    const status = MISSION_TO_DISPATCH[m.state];
    if (!Number.isInteger(id) || !status) return;
    const patch: Partial<typeof dispatchesTable.$inferInsert> = { status };
    if (status === "on_station") patch.arrivedAt = new Date((m.arrived_at ?? Date.now() / 1000) * 1000);
    if (status === "completed" || status === "cancelled" || status === "failed") {
      patch.completedAt = new Date((m.ended_at ?? Date.now() / 1000) * 1000);
      if (m.reason) patch.statusReason = m.reason;
    }
    setStatus(id, patch).catch((err) => logger.error({ err, id }, "Failed to mirror engine mission state"));
  });

  // Missions do not survive a restart: close out anything left in flight.
  db.update(dispatchesTable)
    .set({ status: "failed", statusReason: "API server restarted during the mission", completedAt: new Date() })
    .where(inArray(dispatchesTable.status, [...ACTIVE_STATUSES]))
    .catch((err) => logger.error({ err }, "Failed to close stale dispatches"));
}
