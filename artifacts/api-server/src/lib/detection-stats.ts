import { db, detectionsTable, sessionsTable } from "@workspace/db";
import { eq, sql } from "drizzle-orm";

export interface DetectionStatsPayload {
  totalDetections: number;
  totalHogsDetected: number;
  detectionRate: number;
  recentDetections: number;
  activeSessions: number;
}

/**
 * Aggregate detection stats.
 *
 * Hog totals use coalesce(new_hog_count, hog_count): vision-engine events report
 * hogs *in view* as hogCount but only *newly tracked* hogs as newHogCount, so a
 * hog that stays on camera is counted exactly once.
 */
export async function computeDetectionStats(): Promise<DetectionStatsPayload> {
  const oneHourAgo = new Date(Date.now() - 60 * 60 * 1000);

  const [row] = await db
    .select({
      total: sql<number>`count(*)`,
      hogDetections: sql<number>`count(*) filter (where ${detectionsTable.hogsDetected})`,
      hogsTotal: sql<number>`coalesce(sum(coalesce(${detectionsTable.newHogCount}, ${detectionsTable.hogCount})) filter (where ${detectionsTable.hogsDetected}), 0)`,
      recent: sql<number>`count(*) filter (where ${detectionsTable.createdAt} >= ${oneHourAgo})`,
    })
    .from(detectionsTable);

  const [activeSessions] = await db
    .select({ count: sql<number>`count(*)` })
    .from(sessionsTable)
    .where(eq(sessionsTable.status, "active"));

  const total = Number(row.total);
  const hogDetTotal = Number(row.hogDetections);
  return {
    totalDetections: total,
    totalHogsDetected: Number(row.hogsTotal),
    detectionRate: total > 0 ? hogDetTotal / total : 0,
    recentDetections: Number(row.recent),
    activeSessions: Number(activeSessions.count),
  };
}

