import { db, dispatchesTable, droneCommandsTable, type Dispatch } from "@workspace/db";
import { desc, eq, inArray } from "drizzle-orm";
import { simController } from "./sim-controller";
import { haversineDistance } from "./drone-simulator";
import { logger } from "./logger";

// ─── Dispatch service ─────────────────────────────────────────────────────────
//
// Turns high-confidence vision detections into drone missions on the simulator:
//   en_route → on_station (orbiting the target) → completed
// with cancelled (operator recall) and failed (could not fly / aborted) exits.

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
  if (simController.mavlink.isSitlConnected) {
    return failWith("A real autopilot (SITL/MAVLink) is connected. Automatic simulated dispatch is disabled; command the drone manually.");
  }

  if (!simController.isRunning) simController.start();
  const sim = simController.simulator;
  const t = sim.getTelemetry();
  const distanceM = haversineDistance(t.latitude, t.longitude, req.targetLatitude, req.targetLongitude);
  const etaSeconds = Math.max(0, distanceM - sim.ORBIT_RADIUS_M) / sim.dispatchSpeedMs;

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

  await db.insert(droneCommandsTable).values({
    command: "dispatch",
    parameters: JSON.stringify({
      dispatchId: row.id,
      cameraId: req.cameraId,
      latitude: req.targetLatitude,
      longitude: req.targetLongitude,
      confidence: Number(req.confidence.toFixed(3)),
      trackId: req.trackId,
    }),
    status: "executed",
  });

  sim.dispatchTo({
    dispatchId: row.id,
    lat: req.targetLatitude,
    lng: req.targetLongitude,
    label: req.targetLabel ?? undefined,
  });
  broadcast(row);
  logger.info(
    { dispatchId: row.id, cameraId: req.cameraId, confidence: req.confidence, distanceM: Math.round(distanceM) },
    "Drone dispatched to hog sighting",
  );
  return { created: true, dispatch: row };
}

/** Operator recall. Returns null when the dispatch does not exist. */
export async function cancelDispatch(id: number): Promise<{ dispatch: Dispatch | null; conflict: boolean }> {
  const [row] = await db.select().from(dispatchesTable).where(eq(dispatchesTable.id, id)).limit(1);
  if (!row) return { dispatch: null, conflict: false };
  if (!ACTIVE_STATUSES.includes(row.status as (typeof ACTIVE_STATUSES)[number])) {
    return { dispatch: row, conflict: true };
  }
  if (simController.simulator.activeDispatch?.dispatchId === id) {
    simController.simulator.cancelDispatch();
  }
  await db.insert(droneCommandsTable).values({
    command: "recall",
    parameters: JSON.stringify({ dispatchId: id }),
    status: "executed",
  });
  const updated = await setStatus(id, {
    status: "cancelled",
    statusReason: "Recalled by operator",
    completedAt: new Date(),
  });
  return { dispatch: updated, conflict: false };
}

/** Wire simulator mission events to dispatch rows. Call once at startup. */
export function initDispatchService(): void {
  const sim = simController.simulator;

  sim.on("dispatch_arrived", (id: number) => {
    setStatus(id, { status: "on_station", arrivedAt: new Date() }).catch((err) =>
      logger.error({ err, id }, "Failed to mark dispatch on station"),
    );
  });
  sim.on("dispatch_complete", (id: number) => {
    setStatus(id, { status: "completed", completedAt: new Date() }).catch((err) =>
      logger.error({ err, id }, "Failed to complete dispatch"),
    );
  });
  sim.on("dispatch_aborted", (id: number, reason: string) => {
    setStatus(id, { status: "failed", statusReason: reason, completedAt: new Date() }).catch((err) =>
      logger.error({ err, id }, "Failed to mark dispatch aborted"),
    );
  });

  // Missions do not survive a restart: close out anything left in flight.
  db.update(dispatchesTable)
    .set({ status: "failed", statusReason: "API server restarted during the mission", completedAt: new Date() })
    .where(inArray(dispatchesTable.status, [...ACTIVE_STATUSES]))
    .catch((err) => logger.error({ err }, "Failed to close stale dispatches"));
}
