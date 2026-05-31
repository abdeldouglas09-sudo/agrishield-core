import { pgTable, serial, text, boolean, real, timestamp } from "drizzle-orm/pg-core";
import { createInsertSchema } from "drizzle-zod";
import { z } from "zod/v4";

export const droneStatusTable = pgTable("drone_status", {
  id: serial("id").primaryKey(),
  isConnected: boolean("is_connected").notNull().default(false),
  isTracking: boolean("is_tracking").notNull().default(false),
  trackingMode: text("tracking_mode").notNull().default("idle"),
  latitude: real("latitude"),
  longitude: real("longitude"),
  altitude: real("altitude"),
  batteryLevel: real("battery_level"),
  speed: real("speed"),
  heading: real("heading"),
  lastUpdated: timestamp("last_updated").notNull().defaultNow(),
});

export const droneCommandsTable = pgTable("drone_commands", {
  id: serial("id").primaryKey(),
  command: text("command").notNull(),
  parameters: text("parameters"),
  status: text("status").notNull().default("pending"),
  createdAt: timestamp("created_at").notNull().defaultNow(),
});

export const insertDroneCommandSchema = createInsertSchema(droneCommandsTable).omit({ id: true, createdAt: true });
export type InsertDroneCommand = z.infer<typeof insertDroneCommandSchema>;
export type DroneCommand = typeof droneCommandsTable.$inferSelect;
export type DroneStatus = typeof droneStatusTable.$inferSelect;
