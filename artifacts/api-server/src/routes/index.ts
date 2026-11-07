import { Router, type IRouter } from "express";
import healthRouter from "./health";
import detectionsRouter from "./detections";
import droneRouter from "./drone";
import sessionsRouter from "./sessions";
import simulationRouter from "./simulation";
import camerasRouter from "./cameras";
import dispatchesRouter from "./dispatches";
import internalVisionRouter from "./internal-vision";

const router: IRouter = Router();

router.use(healthRouter);
router.use("/detections", detectionsRouter);
router.use("/drone", droneRouter);
router.use("/sessions", sessionsRouter);
router.use("/sim", simulationRouter);
router.use("/cameras", camerasRouter);
router.use("/dispatches", dispatchesRouter);
// Machine-to-machine routes for the Python vision engine (token protected)
router.use("/internal/vision", internalVisionRouter);

export default router;
