import { DroneSimulator, defaultSimConfig, type DroneTelemetry } from "./drone-simulator";
import { FlightEngineClient } from "./flight-engine";
import { TelemetryBroadcaster } from "./telemetry-broadcaster";
import { DetectionLoop } from "./detection-loop";
import { db } from "@workspace/db";
import { droneStatusTable, detectionsTable } from "@workspace/db";
import { eq, sql } from "drizzle-orm";
import type { Server } from "http";
import { logger } from "./logger";

// ─── SimController singleton ──────────────────────────────────────────────────
//
// Wires together: FlightEngineClient → TelemetryBroadcaster → WebSocket clients
//                 DroneSimulator     → TelemetryBroadcaster (UI demo only)
//                 DetectionLoop      → AI detection run + broadcast
//
// The Python engine (artifacts/vision-engine) owns the drone: MAVLink, its own
// simulator, missions and failsafes. This TypeScript DroneSimulator is only a
// UI demo for when the engine is not running; it never flies anything, and it
// is stopped as soon as the engine is reachable.

type SimMode = "simulation" | "engine" | "offline";

class SimController {
  readonly simulator: DroneSimulator;
  readonly engine: FlightEngineClient;
  readonly broadcaster: TelemetryBroadcaster;
  readonly detectionLoop: DetectionLoop;

  private _mode: SimMode = "offline";
  private _startedAt: Date | null = null;
  private _dbFlushInterval: NodeJS.Timeout | null = null;
  private _lastTelemetry: DroneTelemetry | null = null;

  constructor() {
    const cfg = defaultSimConfig();
    this.simulator = new DroneSimulator(cfg);
    this.engine = new FlightEngineClient();
    this.broadcaster = new TelemetryBroadcaster();
    this.detectionLoop = new DetectionLoop(cfg.detectionIntervalSeconds, cfg.detectionLoopEnabled);
  }

  get mode(): SimMode { return this._mode; }
  get isRunning(): boolean { return this.simulator.running; }
  get lastTelemetry(): DroneTelemetry | null { return this._lastTelemetry; }

  /** Call once after the HTTP server is created. */
  init(httpServer: Server): void {
    this.broadcaster.attach(httpServer);
    this._wireEvents();
    this.engine.start();
    this._startDbFlush();
  }

  /** Start the UI demo simulator. Refused while the Python flight engine is reachable. */
  start(): void {
    if (this.simulator.running) return;
    if (this.engine.reachable) {
      logger.warn("Demo simulator not started: the Python flight engine is running and owns the drone");
      return;
    }
    this._startedAt = new Date();
    this.simulator.start();
    this._mode = "simulation";
    logger.info("Demo drone simulator started (UI only)");
  }

  stop(): void {
    this.simulator.stop();
    this.detectionLoop.stop();
    if (this._mode === "simulation") this._mode = "offline";
    logger.info("Demo drone simulator stopped");
  }

  /** Stop everything (tests / shutdown). */
  shutdown(): void {
    this.stop();
    this.engine.stop();
    this._stopDbFlush();
  }

  getStatus() {
    const cfg = this.simulator.config;
    const engine = this.engine.lastStatus;
    return {
      running: this.simulator.running,
      mode: this._mode,
      flightPattern: cfg.flightPattern,
      engineReachable: this.engine.reachable,
      engineUrl: this.engine.baseUrl,
      engineDroneType: this.engine.reachable ? (engine?.type ?? null) : null,
      engineDroneConnected: this.engine.droneConnected,
      engineError: this.engine.reachable ? null : this.engine.lastError,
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

    // Python flight engine → dashboard (the real source of drone state)
    this.engine.on("telemetry", (t: DroneTelemetry) => {
      this._lastTelemetry = t;
      this.broadcaster.broadcastTelemetry(t);
      this.detectionLoop.updateTelemetry(t);
    });

    this.engine.on("reachable", (reachable: boolean) => {
      if (reachable) {
        if (this.simulator.running) {
          logger.info("Python flight engine reachable: stopping the demo simulator");
          this.simulator.stop();
        }
        this._mode = "engine";
        logger.info({ url: this.engine.baseUrl }, "Python flight engine connected");
      } else {
        this._mode = this.simulator.running ? "simulation" : "offline";
        logger.warn({ url: this.engine.baseUrl, err: this.engine.lastError }, "Python flight engine not reachable");
      }
      this.broadcaster.broadcast("engine_status", this.getStatus());
    });

    // Tactical brain reasoning → live feed on the dashboard
    this.engine.on("ai_explain", (e: unknown) => {
      this.broadcaster.broadcast("ai", e);
    });

    this.engine.on("drone_connection", (connected: boolean) => {
      logger.info({ connected }, connected ? "Drone link up (via flight engine)" : "Drone link down (via flight engine)");
      this.broadcaster.broadcast(connected ? "drone_connected" : "drone_lost", this.getStatus());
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

  /** Flush the current drone telemetry (engine or demo sim) to the drone_status table every 2s. */
  private _startDbFlush(): void {
    this._dbFlushInterval = setInterval(async () => {
      const t = this._lastTelemetry;
      if (!t) return;
      const fresh = Date.now() - t.timestamp < 5000;
      try {
        const existing = await db.select({ id: droneStatusTable.id }).from(droneStatusTable).limit(1);
        if (existing.length === 0) return;
        const battery = this.engine.droneConnected ? this.engine.lastStatus?.telemetry?.battery_pct : t.batteryPct;
        await db.update(droneStatusTable).set({
          isConnected: fresh && (this.engine.droneConnected || this.simulator.running),
          batteryLevel: battery ?? null,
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
