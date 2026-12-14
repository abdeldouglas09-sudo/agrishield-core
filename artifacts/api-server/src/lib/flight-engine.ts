import { EventEmitter } from "events";
import type { DroneTelemetry } from "./drone-simulator";
import { VISION_ENGINE_URL, VISION_TOKEN_HEADER, visionEngineToken } from "./vision-engine";

// ─── Flight engine client ─────────────────────────────────────────────────────
//
// The Python engine (artifacts/vision-engine) owns the drone: MAVLink link,
// simulator, missions and failsafes. This server only displays its state and
// forwards operator commands. Nothing in TypeScript speaks MAVLink.
//
//   GET  {VISION_ENGINE_URL}/api/drone           polled at 2 Hz
//   POST {VISION_ENGINE_URL}/api/drone/command   rtl | land | hold | abort | recall | disarm | force_disarm | set_mode
//   POST {VISION_ENGINE_URL}/api/drone/dispatch  fly to a target (a mission on the engine)
//
// Events: "telemetry"(DroneTelemetry), "status"(EngineDroneStatus),
//         "reachable"(boolean), "drone_connection"(boolean), "mission"(EngineMission)

export type EngineCommand = "rtl" | "land" | "hold" | "abort" | "recall" | "disarm" | "force_disarm" | "set_mode";

/** Telemetry as the Python engine reports it (agrishield/vehicle.py Telemetry). */
export interface EngineTelemetry {
  connected: boolean;
  lat: number | null;
  lon: number | null;
  rel_alt_m: number;
  heading_deg: number;
  groundspeed_ms: number;
  battery_pct: number | null;
  voltage_v: number | null;
  gps_fix: number;
  gps_sats: number;
  armed: boolean;
  mode: string;
  home_lat: number | null;
  home_lon: number | null;
  last_message: string;
  sysid?: number | null;
  link_ok?: boolean;
  heartbeat_age_s?: number | null;
  mode_source?: string;
  rc_override?: boolean;
  landed?: boolean | null;
  battery_temp_c?: number | null;
  wind_speed_ms?: number | null;
  wind_dir_deg?: number | null;
}

export interface EngineMission {
  id: number;
  state: string;
  reason: string;
  target: { lat: number; lon: number; label: string; camera: string; event_id: string | null; confidence: number };
  created_at: number;
  launched_at: number | null;
  arrived_at: number | null;
  ended_at: number | null;
  distance_m: number | null;
}

export interface EngineDroneStatus {
  enabled: boolean;
  type: "sim" | "mavlink" | "off";
  telemetry: EngineTelemetry | null;
  link: Record<string, unknown> | null;
  missions: { busy: boolean; mission: EngineMission | null; cooldown_s: number; history: EngineMission[] } | null;
  failsafe: Record<string, unknown> | null;
  /** Multi-drone fleet (fleet.enabled in the engine config), null when off. */
  fleet?: EngineFleetStatus | null;
}

export interface EngineFleetDrone {
  id: string;
  state: string;
  sector: string | null;
  arc: string | null;
  note: string;
  battery_pct: number | null;
  lat: number | null;
  lon: number | null;
  alt_m: number;
  mode: string;
  connected: boolean;
  armed?: boolean;
}

export interface EngineFleetStatus {
  running: boolean;
  mode: "perimeter" | "sectors";
  interval_min?: number;
  next_patrol_in_s?: number | null;
  weather: string;
  home: [number, number];
  boundary: [number, number][];
  drones: EngineFleetDrone[];
  herd: { lat: number; lon: number; drones: string[]; push_deg: number | null } | null;
  events?: { at: number; kind: string; drone: string | null; msg: string }[];
}

export type FleetCommand = "recall_all" | "resume" | "patrol_now" | "rtl" | "land" | "hold" | "clear_fault";

export class FlightEngineError extends Error {
  constructor(message: string, readonly status: number) {
    super(message);
  }
}

/** Map engine telemetry to the dashboard's DroneTelemetry shape. */
export function toDashboardTelemetry(s: EngineDroneStatus): DroneTelemetry | null {
  const t = s.telemetry;
  if (!t || t.lat == null || t.lon == null) return null;
  const mission = s.missions?.mission ?? null;
  return {
    latitude: t.lat,
    longitude: t.lon,
    altitudeM: t.rel_alt_m,
    speedMs: t.groundspeed_ms,
    headingDeg: t.heading_deg,
    batteryPct: t.battery_pct ?? 0,
    rollDeg: 0,
    pitchDeg: 0,
    isTracking: mission != null,
    trackingMode: trackingModeFor(t.mode, mission?.state ?? null),
    timestamp: Date.now(),
  };
}

/** The dashboard's trackingMode vocabulary (openapi DroneStatus.trackingMode). */
export function trackingModeFor(mode: string, missionState: string | null): string {
  if (missionState === "on_station") return "orbit";
  if (missionState === "launching" || missionState === "transit") return "dispatch";
  switch (mode.toUpperCase()) {
    case "RTL":
    case "SMART_RTL":
    case "AUTO_RTL":
      return "return_home";
    case "LOITER":
    case "BRAKE":
    case "POSHOLD":
    case "ALT_HOLD":
      return "hover";
    case "AUTO":
      return "patrol";
    case "GUIDED":
      return "follow";
    default:
      return "idle";
  }
}

export class FlightEngineClient extends EventEmitter {
  private _timer: NodeJS.Timeout | null = null;
  private _inFlight = false;
  private _failures = 0;
  private _reachable = false;
  private _droneConnected = false;
  private _last: EngineDroneStatus | null = null;
  private _lastOkAt: number | null = null;
  private _lastError: string | null = null;
  private _missionStates = new Map<number, string>();

  constructor(readonly baseUrl: string = VISION_ENGINE_URL, readonly pollMs = 500) {
    super();
  }

  get reachable(): boolean { return this._reachable; }
  get droneConnected(): boolean { return this._droneConnected; }
  get lastStatus(): EngineDroneStatus | null { return this._last; }
  get lastOkAt(): number | null { return this._lastOkAt; }
  get lastError(): string | null { return this._lastError; }

  start(): void {
    if (this._timer) return;
    this._timer = setInterval(() => void this.poll(), this.pollMs);
    this._timer.unref?.();
    void this.poll();
  }

  stop(): void {
    if (this._timer) clearInterval(this._timer);
    this._timer = null;
  }

  async poll(): Promise<void> {
    if (this._inFlight) return;
    this._inFlight = true;
    try {
      const s = (await this._request("GET", "/api/drone", undefined, 1500)) as EngineDroneStatus;
      this._failures = 0;
      this._lastOkAt = Date.now();
      this._lastError = null;
      this._last = s;
      this._setReachable(true);
      this._setDroneConnected(Boolean(s.telemetry?.connected));
      this.emit("status", s);
      const t = toDashboardTelemetry(s);
      if (t && s.telemetry?.connected) this.emit("telemetry", t);
      this._emitMissionChanges(s);
    } catch (err) {
      this._lastError = err instanceof Error ? err.message : String(err);
      this._failures++;
      if (this._failures >= 3) {
        this._setReachable(false);
        this._setDroneConnected(false);
      }
    } finally {
      this._inFlight = false;
    }
  }

  async command(command: EngineCommand, opts: { mode?: string; reason?: string } = {}): Promise<{ ok: boolean }> {
    return (await this._request("POST", "/api/drone/command", { command, ...opts }, 15000)) as { ok: boolean };
  }

  async fleetCommand(command: FleetCommand, drone?: string): Promise<{ ok: boolean; message: string }> {
    return (await this._request("POST", "/api/fleet/command", drone ? { command, drone } : { command }, 15000)) as
      { ok: boolean; message: string };
  }

  async dispatch(req: { lat: number; lon: number; label: string; camera: string; ref: string; confidence: number; manual: boolean }):
    Promise<{ ok: boolean; mission: EngineMission }> {
    return (await this._request("POST", "/api/drone/dispatch", req, 10000)) as { ok: boolean; mission: EngineMission };
  }

  // ── Private ─────────────────────────────────────────────────────────────────

  private _emitMissionChanges(s: EngineDroneStatus): void {
    const all = [...(s.missions?.mission ? [s.missions.mission] : []), ...(s.missions?.history ?? [])];
    for (const m of all) {
      if (this._missionStates.get(m.id) !== m.state) {
        this._missionStates.set(m.id, m.state);
        this.emit("mission", m);
      }
    }
    if (this._missionStates.size > 200) {
      const keep = new Set(all.map((m) => m.id));
      for (const id of this._missionStates.keys()) if (!keep.has(id)) this._missionStates.delete(id);
    }
  }

  private _setReachable(r: boolean): void {
    if (r === this._reachable) return;
    this._reachable = r;
    this.emit("reachable", r);
  }

  private _setDroneConnected(c: boolean): void {
    if (c === this._droneConnected) return;
    this._droneConnected = c;
    this.emit("drone_connection", c);
  }

  private async _request(method: "GET" | "POST", path: string, body: unknown, timeoutMs: number): Promise<unknown> {
    const headers: Record<string, string> = { accept: "application/json" };
    const token = visionEngineToken();
    if (token) headers[VISION_TOKEN_HEADER] = token;
    if (body !== undefined) headers["content-type"] = "application/json";
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeoutMs);
    try {
      const resp = await fetch(`${this.baseUrl}${path}`, {
        method,
        headers,
        body: body === undefined ? undefined : JSON.stringify(body),
        signal: controller.signal,
      });
      const text = await resp.text();
      let json: unknown = null;
      try { json = text ? JSON.parse(text) : null; } catch { /* not JSON */ }
      if (!resp.ok) {
        const detail = (json as { detail?: unknown } | null)?.detail;
        throw new FlightEngineError(typeof detail === "string" ? detail : `HTTP ${resp.status}`, resp.status);
      }
      return json;
    } catch (err) {
      if (err instanceof FlightEngineError) throw err;
      if (err instanceof Error && err.name === "AbortError") throw new FlightEngineError("Flight engine did not respond in time", 504);
      throw new FlightEngineError("Flight engine is not reachable. Is the AgriShield Python engine running?", 503);
    } finally {
      clearTimeout(timer);
    }
  }
}
