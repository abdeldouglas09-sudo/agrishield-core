import { createHmac, timingSafeEqual } from "crypto";
import type { NextFunction, Request, Response } from "express";

// ─── Vision engine link ───────────────────────────────────────────────────────
//
// The Python vision engine (artifacts/vision-engine) runs YOLO on camera feeds
// and reports hog sightings back to this server over /api/internal/vision/*.
// Both processes derive the same shared token from SESSION_SECRET, so the
// internal routes reject anything that is not the engine.

const TOKEN_CONTEXT = "hog-tracker-vision-engine";
export const VISION_TOKEN_HEADER = "x-vision-token";

/** Base URL of the vision engine as reachable from this process. */
export const VISION_ENGINE_URL = (process.env["VISION_ENGINE_URL"] ?? "http://127.0.0.1:8090").replace(/\/$/, "");

export function visionEngineToken(): string | null {
  const secret = process.env["SESSION_SECRET"];
  if (!secret) return null;
  return createHmac("sha256", secret).update(TOKEN_CONTEXT).digest("hex");
}

export function requireVisionEngine(req: Request, res: Response, next: NextFunction): void {
  const expected = visionEngineToken();
  if (!expected) {
    res.status(503).json({ error: "SESSION_SECRET is not configured; vision engine link disabled" });
    return;
  }
  const given = req.header(VISION_TOKEN_HEADER) ?? "";
  const a = Buffer.from(given);
  const b = Buffer.from(expected);
  if (a.length !== b.length || !timingSafeEqual(a, b)) {
    res.status(401).json({ error: "Invalid vision engine token" });
    return;
  }
  next();
}

/**
 * Grab one raw (unannotated) JPEG frame for a video_file camera from the
 * vision engine: the live frame if the camera is being processed, otherwise a
 * still from the clip.
 */
export async function grabVisionFrame(cameraId: number, streamUrl: string): Promise<Buffer> {
  const url = `${VISION_ENGINE_URL}/api/vision/grab?cameraId=${cameraId}&url=${encodeURIComponent(streamUrl)}`;
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 10000);
  try {
    const resp = await fetch(url, { signal: controller.signal });
    if (!resp.ok) {
      let detail = `HTTP ${resp.status}`;
      try {
        const body = (await resp.json()) as { detail?: string };
        if (body.detail) detail = body.detail;
      } catch { /* not JSON */ }
      throw new Error(`Vision engine could not provide a frame: ${detail}`);
    }
    return Buffer.from(await resp.arrayBuffer());
  } catch (err) {
    if (err instanceof Error && err.name === "AbortError") {
      throw new Error("Vision engine did not respond in time");
    }
    if (err instanceof TypeError) {
      throw new Error("Vision engine is not reachable. Is the Vision Engine service running?");
    }
    throw err;
  } finally {
    clearTimeout(timeout);
  }
}
