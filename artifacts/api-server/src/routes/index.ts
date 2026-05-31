import { Router, type IRouter } from "express";
import healthRouter from "./health";
import detectionsRouter from "./detections";
import droneRouter from "./drone";
import sessionsRouter from "./sessions";

const router: IRouter = Router();

router.use(healthRouter);
router.use("/detections", detectionsRouter);
router.use("/drone", droneRouter);
router.use("/sessions", sessionsRouter);

export default router;
