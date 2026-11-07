import { pgTable, serial, text, integer, real, timestamp } from "drizzle-orm/pg-core";
import { createInsertSchema } from "drizzle-zod";
import { z } from "zod/v4";

export const DISPATCH_STATUSES = ["en_route", "on_station", "completed", "cancelled", "failed"] as const;
export type DispatchStatus = typeof DISPATCH_STATUSES[number];

/** Drone dispatches triggered automatically by high-confidence vision detections. */
export const dispatchesTable = pgTable("dispatches", {
  id: serial("id").primaryKey(),
  cameraId: integer("camera_id"),
  cameraName: text("camera_name"),
  detectionId: integer("detection_id"),
  trackId: integer("track_id"),
  confidence: real("confidence").notNull(),
  targetLatitude: real("target_latitude").notNull(),
  targetLongitude: real("target_longitude").notNull(),
  targetLabel: text("target_label"),
  status: text("status").notNull().default("en_route"),
  statusReason: text("status_reason"),
  distanceM: real("distance_m"),
  etaSeconds: real("eta_seconds"),
  createdAt: timestamp("created_at").notNull().defaultNow(),
  arrivedAt: timestamp("arrived_at"),
  completedAt: timestamp("completed_at"),
});

export const insertDispatchSchema = createInsertSchema(dispatchesTable).omit({ id: true, createdAt: true });
export type InsertDispatch = z.infer<typeof insertDispatchSchema>;
export type Dispatch = typeof dispatchesTable.$inferSelect;
