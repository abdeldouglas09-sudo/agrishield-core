import { Router } from "express";
import { db } from "@workspace/db";
import { droneStatusTable, droneCommandsTable } from "@workspace/db";
import { desc, eq } from "drizzle-orm";
import { SendDroneCommandBody } from "@workspace/api-zod";

const router = Router();

async function ensureDroneStatus() {
  const existing = await db.select().from(droneStatusTable).limit(1);
  if (existing.length === 0) {
    const [status] = await db
      .insert(droneStatusTable)
      .values({
        isConnected: true,
        isTracking: false,
        trackingMode: "idle",
        latitude: 30.2672,
        longitude: -97.7431,
        altitude: 30,
        batteryLevel: 87,
        speed: 0,
        heading: 0,
      })
      .returning();
    return status;
  }
  return existing[0];
}

router.get("/status", async (_req, res) => {
  const status = await ensureDroneStatus();
  res.json(status);
});

router.post("/commands", async (req, res) => {
  const body = SendDroneCommandBody.parse(req.body);

  const [command] = await db
    .insert(droneCommandsTable)
    .values({
      command: body.command,
      parameters: body.parameters ?? null,
      status: "acknowledged",
    })
    .returning();

  const status = await ensureDroneStatus();

  const updates: Partial<typeof droneStatusTable.$inferInsert> = {
    lastUpdated: new Date(),
  };

  switch (body.command) {
    case "start_tracking":
      updates.isTracking = true;
      updates.trackingMode = "follow";
      break;
    case "stop_tracking":
      updates.isTracking = false;
      updates.trackingMode = "idle";
      break;
    case "hover":
      updates.trackingMode = "hover";
      updates.speed = 0;
      break;
    case "return_home":
      updates.isTracking = false;
      updates.trackingMode = "return_home";
      break;
    case "set_altitude":
      try {
        const params = JSON.parse(body.parameters ?? "{}");
        if (params.altitude) updates.altitude = params.altitude;
      } catch {}
      break;
    case "move_to":
      try {
        const params = JSON.parse(body.parameters ?? "{}");
        if (params.latitude) updates.latitude = params.latitude;
        if (params.longitude) updates.longitude = params.longitude;
      } catch {}
      break;
  }

  await db
    .update(droneStatusTable)
    .set(updates)
    .where(eq(droneStatusTable.id, status.id));

  await db
    .update(droneCommandsTable)
    .set({ status: "executed" })
    .where(eq(droneCommandsTable.id, command.id));

  res.json({ ...command, status: "executed" });
});

router.get("/commands/history", async (_req, res) => {
  const commands = await db
    .select()
    .from(droneCommandsTable)
    .orderBy(desc(droneCommandsTable.createdAt))
    .limit(20);
  res.json(commands);
});

export default router;
