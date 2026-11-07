import { EventEmitter } from "events";

// ─── Types ────────────────────────────────────────────────────────────────────

export type FlightPattern = "patrol" | "circle" | "grid" | "hover";

export interface SimWaypoint {
  lat: number;
  lng: number;
  altitudeM?: number;
  label?: string;
}

export interface DroneTelemetry {
  latitude: number;
  longitude: number;
  altitudeM: number;
  speedMs: number;
  headingDeg: number;
  batteryPct: number;
  rollDeg: number;
  pitchDeg: number;
  isTracking: boolean;
  trackingMode: string;
  timestamp: number;
}

/** A target the drone has been sent to by an automatic hog dispatch. */
export interface DispatchTarget {
  dispatchId: number;
  lat: number;
  lng: number;
  label?: string;
}

export interface ActiveDispatch extends DispatchTarget {
  phase: "transit" | "orbit";
  /** Epoch ms when the drone reached the orbit radius (null while in transit). */
  arrivedAt: number | null;
}

export interface SimConfig {
  flightPattern: FlightPattern;
  speedMs: number;
  altitudeM: number;
  circleCenterLat: number | null;
  circleCenterLng: number | null;
  circleRadiusM: number;
  gridOriginLat: number | null;
  gridOriginLng: number | null;
  gridWidthM: number;
  gridHeightM: number;
  gridLaneSpacingM: number;
  detectionLoopEnabled: boolean;
  detectionIntervalSeconds: number;
  batteryDrainRatePerMin: number;
  mavlinkPort: number;
}

// ─── Geo helpers ──────────────────────────────────────────────────────────────

const R = 6371000; // Earth radius metres
const DEG = Math.PI / 180;

function haversineDistance(lat1: number, lng1: number, lat2: number, lng2: number): number {
  const dLat = (lat2 - lat1) * DEG;
  const dLng = (lng2 - lng1) * DEG;
  const a =
    Math.sin(dLat / 2) ** 2 +
    Math.cos(lat1 * DEG) * Math.cos(lat2 * DEG) * Math.sin(dLng / 2) ** 2;
  return 2 * R * Math.asin(Math.sqrt(a));
}

function bearingTo(lat1: number, lng1: number, lat2: number, lng2: number): number {
  const dLng = (lng2 - lng1) * DEG;
  const y = Math.sin(dLng) * Math.cos(lat2 * DEG);
  const x =
    Math.cos(lat1 * DEG) * Math.sin(lat2 * DEG) -
    Math.sin(lat1 * DEG) * Math.cos(lat2 * DEG) * Math.cos(dLng);
  return ((Math.atan2(y, x) / DEG) + 360) % 360;
}

/** Move a point by (distanceM) metres in direction (headingDeg). */
function movePoint(
  lat: number,
  lng: number,
  headingDeg: number,
  distanceM: number
): { lat: number; lng: number } {
  const d = distanceM / R;
  const h = headingDeg * DEG;
  const lat1 = lat * DEG;
  const lng1 = lng * DEG;
  const lat2 = Math.asin(
    Math.sin(lat1) * Math.cos(d) + Math.cos(lat1) * Math.sin(d) * Math.cos(h)
  );
  const lng2 =
    lng1 +
    Math.atan2(
      Math.sin(h) * Math.sin(d) * Math.cos(lat1),
      Math.cos(d) - Math.sin(lat1) * Math.sin(lat2)
    );
  return { lat: lat2 / DEG, lng: ((lng2 / DEG) + 540) % 360 - 180 };
}

// ─── Grid waypoint generator ──────────────────────────────────────────────────

function generateGridWaypoints(
  originLat: number,
  originLng: number,
  widthM: number,
  heightM: number,
  laneSpacingM: number
): SimWaypoint[] {
  const lanes = Math.max(2, Math.floor(heightM / laneSpacingM));
  const points: SimWaypoint[] = [];
  for (let i = 0; i <= lanes; i++) {
    const northM = i * laneSpacingM;
    const pN = movePoint(originLat, originLng, 0, northM);
    const a = movePoint(pN.lat, pN.lng, 90, i % 2 === 0 ? 0 : widthM);
    const b = movePoint(pN.lat, pN.lng, 90, i % 2 === 0 ? widthM : 0);
    points.push({ lat: a.lat, lng: a.lng, label: `Grid ${i}A` });
    points.push({ lat: b.lat, lng: b.lng, label: `Grid ${i}B` });
  }
  return points;
}

// ─── DroneSimulator ───────────────────────────────────────────────────────────

export class DroneSimulator extends EventEmitter {
  private _config: SimConfig;
  private _waypoints: SimWaypoint[] = [];
  private _waypointIndex = 0;
  private _circleAngle = 0; // degrees, for circle pattern
  private _gridWaypoints: SimWaypoint[] = [];
  private _gridIndex = 0;

  private _lat: number;
  private _lng: number;
  private _altM: number;
  private _speedMs: number;
  private _headingDeg: number;
  private _batteryPct: number;
  private _roll = 0;
  private _pitch = 0;
  private _startedAt: Date | null = null;

  private _tickInterval: NodeJS.Timeout | null = null;
  readonly TICK_RATE_HZ = 10;

  // Dispatch mission (overrides the flight pattern until finished)
  private _dispatch: ActiveDispatch | null = null;
  private _orbitAngle = 0;
  /** Minimum transit speed when dashing to a dispatch target (m/s). */
  readonly DISPATCH_SPEED_MS = 16;
  readonly ORBIT_RADIUS_M = 35;
  readonly ORBIT_SPEED_MS = 7;
  readonly ORBIT_DURATION_S = 60;

  constructor(config: SimConfig) {
    super();
    this._config = { ...config };
    // Default start position: Austin, TX
    this._lat = 30.2672;
    this._lng = -97.7431;
    this._altM = config.altitudeM;
    this._speedMs = config.speedMs;
    this._headingDeg = 0;
    this._batteryPct = 100;
    this._waypoints = defaultPatrolWaypoints();
  }

  get config(): SimConfig { return { ...this._config }; }
  get waypoints(): SimWaypoint[] { return [...this._waypoints]; }
  get running(): boolean { return this._tickInterval !== null; }
  get uptimeSeconds(): number {
    return this._startedAt ? (Date.now() - this._startedAt.getTime()) / 1000 : 0;
  }
  get activeDispatch(): ActiveDispatch | null {
    return this._dispatch ? { ...this._dispatch } : null;
  }
  get dispatchSpeedMs(): number {
    return Math.max(this.DISPATCH_SPEED_MS, this._config.speedMs);
  }

  /**
   * Send the drone to a target: dash there, orbit for ORBIT_DURATION_S, then
   * resume the configured flight pattern. Replaces any mission in progress.
   * Emits dispatch_arrived / dispatch_complete / dispatch_aborted.
   */
  dispatchTo(target: DispatchTarget): void {
    if (this._dispatch) {
      this.emit("dispatch_aborted", this._dispatch.dispatchId, "Superseded by a newer dispatch");
    }
    this._dispatch = { ...target, phase: "transit", arrivedAt: null };
  }

  /** Abort the active dispatch (operator recall). Returns the aborted dispatch id. */
  cancelDispatch(): number | null {
    if (!this._dispatch) return null;
    const id = this._dispatch.dispatchId;
    this._dispatch = null;
    return id;
  }

  updateConfig(patch: Partial<SimConfig>): void {
    this._config = { ...this._config, ...patch };
    // Regenerate grid if needed
    if (patch.gridOriginLat != null || patch.gridOriginLng != null ||
        patch.gridWidthM != null || patch.gridHeightM != null || patch.gridLaneSpacingM != null) {
      this._refreshGrid();
    }
  }

  setWaypoints(waypoints: SimWaypoint[]): void {
    this._waypoints = waypoints.length > 0 ? waypoints : defaultPatrolWaypoints();
    this._waypointIndex = 0;
  }

  /** Inject telemetry from an external source (SITL/MAVLink). */
  injectExternalTelemetry(t: Partial<DroneTelemetry>): void {
    if (t.latitude != null) this._lat = t.latitude;
    if (t.longitude != null) this._lng = t.longitude;
    if (t.altitudeM != null) this._altM = t.altitudeM;
    if (t.speedMs != null) this._speedMs = t.speedMs;
    if (t.headingDeg != null) this._headingDeg = t.headingDeg;
    if (t.batteryPct != null) this._batteryPct = t.batteryPct;
    if (t.rollDeg != null) this._roll = t.rollDeg;
    if (t.pitchDeg != null) this._pitch = t.pitchDeg;
  }

  start(): void {
    if (this._tickInterval) return;
    this._startedAt = new Date();
    this._batteryPct = Math.max(this._batteryPct, 20); // reset to at least 20%
    this._refreshGrid();
    const intervalMs = 1000 / this.TICK_RATE_HZ;
    this._tickInterval = setInterval(() => this._tick(), intervalMs);
    this.emit("started");
  }

  stop(): void {
    if (this._tickInterval) {
      clearInterval(this._tickInterval);
      this._tickInterval = null;
    }
    if (this._dispatch) {
      const id = this._dispatch.dispatchId;
      this._dispatch = null;
      this.emit("dispatch_aborted", id, "Simulator stopped");
    }
    this.emit("stopped");
  }

  getTelemetry(): DroneTelemetry {
    return {
      latitude: this._lat,
      longitude: this._lng,
      altitudeM: this._altM,
      speedMs: this._speedMs,
      headingDeg: this._headingDeg,
      batteryPct: this._batteryPct,
      rollDeg: this._roll,
      pitchDeg: this._pitch,
      isTracking: this._dispatch != null || this._config.flightPattern !== "hover",
      trackingMode: this._dispatch
        ? (this._dispatch.phase === "orbit" ? "orbit" : "dispatch")
        : this._config.flightPattern,
      timestamp: Date.now(),
    };
  }

  // ── Private ─────────────────────────────────────────────────────────────────

  private _tick(): void {
    const dt = 1 / this.TICK_RATE_HZ;

    // Battery drain
    const drainPerTick = (this._config.batteryDrainRatePerMin / 60) * dt;
    this._batteryPct = Math.max(0, this._batteryPct - drainPerTick);

    // Low battery: force return home
    if (this._batteryPct < 5 && (this._config.flightPattern !== "hover" || this._dispatch)) {
      this._config.flightPattern = "hover";
      if (this._dispatch) {
        const id = this._dispatch.dispatchId;
        this._dispatch = null;
        this.emit("dispatch_aborted", id, "Low battery");
      }
      this.emit("low_battery", this._batteryPct);
    }

    if (this._dispatch) {
      this._tickDispatch(dt, this._dispatch);
    } else {
      switch (this._config.flightPattern) {
        case "patrol": this._tickPatrol(dt); break;
        case "circle": this._tickCircle(dt); break;
        case "grid":   this._tickGrid(dt); break;
        case "hover":  this._tickHover(dt); break;
      }
    }

    // Altitude drift towards target (climb/descend at 2 m/s)
    const altDiff = this._config.altitudeM - this._altM;
    this._altM += Math.sign(altDiff) * Math.min(Math.abs(altDiff), 2 * dt);

    // Micro vibration noise for realism
    this._roll = (Math.random() - 0.5) * 3;
    this._pitch = (Math.random() - 0.5) * 2;

    this.emit("telemetry", this.getTelemetry());
  }

  private _tickDispatch(dt: number, mission: ActiveDispatch): void {
    if (mission.phase === "transit") {
      const dist = haversineDistance(this._lat, this._lng, mission.lat, mission.lng);
      if (dist <= this.ORBIT_RADIUS_M + 1) {
        mission.phase = "orbit";
        mission.arrivedAt = Date.now();
        // Start the orbit at the drone's current bearing from the target (no jump)
        this._orbitAngle = bearingTo(mission.lat, mission.lng, this._lat, this._lng);
        this.emit("dispatch_arrived", mission.dispatchId);
        return;
      }
      const bearing = bearingTo(this._lat, this._lng, mission.lat, mission.lng);
      const headingDiff = ((bearing - this._headingDeg + 540) % 360) - 180;
      this._headingDeg = (this._headingDeg + Math.sign(headingDiff) * Math.min(Math.abs(headingDiff), 120 * dt) + 360) % 360;
      const speed = this.dispatchSpeedMs;
      const step = Math.min(dist - this.ORBIT_RADIUS_M, speed * dt);
      const newPos = movePoint(this._lat, this._lng, this._headingDeg, Math.max(0, step));
      this._lat = newPos.lat;
      this._lng = newPos.lng;
      this._speedMs = speed;
      return;
    }

    // Orbit the target
    const circumference = 2 * Math.PI * this.ORBIT_RADIUS_M;
    this._orbitAngle = (this._orbitAngle + (this.ORBIT_SPEED_MS / circumference) * 360 * dt) % 360;
    const pos = movePoint(mission.lat, mission.lng, this._orbitAngle, this.ORBIT_RADIUS_M);
    this._lat = pos.lat;
    this._lng = pos.lng;
    this._headingDeg = (this._orbitAngle + 90) % 360;
    this._speedMs = this.ORBIT_SPEED_MS;

    if (mission.arrivedAt != null && Date.now() - mission.arrivedAt >= this.ORBIT_DURATION_S * 1000) {
      const id = mission.dispatchId;
      this._dispatch = null;
      this.emit("dispatch_complete", id);
    }
  }

  private _tickPatrol(dt: number): void {
    if (this._waypoints.length === 0) return;
    const target = this._waypoints[this._waypointIndex % this._waypoints.length];
    const dist = haversineDistance(this._lat, this._lng, target.lat, target.lng);

    if (dist < 5) {
      this._waypointIndex = (this._waypointIndex + 1) % this._waypoints.length;
      this.emit("waypoint_reached", this._waypointIndex);
      return;
    }

    const bearing = bearingTo(this._lat, this._lng, target.lat, target.lng);
    // Smooth heading interpolation (max 60 deg/s turn rate)
    const headingDiff = ((bearing - this._headingDeg + 540) % 360) - 180;
    this._headingDeg = (this._headingDeg + Math.sign(headingDiff) * Math.min(Math.abs(headingDiff), 60 * dt) + 360) % 360;

    const step = Math.min(dist, this._config.speedMs * dt);
    const newPos = movePoint(this._lat, this._lng, this._headingDeg, step);
    this._lat = newPos.lat;
    this._lng = newPos.lng;
    this._speedMs = this._config.speedMs;
  }

  private _tickCircle(dt: number): void {
    const centerLat = this._config.circleCenterLat ?? this._lat;
    const centerLng = this._config.circleCenterLng ?? this._lng;
    const radiusM = Math.max(20, this._config.circleRadiusM);
    const circumference = 2 * Math.PI * radiusM;
    const angularSpeedDeg = (this._config.speedMs / circumference) * 360;

    this._circleAngle = (this._circleAngle + angularSpeedDeg * dt) % 360;
    const pos = movePoint(centerLat, centerLng, this._circleAngle, radiusM);
    const oldLat = this._lat, oldLng = this._lng;
    this._lat = pos.lat;
    this._lng = pos.lng;
    this._headingDeg = (bearingTo(oldLat, oldLng, pos.lat, pos.lng) + 90) % 360;
    this._speedMs = this._config.speedMs;
  }

  private _tickGrid(dt: number): void {
    if (this._gridWaypoints.length === 0) { this._refreshGrid(); return; }
    const target = this._gridWaypoints[this._gridIndex % this._gridWaypoints.length];
    const dist = haversineDistance(this._lat, this._lng, target.lat, target.lng);

    if (dist < 4) {
      this._gridIndex = (this._gridIndex + 1) % this._gridWaypoints.length;
      return;
    }

    const bearing = bearingTo(this._lat, this._lng, target.lat, target.lng);
    const headingDiff = ((bearing - this._headingDeg + 540) % 360) - 180;
    this._headingDeg = (this._headingDeg + Math.sign(headingDiff) * Math.min(Math.abs(headingDiff), 90 * dt) + 360) % 360;
    const step = Math.min(dist, this._config.speedMs * dt);
    const newPos = movePoint(this._lat, this._lng, this._headingDeg, step);
    this._lat = newPos.lat;
    this._lng = newPos.lng;
    this._speedMs = this._config.speedMs;
  }

  private _tickHover(dt: number): void {
    // Gentle drift to simulate wind/GPS noise
    const drift = 0.05 * dt;
    const driftHeading = Math.random() * 360;
    const pos = movePoint(this._lat, this._lng, driftHeading, drift);
    this._lat = pos.lat;
    this._lng = pos.lng;
    this._speedMs = Math.max(0, this._speedMs - 2 * dt);
  }

  private _refreshGrid(): void {
    const oLat = this._config.gridOriginLat ?? this._lat;
    const oLng = this._config.gridOriginLng ?? this._lng;
    this._gridWaypoints = generateGridWaypoints(
      oLat, oLng,
      this._config.gridWidthM,
      this._config.gridHeightM,
      this._config.gridLaneSpacingM
    );
    this._gridIndex = 0;
  }
}

export { haversineDistance };

// ─── Default patrol waypoints (Austin area farmland) ─────────────────────────

export function defaultPatrolWaypoints(): SimWaypoint[] {
  return [
    { lat: 30.2700, lng: -97.7500, label: "WP1 North Gate" },
    { lat: 30.2750, lng: -97.7400, label: "WP2 Northeast" },
    { lat: 30.2720, lng: -97.7300, label: "WP3 East Field" },
    { lat: 30.2650, lng: -97.7350, label: "WP4 Southeast" },
    { lat: 30.2600, lng: -97.7450, label: "WP5 South Field" },
    { lat: 30.2630, lng: -97.7550, label: "WP6 Southwest" },
    { lat: 30.2670, lng: -97.7500, label: "WP7 Home" },
  ];
}

export function defaultSimConfig(): SimConfig {
  return {
    flightPattern: "patrol",
    speedMs: 8,
    altitudeM: 40,
    circleCenterLat: null,
    circleCenterLng: null,
    circleRadiusM: 150,
    gridOriginLat: null,
    gridOriginLng: null,
    gridWidthM: 300,
    gridHeightM: 400,
    gridLaneSpacingM: 50,
    detectionLoopEnabled: false,
    detectionIntervalSeconds: 30,
    batteryDrainRatePerMin: 0.5,
    mavlinkPort: 14550,
  };
}
