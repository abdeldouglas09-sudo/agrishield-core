import { db, camerasTable } from "@workspace/db";
import { eq } from "drizzle-orm";
import { logger } from "./logger";

/**
 * Make sure there is at least one test-video camera so the vision pipeline can
 * be demonstrated without real hardware. It plays once on first boot; use
 * Replay on the AI Vision page to run it again.
 */
export async function ensureVisionTestCamera(): Promise<void> {
  try {
    const existing = await db
      .select({ id: camerasTable.id })
      .from(camerasTable)
      .where(eq(camerasTable.streamType, "video_file"))
      .limit(1);
    if (existing.length > 0) return;

    const [camera] = await db
      .insert(camerasTable)
      .values({
        name: "Test Feed - North Pasture",
        streamType: "video_file",
        streamUrl: "sample://sounder-field",
        latitude: 30.2745,
        longitude: -97.7335,
        locationLabel: "North Pasture",
        isActive: true,
        visionEnabled: true,
        visionEnabledAt: new Date(),
        notes:
          'Bundled test clip "Wild boars in Berlin-Spandau" by Leonhard Lenz, CC BY-SA 4.0 (Wikimedia Commons).',
      })
      .returning();
    logger.info({ cameraId: camera.id }, "Seeded vision test camera");
  } catch (err) {
    logger.warn({ err }, "Could not seed vision test camera");
  }
}
