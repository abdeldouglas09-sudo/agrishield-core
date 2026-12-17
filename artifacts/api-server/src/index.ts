import http from "http";
import app from "./app";
import { logger } from "./lib/logger";
import { simController } from "./lib/sim-controller";
import { initDispatchService } from "./lib/dispatch-service";
import { ensureVisionTestCamera } from "./lib/vision-seed";
import { securityProblems } from "./lib/auth";
import { isProduction } from "./lib/runtime-env";

const rawPort = process.env["PORT"];

if (!rawPort) {
  throw new Error("PORT environment variable is required but was not provided.");
}

const port = Number(rawPort);

if (Number.isNaN(port) || port <= 0) {
  throw new Error(`Invalid PORT value: "${rawPort}"`);
}

// Safety review item 1: production fails closed before anything starts.
const problems = securityProblems();
if (problems.length) {
  for (const p of problems) logger.error(p);
  if (isProduction()) {
    logger.error("Refusing to start (AGRISHIELD_ENV=production). See UPGRADE_NOTES.md, section Operator login.");
    process.exit(2);
  }
}
if (!isProduction()) {
  logger.warn("AGRISHIELD_ENV=development: without operator accounts every request is the built-in 'dev' admin");
}

// Create an HTTP server manually so we can attach the WebSocket server to it
const server = http.createServer(app);

// Attach the WebSocket server and start polling the Python flight engine,
// which owns the drone (MAVLink link, simulator, missions, failsafes).
// The TypeScript demo simulator only runs when started from the Simulation page.
simController.init(server);

// Vision engine integration: dispatch missions + a demo test-video camera
initDispatchService();
void ensureVisionTestCamera();

server.listen(port, () => {
  logger.info({ port }, "Server listening");
  logger.info({ flightEngine: simController.engine.baseUrl }, "Drone state comes from the Python flight engine");
});

server.on("error", (err: NodeJS.ErrnoException) => {
  logger.error({ err }, "Error listening on port");
  process.exit(1);
});
