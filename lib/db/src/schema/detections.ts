import { pgTable, serial, text, integer, boolean, real, timestamp } from "drizzle-orm/pg-core";
import { createInsertSchema } from "drizzle-zod";
import { z } from "zod/v4";

export const detectionsTable = pgTable("detections", {
  id: serial("id").primaryKey(),
  sessionId: integer("session_id"),
  cameraId: integer("camera_id"),
  sourceType: text("source_type").notNull().default("drone"),
  imageBase64: text("image_base64"),
  imageUrl: text("image_url"),
  hogsDetected: boolean("hogs_detected").notNull().default(false),
  hogCount: integer("hog_count").notNull().default(0),
  // Vision-engine events: hogs newly confirmed by the tracker in this event (hogCount = hogs in view).
  // Totals use coalesce(new_hog_count, hog_count) so tracked hogs are only counted once.
  newHogCount: integer("new_hog_count"),
  confidence: real("confidence").notNull().default(0),
  boundingBoxes: text("bounding_boxes").notNull().default("[]"),
  aiAnalysis: text("ai_analysis").notNull().default(""),
  droneLatitude: real("drone_latitude"),
  droneLongitude: real("drone_longitude"),
  droneAltitude: real("drone_altitude"),
  targetOffsetX: real("target_offset_x"),
  targetOffsetY: real("target_offset_y"),
  createdAt: timestamp("created_at").notNull().defaultNow(),
});

export const insertDetectionSchema = createInsertSchema(detectionsTable).omit({ id: true, createdAt: true });
export type InsertDetection = z.infer<typeof insertDetectionSchema>;
export type Detection = typeof detectionsTable.$inferSelect;
