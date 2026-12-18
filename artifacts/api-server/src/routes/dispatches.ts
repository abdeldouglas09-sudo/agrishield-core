import { Router } from "express";
import { desc } from "drizzle-orm";
import { db, dispatchesTable } from "@workspace/db";
import { CancelDispatchParams, ListDispatchesQueryParams } from "@workspace/api-zod";
import { cancelDispatch } from "../lib/dispatch-service";
import { actorFor } from "../lib/auth";

const router = Router();

router.get("/", async (req, res) => {
  const query = ListDispatchesQueryParams.parse(req.query);
  const limit = Math.min(Math.max(query.limit ?? 20, 1), 100);
  const rows = await db.select().from(dispatchesTable).orderBy(desc(dispatchesTable.createdAt)).limit(limit);
  res.json(rows);
});

router.post("/:id/cancel", async (req, res) => {
  const { id } = CancelDispatchParams.parse(req.params);
  const { dispatch, conflict, error } = await cancelDispatch(id, actorFor(req.operator!));
  if (!dispatch) { res.status(404).json({ error: "Dispatch not found" }); return; }
  if (error) { res.status(502).json({ error }); return; }
  if (conflict) { res.status(409).json({ error: `Dispatch is already ${dispatch.status}` }); return; }
  res.json(dispatch);
});


export default router;
