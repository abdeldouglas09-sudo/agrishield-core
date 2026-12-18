import { Router } from "express";
import { z } from "zod";
import { and, desc, eq, sql } from "drizzle-orm";
import { db, camerasTable, detectionsTable, sessionsTable } from "@workspace/db";
import { requireVisionEngine } from "../lib/vision-engine";
import { requestDispatch } from "../lib/dispatch-service";
import { scheduleStatsBroadcast } from "../lib/live-updates";
import { simController } from "../lib/sim-controller";
import { logger } from "../lib/logger";
import { openUrl } from "../lib/credentials";

// ─── Internal routes for the Python vision engine ─────────────────────────────
// Mounted at /api/internal/vision. Every request must carry the shared token.

const router = Router();
router.use(requireVisionEngine);

/** Cameras the engine should be processing right now. */
router.get("/sources", async (_req, res) => {
  const rows = await db
    .select()
    .from(camerasTable)
    .where(and(eq(camerasTable.visionEnabled, true), eq(camerasTable.isActive, true)))
    .orderBy(camerasTable.id);

  res.json(
    rows.map((c) => ({
      cameraId: c.id,
      name: c.name,
      streamType: c.streamType,
      streamUrl: openUrl(c.streamUrl),   // sealed at rest (item 10); the engine needs the real URL
      latitude: c.latitude,
      longitude: c.longitude,
      locationLabel: c.locationLabel,
      runId: (c.visionEnabledAt ?? c.createdAt).toISOString(),
    })),
  );
});

const BoxSchema = z.object({
  x: z.number().min(0).max(1),
  y: z.number().min(0).max(1),
  width: z.number().min(0).max(1),
  height: z.number().min(0).max(1),
  label: z.string().max(60),
  confidence: z.number().min(0).max(1),
  trackId: z.number().int().nullable(),
});

const VisionEventBody = z.object({
  cameraId: z.number().int().positive(),
  /** visionEnabledAt of the run that produced the event (stale runs are ignored). */
  runId: z.string().max(64),
  hogsInView: z.number().int().min(0).max(1000),
  newHogs: z.number().int().min(0).max(1000),
  uniqueHogs: z.number().int().min(0),
  confidence: z.number().min(0).max(1),
  boxes: z.array(BoxSchema).max(200),
  imageBase64: z.string().max(4_000_000).nullable(),
  summary: z.string().max(2000),
  dispatch: z
    .object({
      trackId: z.number().int().nullable(),
      confidence: z.number().min(0).max(1),
    })
    .nullable(),
});

/** A batch of tracker output: newly confirmed hogs and/or a dispatch request. */
router.post("/events", async (req, res) => {
  const parsed = VisionEventBody.safeParse(req.body);
  if (!parsed.success) {
    { res.status(400).json({ error: "Invalid vision event", issues: parsed.error.issues.slice(0, 5) }); return; }
  }
  const ev = parsed.data;

  const [camera] = await db.select().from(camerasTable).where(eq(camerasTable.id, ev.cameraId)).limit(1);
  if (!camera) { res.status(404).json({ error: "Camera not found" }); return; }
  const currentRun = (camera.visionEnabledAt ?? camera.createdAt).toISOString();
  if (!camera.visionEnabled || currentRun !== ev.runId) {
    { res.status(409).json({ error: "Vision is not enabled for this camera run" }); return; }
  }

  // Attach to the operator's current session, if one is running.
  const [session] = await db
    .select({ id: sessionsTable.id })
    .from(sessionsTable)
    .where(eq(sessionsTable.status, "active"))
    .orderBy(desc(sessionsTable.startedAt))
    .limit(1);

  const [detection] = await db
    .insert(detectionsTable)
    .values({
      sessionId: session?.id ?? null,
      cameraId: camera.id,
      sourceType: "vision",
      imageBase64: ev.imageBase64,
      hogsDetected: ev.hogsInView > 0 || ev.newHogs > 0,
      hogCount: ev.hogsInView,
      newHogCount: ev.newHogs,
      confidence: ev.confidence,
      boundingBoxes: JSON.stringify(ev.boxes),
      aiAnalysis: ev.summary,
      droneLatitude: camera.latitude,
      droneLongitude: camera.longitude,
    })
    .returning();

  if (session && ev.newHogs > 0) {
    await db
      .update(sessionsTable)
      .set({
        totalDetections: sql`${sessionsTable.totalDetections} + 1`,
        totalHogs: sql`${sessionsTable.totalHogs} + ${ev.newHogs}`,
      })
      .where(eq(sessionsTable.id, session.id));
  }

  if (ev.imageBase64) {
    await db
      .update(camerasTable)
      .set({ lastSnapshotAt: detection.createdAt, lastSnapshotBase64: ev.imageBase64 })
      .where(eq(camerasTable.id, camera.id));
  }

  simController.broadcaster.broadcast("detection", { ...detection, imageBase64: null });
  scheduleStatsBroadcast();

  let dispatch: { id: number; status: string; created: boolean; reason: string | null } | null = null;
  if (ev.dispatch) {
    try {
      const trackLabel = ev.dispatch.trackId != null ? `hog #${ev.dispatch.trackId}` : "hog";
      const outcome = await requestDispatch({
        cameraId: camera.id,
        cameraName: camera.name,
        detectionId: detection.id,
        trackId: ev.dispatch.trackId,
        confidence: ev.dispatch.confidence,
        targetLatitude: camera.latitude,
        targetLongitude: camera.longitude,
        targetLabel: `${camera.locationLabel ?? camera.name}: ${trackLabel}`,
      });
      dispatch = outcome.dispatch
        ? {
            id: outcome.dispatch.id,
            status: outcome.dispatch.status,
            created: outcome.created,
            reason: outcome.created ? outcome.dispatch.statusReason : outcome.reason,
          }
        : null;
    } catch (err) {
      logger.error({ err, cameraId: camera.id }, "Dispatch request failed");
    }
  }

  res.status(201).json({ detectionId: detection.id, dispatch });
});

const SourceStateBody = z.object({
  runId: z.string().max(64),
  state: z.enum(["completed", "error"]),
  message: z.string().max(500).nullable().optional(),
});

/**
 * The engine finished a video file (or gave up on a stream). Video files play
 * once per run, so vision is switched off for the camera; Replay re-enables it.
 */
router.post("/sources/:cameraId/state", async (req, res) => {
  const cameraId = Number(req.params["cameraId"]);
  const parsed = SourceStateBody.safeParse(req.body);
  if (!Number.isInteger(cameraId) || !parsed.success) {
    { res.status(400).json({ error: "Invalid source state" }); return; }
  }
  const { runId, state, message } = parsed.data;

  const [camera] = await db.select().from(camerasTable).where(eq(camerasTable.id, cameraId)).limit(1);
  if (!camera) { res.status(404).json({ error: "Camera not found" }); return; }
  const currentRun = (camera.visionEnabledAt ?? camera.createdAt).toISOString();
  if (currentRun !== runId) { res.json({ ok: true, ignored: true }); return; }

  if (state === "completed" && camera.streamType === "video_file" && camera.visionEnabled) {
    const [updated] = await db
      .update(camerasTable)
      .set({ visionEnabled: false })
      .where(eq(camerasTable.id, cameraId))
      .returning();
    simController.broadcaster.broadcast("camera_updated", {
      id: updated.id,
      visionEnabled: updated.visionEnabled,
      visionEnabledAt: updated.visionEnabledAt?.toISOString() ?? null,
    });
    logger.info({ cameraId }, "Vision test clip finished; vision switched off");
  } else if (state === "error") {
    logger.warn({ cameraId, message }, "Vision engine reported a stream error");
  }
  res.json({ ok: true });
});

export default router;
