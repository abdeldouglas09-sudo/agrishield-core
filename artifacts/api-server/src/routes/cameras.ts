import { Router } from "express";
import { db, camerasTable, detectionsTable } from "@workspace/db";
import { eq, desc } from "drizzle-orm";
import { captureFrame } from "../lib/camera-service";
import { analyzeImageForHogs } from "../lib/hog-detector";
import { logger } from "../lib/logger";
import { simController } from "../lib/sim-controller";
import { scheduleStatsBroadcast } from "../lib/live-updates";
import { redactUrl, scrubText, sealUrl } from "../lib/credentials";
import {
  CreateCameraBody,
  UpdateCameraBody,
} from "@workspace/api-zod";

const router = Router();

// Safety review item 10: a camera leaves this server only with its stream URL
// redacted (rtsp://admin:***@host/...). The real URL is sealed at rest and
// opened only to grab a frame or for the engine's shared-token route.
type CameraRow = typeof camerasTable.$inferSelect;
function publicCamera(c: CameraRow) {
  const { redacted, hasCredentials } = redactUrl(c.streamUrl);
  return { ...c, streamUrl: redacted, streamUrlRedacted: redacted, hasCredentials };
}

/** A redacted URL echoed back by the dashboard means "keep the stored one". */
function isRedactedEcho(url: string): boolean {
  return /:\/\/([^/@]*:)?\*\*\*@/.test(url) || url.startsWith("(sealed URL");
}

// ── List cameras ──────────────────────────────────────────────────────────────
router.get("/", async (_req, res) => {
  const cameras = await db.select().from(camerasTable).orderBy(camerasTable.id);
  res.json(cameras.map(publicCamera));
});

function broadcastCameraVision(camera: { id: number; visionEnabled: boolean; visionEnabledAt: Date | null }) {
  simController.broadcaster.broadcast("camera_updated", {
    id: camera.id,
    visionEnabled: camera.visionEnabled,
    visionEnabledAt: camera.visionEnabledAt?.toISOString() ?? null,
  });
}

// ── Create camera ─────────────────────────────────────────────────────────────
router.post("/", async (req, res) => {
  const body = CreateCameraBody.parse(req.body);
  if (isRedactedEcho(body.streamUrl)) { res.status(400).json({ error: "streamUrl: give the full URL, not a redacted one" }); return; }
  const [camera] = await db
    .insert(camerasTable)
    .values({ ...body, streamUrl: sealUrl(body.streamUrl), visionEnabledAt: body.visionEnabled ? new Date() : null })
    .returning();
  if (camera.visionEnabled) broadcastCameraVision(camera);
  res.status(201).json(publicCamera(camera));
});

// ── Get camera ────────────────────────────────────────────────────────────────
router.get("/:id", async (req, res) => {
  const id = Number(req.params.id);
  const [camera] = await db.select().from(camerasTable).where(eq(camerasTable.id, id)).limit(1);
  if (!camera) { res.status(404).json({ error: "Camera not found" }); return; }
  res.json(publicCamera(camera));
});

// ── Update camera ─────────────────────────────────────────────────────────────
router.patch("/:id", async (req, res) => {
  const id = Number(req.params.id);
  const body = UpdateCameraBody.parse(req.body);
  const { streamUrl, ...rest } = body;
  const fields = streamUrl === undefined || isRedactedEcho(streamUrl) ? rest : { ...rest, streamUrl: sealUrl(streamUrl) };
  // Every explicit enable starts a fresh vision run (this is how Replay works).
  const patch = body.visionEnabled === true ? { ...fields, visionEnabledAt: new Date() } : fields;
  const [camera] = await db.update(camerasTable).set(patch).where(eq(camerasTable.id, id)).returning();
  if (!camera) { res.status(404).json({ error: "Camera not found" }); return; }
  if (body.visionEnabled !== undefined) broadcastCameraVision(camera);
  res.json(publicCamera(camera));
});

// ── Delete camera ─────────────────────────────────────────────────────────────
router.delete("/:id", async (req, res) => {
  const id = Number(req.params.id);
  await db.delete(camerasTable).where(eq(camerasTable.id, id));
  res.status(204).send();
});

// ── Capture snapshot ──────────────────────────────────────────────────────────
router.post("/:id/snapshot", async (req, res) => {
  const id = Number(req.params.id);
  const [camera] = await db.select().from(camerasTable).where(eq(camerasTable.id, id)).limit(1);
  if (!camera) { res.status(404).json({ error: "Camera not found" }); return; }
  if (!camera.isActive) { res.status(400).json({ error: "Camera is disabled" }); return; }

  try {
    const result = await captureFrame(camera);

    // Persist snapshot so UI can retrieve it later
    await db.update(camerasTable).set({
      lastSnapshotAt: result.capturedAt,
      lastSnapshotBase64: result.imageBase64,
    }).where(eq(camerasTable.id, id));

    res.json({
      cameraId: id,
      imageBase64: result.imageBase64,
      mimeType: result.mimeType,
      capturedAt: result.capturedAt.toISOString(),
      source: result.source,
    });
  } catch (err: any) {
    logger.error({ err, cameraId: id }, "Snapshot capture failed");
    res.status(502).json({ error: scrubText(err.message ?? "Failed to capture frame") });
  }
});

// ── Analyze snapshot for hogs ─────────────────────────────────────────────────
router.post("/:id/analyze", async (req, res) => {
  const id = Number(req.params.id);
  const [camera] = await db.select().from(camerasTable).where(eq(camerasTable.id, id)).limit(1);
  if (!camera) { res.status(404).json({ error: "Camera not found" }); return; }
  if (!camera.isActive) { res.status(400).json({ error: "Camera is disabled" }); return; }

  // Capture frame
  let imageBase64: string;
  let mimeType: string;
  try {
    const result = await captureFrame(camera);
    imageBase64 = result.imageBase64;
    mimeType = result.mimeType;

    await db.update(camerasTable).set({
      lastSnapshotAt: result.capturedAt,
      lastSnapshotBase64: imageBase64,
    }).where(eq(camerasTable.id, id));
  } catch (err: any) {
    logger.error({ err, cameraId: id }, "Frame capture failed before analysis");
    { res.status(502).json({ error: scrubText(err.message ?? "Failed to capture frame") }); return; }
  }

  // Run AI detection
  let detection;
  try {
    const dataUrl = `data:${mimeType};base64,${imageBase64}`;
    detection = await analyzeImageForHogs(dataUrl);
  } catch (err: any) {
    logger.error({ err, cameraId: id }, "AI analysis failed");
    { res.status(502).json({ error: err.message ?? "AI analysis failed" }); return; }
  }

  // Persist detection
  const [saved] = await db.insert(detectionsTable).values({
    cameraId: id,
    sourceType: "camera",
    imageBase64,
    hogsDetected: detection.hogsDetected,
    hogCount: detection.hogCount,
    confidence: detection.confidence,
    boundingBoxes: JSON.stringify(detection.boundingBoxes),
    aiAnalysis: detection.analysis,
    droneLatitude: camera.latitude,
    droneLongitude: camera.longitude,
  }).returning();

  // Broadcast over WebSocket
  simController.broadcaster.broadcast("detection", saved);
  scheduleStatsBroadcast();

  res.json(saved);
});

// ── Camera detection history ───────────────────────────────────────────────────
router.get("/:id/detections", async (req, res) => {
  const id = Number(req.params.id);
  const limit = Math.min(Number(req.query.limit ?? 50), 200);
  const rows = await db.select().from(detectionsTable)
    .where(eq(detectionsTable.cameraId, id))
    .orderBy(desc(detectionsTable.createdAt))
    .limit(limit);
  res.json(rows);
});

export default router;
