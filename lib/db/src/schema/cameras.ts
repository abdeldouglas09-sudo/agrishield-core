import { pgTable, serial, text, boolean, real, timestamp } from "drizzle-orm/pg-core";
import { createInsertSchema } from "drizzle-zod";
import { z } from "zod/v4";

// video_file: a bundled test clip (streamUrl "sample://<id>") or a local file path, played in real time by the vision engine
export const STREAM_TYPES = ["rtsp", "mjpeg", "http_snapshot", "simulated", "video_file"] as const;
export type StreamType = typeof STREAM_TYPES[number];

export const camerasTable = pgTable("cameras", {
  id: serial("id").primaryKey(),
  name: text("name").notNull(),
  streamUrl: text("stream_url").notNull(),
  streamType: text("stream_type").notNull().default("http_snapshot"),
  latitude: real("latitude"),
  longitude: real("longitude"),
  locationLabel: text("location_label"),
  isActive: boolean("is_active").notNull().default(true),
  notes: text("notes"),
  lastSnapshotAt: timestamp("last_snapshot_at"),
  lastSnapshotBase64: text("last_snapshot_base64"),
  // When true the Python vision engine continuously runs YOLO on this feed.
  visionEnabled: boolean("vision_enabled").notNull().default(false),
  // Bumped every time vision is switched on; the engine restarts its worker when this changes.
  visionEnabledAt: timestamp("vision_enabled_at"),
  createdAt: timestamp("created_at").notNull().defaultNow(),
});

export const insertCameraSchema = createInsertSchema(camerasTable).omit({ id: true, createdAt: true });
export type InsertCamera = z.infer<typeof insertCameraSchema>;
export type Camera = typeof camerasTable.$inferSelect;
