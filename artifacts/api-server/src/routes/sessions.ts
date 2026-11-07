import { Router } from "express";
import { db } from "@workspace/db";
import { sessionsTable } from "@workspace/db";
import { eq, desc } from "drizzle-orm";
import { CreateSessionBody, UpdateSessionBody, UpdateSessionParams } from "@workspace/api-zod";

const router = Router();

router.get("/", async (_req, res) => {
  const rows = await db
    .select()
    .from(sessionsTable)
    .orderBy(desc(sessionsTable.startedAt));
  res.json(rows);
});

router.post("/", async (req, res) => {
  const body = CreateSessionBody.parse(req.body);
  const [session] = await db
    .insert(sessionsTable)
    .values({ name: body.name, status: "active", totalDetections: 0, totalHogs: 0 })
    .returning();
  res.status(201).json(session);
});

router.patch("/:id", async (req, res) => {
  const { id } = UpdateSessionParams.parse(req.params);
  const body = UpdateSessionBody.parse(req.body);

  const updates: Partial<typeof sessionsTable.$inferInsert> = {};
  if (body.status) updates.status = body.status;
  if (body.name) updates.name = body.name;
  if (body.status === "ended") updates.endedAt = new Date();

  const [session] = await db
    .update(sessionsTable)
    .set(updates)
    .where(eq(sessionsTable.id, id))
    .returning();

  if (!session) { res.status(404).json({ error: "Session not found" }); return; }
  res.json(session);
});

export default router;
