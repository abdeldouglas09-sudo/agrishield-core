import { Router } from "express";
import { simController } from "../lib/sim-controller";
import {
  UpdateSimConfigBody,
  SetSimWaypointsBody,
} from "@workspace/api-zod";

const router = Router();

router.get("/status", (_req, res) => {
  res.json(simController.getStatus());
});

router.post("/start", (_req, res) => {
  simController.start();
  res.json(simController.getStatus());
});

router.post("/stop", (_req, res) => {
  simController.stop();
  res.json(simController.getStatus());
});

router.get("/config", (_req, res) => {
  res.json(simController.simulator.config);
});

router.put("/config", (req, res) => {
  const body = UpdateSimConfigBody.parse(req.body);
  simController.simulator.updateConfig(body);

  // Propagate detection loop settings
  if (body.detectionLoopEnabled !== undefined) {
    simController.detectionLoop.setEnabled(body.detectionLoopEnabled);
  }
  if (body.detectionIntervalSeconds !== undefined) {
    simController.detectionLoop.setIntervalSeconds(body.detectionIntervalSeconds);
  }

  res.json(simController.simulator.config);
});

router.get("/waypoints", (_req, res) => {
  res.json({ waypoints: simController.simulator.waypoints });
});

router.put("/waypoints", (req, res) => {
  const body = SetSimWaypointsBody.parse(req.body);
  simController.simulator.setWaypoints(
    body.waypoints.map((w) => ({ lat: w.lat, lng: w.lng, altitudeM: w.altitudeM ?? undefined, label: w.label ?? undefined })),
  );
  res.json({ waypoints: simController.simulator.waypoints });
});

export default router;
