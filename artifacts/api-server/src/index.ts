import http from "http";
import app from "./app";
import { logger } from "./lib/logger";
import { simController } from "./lib/sim-controller";
import { initDispatchService } from "./lib/dispatch-service";
import { ensureVisionTestCamera } from "./lib/vision-seed";

const rawPort = process.env["PORT"];

if (!rawPort) {
  throw new Error("PORT environment variable is required but was not provided.");
}

const port = Number(rawPort);

if (Number.isNaN(port) || port <= 0) {
  throw new Error(`Invalid PORT value: "${rawPort}"`);
}

// Create an HTTP server manually so we can attach the WebSocket server to it
const server = http.createServer(app);

// Initialize SimController: attaches WebSocket server + starts MAVLink UDP bridge
simController.init(server);

// Auto-start simulator on boot so the frontend has live data immediately
simController.start();

// Vision engine integration: dispatch missions + a demo test-video camera
initDispatchService();
void ensureVisionTestCamera();

server.listen(port, () => {
  logger.info({ port }, "Server listening");
  logger.info(
    { mavlinkPort: simController.simulator.config.mavlinkPort },
    "MAVLink UDP bridge ready — connect ArduPilot/PX4 SITL to this port"
  );
});

server.on("error", (err: NodeJS.ErrnoException) => {
  logger.error({ err }, "Error listening on port");
  process.exit(1);
});
