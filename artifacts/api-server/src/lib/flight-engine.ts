import { EventEmitter } from "events";
import type { DroneTelemetry } from "./drone-simulator";
import { VISION_ENGINE_URL, VISION_TOKEN_HEADER, visionEngineToken } from "./vision-engine";
import { SYSTEM_ACTOR, signEnvelope, type CommandActor } from "./command-envelope";
import { isProduction } from "./runtime-env";

// ─── Flight engine client ─────────────────────────────────────────────────────
//
// The Python engine (artifacts/vision-engine) owns the drone: MAVLink link,
// simulator, missions and failsafes. This server only displays its state and
// forwards operator commands. Nothing in TypeScript speaks MAVLink.
//
//   GET  {VISION_ENGINE_URL}/api/drone           polled at 2 Hz
//   POST {VISION_ENGINE_URL}/api/drone/command   rtl | land | hold | abort | recall | disarm | force_disarm | set_mode
//   POST {VISION_ENGINE_URL}/api/drone/dispatch  fly to a target (a mission on the engine)
//   GET  {VISION_ENGINE_URL}/api/drone/ai        tactical brain + explanation feed (?since=seq)
//   GET  {VISION_ENGINE_URL}/api/drone/model     detector model / dataset / training / benchmark
//
// The 2 Hz status poll also carries `ai` (last explanations) and `health`
// (failsafe + resilience). New explanations are emitted as "ai_explain" so the
// WebSocket can stream the AI's reasoning to the dashboard live.
//
// Events: "telemetry"(DroneTelemetry), "status"(EngineDroneStatus),
//         "reachable"(boolean), "drone_connection"(boolean), "mission"(EngineMission),
//         "ai_explain"(EngineExplanation)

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
  /** Seconds since each safety-critical stream updated (engine safety review item 3). */
  position_age_s?: number | null;
  battery_age_s?: number | null;
  gps_age_s?: number | null;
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

/** One line of the tactical brain's reasoning (agrishield/autonomy/brain.py Explanation). */
export interface EngineExplanation {
  seq: number;
  at: number;
  kind: string;
  text: string;
  confidence: number | null;
  data?: Record<string, unknown>;
}

/** MissionRunner.ai_status() in the engine. */
export interface EngineAi {
  enabled: boolean;
  brain_enabled?: boolean;
  active: boolean;
  phase: string | null;
  brain: Record<string, unknown> | null;
  habituation?: Record<string, unknown>;
  payload?: Record<string, unknown>;
  terrain_features?: number;
  last_seq: number;
  explanations: EngineExplanation[];
  /** Live camera detections + latest alerts (engine AgriShield.perception()). */
  perception?: EnginePerception | null;
}

export interface EnginePerceptionCamera {
  name: string;
  kind: string;
  mount?: string;
  backend: string;
  source?: string;
  connected: boolean;
  fps: number;
  analysis_fps: number;
  frame_age_s: number | null;
  stale: boolean;
  frozen_s?: number;
  reconnects: number;
  freezes?: number;
  error: string | null;
  standby?: boolean;
  scene?: string | null;
  frames_analysed?: number;
  detections: { label: string; name: string; confidence: number; track_id: number | null; dispatch: boolean }[];
  detections_total?: number;
  ignored: { label: string; confidence: number; reason: string | null }[];
}

export interface EnginePerception {
  cameras: EnginePerceptionCamera[];
  alerts: Record<string, unknown>[];
}

export interface EngineHealth {
  failsafe: Record<string, unknown> | null;
  resilience: Record<string, unknown> | null;
  events: Record<string, unknown>[];
}

export interface EngineModelStatus {
  live_model: string;
  classes: string[];
  dataset: Record<string, unknown> | null;
  farm_dataset_images: number;
  training: Record<string, unknown> | null;
  bench: Record<string, unknown> | null;
  missing: string[];
}

export interface EngineDroneStatus {
  enabled: boolean;
  type: "sim" | "mavlink" | "off";
  /** standalone | fleet | off (engine PR 2a, item 7); absent on older engines. */
  controller?: string;
  /** simulation | sitl | real | none (engine PR 2a, item 7); absent on older engines. */
  data_origin?: string | null;
  telemetry: EngineTelemetry | null;
  link: Record<string, unknown> | null;
  missions: { busy: boolean; mission: EngineMission | null; cooldown_s: number; history: EngineMission[] } | null;
  failsafe: Record<string, unknown> | null;
  /** Multi-drone fleet (fleet.enabled in the engine config), null when off. */
  fleet?: EngineFleetStatus | null;
  /** Tactical brain summary with the latest explanations (null when the drone is off). */
  ai?: EngineAi | null;
  /** Failsafe + resilience (link quality, wind, battery heat, camera feeds). */
  health?: EngineHealth | null;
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

/** Engine ai_status() -> dashboard DroneAi (openapi). */
export function toDashboardAi(a: EngineAi | null | undefined, reachable: boolean) {
  return {
    engineReachable: reachable,
    enabled: Boolean(a?.enabled),
    brainEnabled: Boolean(a?.brain_enabled),
    active: Boolean(a?.active),
    phase: a?.phase ?? null,
    lastSeq: a?.last_seq ?? 0,
    brain: a?.brain ?? null,
    habituation: a?.habituation ?? {},
    payload: a?.payload ?? {},
    terrainFeatures: a?.terrain_features ?? 0,
    explanations: (a?.explanations ?? []).map((e) => ({ ...e, data: e.data ?? {} })),
    perception: toDashboardPerception(a?.perception),
  };
}

/** Engine perception -> dashboard (camelCase). Snapshots go through /api/drone/snapshots. */
export function toDashboardPerception(p: EnginePerception | null | undefined) {
  return {
    cameras: (p?.cameras ?? []).map((c) => ({
      name: c.name,
      kind: c.kind,
      mount: c.mount ?? null,
      backend: c.backend,
      source: c.source ?? null,
      connected: Boolean(c.connected),
      fps: c.fps ?? 0,
      analysisFps: c.analysis_fps ?? 0,
      frameAgeS: c.frame_age_s ?? null,
      stale: Boolean(c.stale),
      frozenS: c.frozen_s ?? 0,
      reconnects: c.reconnects ?? 0,
      freezes: c.freezes ?? 0,
      error: c.error ?? null,
      standby: Boolean(c.standby),
      scene: c.scene ?? null,
      framesAnalysed: c.frames_analysed ?? 0,
      detections: (c.detections ?? []).map((d) => ({
        label: d.label,
        name: d.name ?? d.label,
        confidence: d.confidence,
        trackId: d.track_id ?? null,
        dispatch: Boolean(d.dispatch),
      })),
      detectionsTotal: c.detections_total ?? (c.detections ?? []).length,
      ignored: (c.ignored ?? []).map((d) => ({ label: d.label, confidence: d.confidence, reason: d.reason ?? null })),
    })),
    alerts: (p?.alerts ?? []).map((a) => ({
      id: String(a.id ?? ""),
      time: typeof a.time === "number" ? a.time : 0,
      kind: String(a.kind ?? ""),
      message: String(a.message ?? ""),
      camera: typeof a.camera === "string" ? a.camera : null,
      label: typeof a.label === "string" ? a.label : null,
      name: typeof a.name === "string" ? a.name : null,
      confidence: typeof a.confidence === "number" ? a.confidence : null,
      snapshot: typeof a.snapshot === "string" ? a.snapshot : null,
    })),
  };
}

export function toDashboardHealth(h: EngineHealth | null | undefined, reachable: boolean) {
  return {
    engineReachable: reachable,
    failsafe: h?.failsafe ?? null,
    resilience: h?.resilience ?? null,
    events: h?.events ?? [],
  };
}

export function toDashboardModel(m: EngineModelStatus | null | undefined, reachable: boolean) {
  return {
    engineReachable: reachable,
    liveModel: m?.live_model ?? null,
    classes: m?.classes ?? [],
    dataset: m?.dataset ?? null,
    farmDatasetImages: m?.farm_dataset_images ?? 0,
    training: m?.training ?? null,
    bench: m?.bench ?? null,
    missing: m?.missing ?? ["dataset", "training", "bench"],
  };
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
  private _aiSeq = 0;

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
      this._emitExplanations(s);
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

  /** Every command is signed with the operator who sent it (command-envelope.ts). */
  async command(command: EngineCommand, actor: CommandActor,
    opts: { mode?: string; reason?: string; confirm?: string; commandId?: string } = {}): Promise<{ ok: boolean }> {
    const { commandId, ...body } = opts;
    return (await this._request("POST", "/api/drone/command", { command, ...body }, 15000, actor, commandId)) as { ok: boolean };
  }

  async fleetCommand(command: FleetCommand, actor: CommandActor, drone?: string, commandId?: string):
    Promise<{ ok: boolean; message: string }> {
    return (await this._request("POST", "/api/fleet/command", drone ? { command, drone } : { command }, 15000, actor,
      commandId)) as { ok: boolean; message: string };
  }

  /** Brain state + explanations newer than `since` (GET /api/drone/ai). */
  async ai(since = 0): Promise<EngineAi> {
    return (await this._request("GET", `/api/drone/ai?since=${Math.max(0, Math.floor(since))}`, undefined, 3000)) as EngineAi;
  }

  /** Detector / dataset / training / benchmark status (GET /api/drone/model). */
  async model(): Promise<EngineModelStatus> {
    return (await this._request("GET", "/api/drone/model", undefined, 5000)) as EngineModelStatus;
  }

  /** Alert snapshot JPEG from the engine (GET /api/drone/snapshots/{day}/{name}); null if missing. */
  async snapshot(day: string, name: string): Promise<Buffer | null> {
    if (!/^\d{8}$/.test(day) || !/^[\w.-]+\.jpg$/.test(name)) return null;
    const headers: Record<string, string> = { accept: "image/jpeg" };
    const token = visionEngineToken();
    if (token) headers[VISION_TOKEN_HEADER] = token;
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 5000);
    try {
      const resp = await fetch(`${this.baseUrl}/api/drone/snapshots/${day}/${encodeURIComponent(name)}`, {
        headers,
        signal: controller.signal,
      });
      if (!resp.ok) return null;
      return Buffer.from(await resp.arrayBuffer());
    } catch {
      return null;
    } finally {
      clearTimeout(timer);
    }
  }

  async dispatch(req: { lat: number; lon: number; label: string; camera: string; ref: string; confidence: number; manual: boolean },
    actor: CommandActor = SYSTEM_ACTOR): Promise<{ ok: boolean; mission: EngineMission }> {
    return (await this._request("POST", "/api/drone/dispatch", req, 10000, actor)) as { ok: boolean; mission: EngineMission };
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

  private _emitExplanations(s: EngineDroneStatus): void {
    const items = s.ai?.explanations ?? [];
    const last = s.ai?.last_seq ?? 0;
    if (last < this._aiSeq) this._aiSeq = 0;   // engine restarted: its counter starts again at 1
    for (const e of items) {
      if (e.seq > this._aiSeq) {
        this._aiSeq = e.seq;
        this.emit("ai_explain", e);
      }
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

  private async _request(method: "GET" | "POST", path: string, body: unknown, timeoutMs: number,
    actor?: CommandActor, commandId?: string): Promise<unknown> {
    const headers: Record<string, string> = { accept: "application/json" };
    const token = visionEngineToken();
    if (token) headers[VISION_TOKEN_HEADER] = token;
    if (body !== undefined) headers["content-type"] = "application/json";
    const payload = body === undefined ? undefined : JSON.stringify(body);
    if (method !== "GET") {
      // Safety review item 1: no unsigned commands. Without SESSION_SECRET only
      // a development engine (open, localhost-only) accepts them.
      if (!actor) throw new FlightEngineError("internal error: command without an operator", 500);
      if (token) Object.assign(headers, signEnvelope({ method, path, body: payload ?? "", actor, commandId }).headers);
      else if (isProduction()) throw new FlightEngineError("SESSION_SECRET is not configured: command not sent", 503);
    }
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeoutMs);
    try {
      const resp = await fetch(`${this.baseUrl}${path}`, {
        method,
        headers,
        body: payload,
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
