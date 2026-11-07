import { computeDetectionStats } from "./detection-stats";
import { simController } from "./sim-controller";
import { logger } from "./logger";

let statsTimer: NodeJS.Timeout | null = null;

/**
 * Push fresh detection stats to every WebSocket client. Calls made within
 * 250 ms of each other are coalesced into a single query + broadcast.
 */
export function scheduleStatsBroadcast(): void {
  if (statsTimer) return;
  statsTimer = setTimeout(async () => {
    statsTimer = null;
    try {
      simController.broadcaster.broadcast("stats", await computeDetectionStats());
    } catch (err) {
      logger.warn({ err }, "Stats broadcast failed");
    }
  }, 250);
}
