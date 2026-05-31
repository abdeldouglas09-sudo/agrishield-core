import { pgTable, serial, text, boolean, real, timestamp } from "drizzle-orm/pg-core";
import { createInsertSchema } from "drizzle-zod";
import { z } from "zod/v4";

export const STREAM_TYPES = ["rtsp", "mjpeg", "http_snapshot", "simulated"] as const;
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
  createdAt: timestamp("created_at").notNull().defaultNow(),
});

export const insertCameraSchema = createInsertSchema(camerasTable).omit({ id: true, createdAt: true });
export type InsertCamera = z.infer<typeof insertCameraSchema>;
export type Camera = typeof camerasTable.$inferSelect;
