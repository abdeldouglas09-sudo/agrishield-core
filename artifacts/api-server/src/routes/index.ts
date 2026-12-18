import { Router, type IRouter, type Request, type Response, type NextFunction } from "express";
import healthRouter from "./health";
import authRouter from "./auth";
import detectionsRouter from "./detections";
import droneRouter from "./drone";
import sessionsRouter from "./sessions";
import simulationRouter from "./simulation";
import camerasRouter from "./cameras";
import dispatchesRouter from "./dispatches";
import internalVisionRouter from "./internal-vision";
import { requireCsrf, requireOperator, hasRole } from "../lib/auth";

const router: IRouter = Router();

router.use(healthRouter);
// Machine-to-machine routes for the Python vision engine (token protected)
router.use("/internal/vision", internalVisionRouter);
// Login / logout / me
router.use("/auth", requireCsrf, authRouter);

// ── Everything below needs a logged-in operator (safety review item 1) ────────
router.use(requireOperator, requireCsrf, roleGate);

router.use("/detections", detectionsRouter);
router.use("/drone", droneRouter);
router.use("/sessions", sessionsRouter);
router.use("/sim", simulationRouter);
router.use("/cameras", camerasRouter);
router.use("/dispatches", dispatchesRouter);

/** Reads: viewer. Changes: operator. Camera configuration: admin.
 * force_disarm has its own emergency checks in routes/drone.ts. */
function roleGate(req: Request, res: Response, next: NextFunction): void {
  const read = req.method === "GET" || req.method === "HEAD";
  const cameraConfig = /^\/cameras(\/\d+)?\/?$/.test(req.path) && !read;
  const need = read ? "viewer" : cameraConfig ? "admin" : "operator";
  if (!hasRole(req.operator, need)) {
    res.status(403).json({ error: `needs the ${need} role` });
    return;
  }
  next();
}

export default router;
