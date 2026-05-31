import { DroneSimulator, defaultSimConfig, type DroneTelemetry } from "./drone-simulator";
import { MavLinkBridge } from "./mavlink-bridge";
import { TelemetryBroadcaster } from "./telemetry-broadcaster";
import { DetectionLoop } from "./detection-loop";
import { db } from "@workspace/db";
import { droneStatusTable, detectionsTable } from "@workspace/db";
import { eq, sql } from "drizzle-orm";
import type { Server } from "http";
import { logger } from "./logger";

// ─── SimController singleton ──────────────────────────────────────────────────
//
// Wires together: DroneSimulator → TelemetryBroadcaster → WebSocket clients
//                 MavLinkBridge  → DroneSimulator (when SITL connected)
//                 DetectionLoop  → AI detection run + broadcast

type SimMode = "simulation" | "sitl" | "real";

class SimController {
  readonly simulator: DroneSimulator;
  readonly mavlink: MavLinkBridge;
  readonly broadcaster: TelemetryBroadcaster;
  readonly detectionLoop: DetectionLoop;

  private _mode: SimMode = "simulation";
  private _startedAt: Date | null = null;
  private _dbFlushInterval: NodeJS.Timeout | null = null;
  private _lastTelemetry: DroneTelemetry | null = null;

  constructor() {
    const cfg = defaultSimConfig();
    this.simulator = new DroneSimulator(cfg);
    this.mavlink = new MavLinkBridge(cfg.mavlinkPort);
    this.broadcaster = new TelemetryBroadcaster();
    this.detectionLoop = new DetectionLoop(cfg.detectionIntervalSeconds, cfg.detectionLoopEnabled);
  }

  get mode(): SimMode { return this._mode; }
  get isRunning(): boolean { return this.simulator.running; }

  /** Call once after the HTTP server is created. */
  init(httpServer: Server): void {
    this.broadcaster.attach(httpServer);
    this._wireEvents();
    this._startMavLinkBridge();
  }

  start(): void {
    if (this.simulator.running) return;
    this._startedAt = new Date();
    this.simulator.start();
    this._startDbFlush();
    logger.info("Drone simulator started");
  }

  stop(): void {
    this.simulator.stop();
    this.detectionLoop.stop();
    this._stopDbFlush();
    logger.info("Drone simulator stopped");
  }

  getStatus() {
    const cfg = this.simulator.config;
    return {
      running: this.simulator.running,
      mode: this._mode,
      flightPattern: cfg.flightPattern,
      sitlConnected: this.mavlink.isSitlConnected,
      sitlHost: this.mavlink.remoteInfo?.address ?? null,
      sitlPort: this.mavlink.remoteInfo?.port ?? null,
      mavlinkListening: this.mavlink.isListening,
      mavlinkPort: this.mavlink.port,
      detectionLoopEnabled: this.detectionLoop.enabled,
      detectionIntervalSeconds: this.detectionLoop.intervalSeconds,
      tickRateHz: this.simulator.TICK_RATE_HZ,
      uptimeSeconds: this.simulator.uptimeSeconds,
      wsClientsConnected: this.broadcaster.clientCount,
    };
  }

  // ── Private ─────────────────────────────────────────────────────────────────

  private _wireEvents(): void {
    // Simulator telemetry → DB flush + WS broadcast + detection loop
    this.simulator.on("telemetry", (t: DroneTelemetry) => {
      this._lastTelemetry = t;
      this.broadcaster.broadcastTelemetry(t);
      this.detectionLoop.updateTelemetry(t);
    });

    this.simulator.on("waypoint_reached", (idx: number) => {
      this.broadcaster.broadcast("waypoint_reached", { waypointIndex: idx });
    });

    this.simulator.on("low_battery", (pct: number) => {
      this.broadcaster.broadcast("low_battery", { batteryPct: pct });
      logger.warn({ batteryPct: pct }, "Low battery — simulator hovering");
    });

    // MAVLink → simulator injection (SITL takes over when connected)
    this.mavlink.on("telemetry", (partial: Partial<DroneTelemetry>) => {
      if (this.mavlink.isSitlConnected) {
        this._mode = "sitl";
        this.simulator.injectExternalTelemetry(partial);
      }
    });

    this.mavlink.on("sitl_connected", (info: { address: string; port: number }) => {
      this._mode = "sitl";
      logger.info(info, "SITL connected — switching to MAVLink telemetry");
      this.broadcaster.broadcast("sitl_connected", { host: info.address, port: info.port });
    });

    this.mavlink.on("sitl_disconnected", () => {
      this._mode = "simulation";
      logger.info("SITL disconnected — reverting to simulation");
      this.broadcaster.broadcast("sitl_disconnected", {});
    });

    this.mavlink.on("error", (err: Error) => {
      // Port in use is non-fatal — just log
      logger.warn({ err: err.message }, "MAVLink bridge error");
    });

    this.mavlink.on("listening", (port: number) => {
      logger.info({ port }, "MAVLink UDP bridge listening for SITL");
    });

    // Detection loop → DB write + WS broadcast
    this.detectionLoop.on("scan", async (_event) => {
      const t = this._lastTelemetry;
      if (!t) return;
      try {
        // Store a synthetic detection (no image) to represent a clean scan
        const [det] = await db
          .insert(detectionsTable)
          .values({
            hogsDetected: false,
            hogCount: 0,
            confidence: 0,
            boundingBoxes: "[]",
            aiAnalysis: "Automated scan — no image captured",
            droneLatitude: t.latitude,
            droneLongitude: t.longitude,
            droneAltitude: t.altitudeM,
            targetOffsetX: null,
            targetOffsetY: null,
          })
          .returning();
        this.broadcaster.broadcast("detection", det);
      } catch (err) {
        logger.error({ err }, "Detection loop DB write failed");
      }
    });
  }

  private _startMavLinkBridge(): void {
    try {
      this.mavlink.start();
    } catch (err) {
      logger.warn({ err }, "Could not start MAVLink bridge");
    }
  }

  /** Flush current simulator telemetry to the drone_status table every 2s. */
  private _startDbFlush(): void {
    this._dbFlushInterval = setInterval(async () => {
      const t = this._lastTelemetry;
      if (!t) return;
      try {
        const existing = await db.select({ id: droneStatusTable.id }).from(droneStatusTable).limit(1);
        if (existing.length === 0) return;
        await db.update(droneStatusTable).set({
          latitude: t.latitude,
          longitude: t.longitude,
          altitude: t.altitudeM,
          speed: t.speedMs,
          heading: t.headingDeg,
          isTracking: t.isTracking,
          trackingMode: t.trackingMode,
          lastUpdated: new Date(),
        }).where(eq(droneStatusTable.id, existing[0].id));
      } catch { /* non-fatal */ }
    }, 2000);
  }

  private _stopDbFlush(): void {
    if (this._dbFlushInterval) {
      clearInterval(this._dbFlushInterval);
      this._dbFlushInterval = null;
    }
  }
}

// Singleton export
export const simController = new SimController();
