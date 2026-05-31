import dgram from "dgram";
import { EventEmitter } from "events";
import type { DroneTelemetry } from "./drone-simulator";

// ─── MAVLink message IDs we handle ───────────────────────────────────────────
const MSG_HEARTBEAT = 0;
const MSG_SYS_STATUS = 1;
const MSG_GLOBAL_POSITION_INT = 33;
const MSG_ATTITUDE = 30;
const MSG_VFR_HUD = 74;

// MAVLink frame markers
const MAVLINK_V1_STX = 0xFE;
const MAVLINK_V2_STX = 0xFD;

// ─── Parsers ──────────────────────────────────────────────────────────────────

function parseGlobalPositionInt(payload: Buffer): Partial<DroneTelemetry> {
  // Fields: time_boot_ms(4), lat(4,1e-7 deg), lon(4,1e-7 deg), alt(4,mm), relative_alt(4,mm),
  //         vx(2,cm/s), vy(2,cm/s), vz(2,cm/s), hdg(2,cdeg)
  if (payload.length < 28) return {};
  const lat = payload.readInt32LE(4) / 1e7;
  const lon = payload.readInt32LE(8) / 1e7;
  const altMm = payload.readInt32LE(12);
  const vx = payload.readInt16LE(20) / 100;
  const vy = payload.readInt16LE(22) / 100;
  const hdg = payload.readUInt16LE(26) / 100; // degrees
  const speedMs = Math.sqrt(vx * vx + vy * vy);
  return {
    latitude: lat,
    longitude: lon,
    altitudeM: altMm / 1000,
    speedMs,
    headingDeg: hdg,
  };
}

function parseAttitude(payload: Buffer): Partial<DroneTelemetry> {
  // Fields: time_boot_ms(4), roll(4,rad), pitch(4,rad), yaw(4,rad), ...
  if (payload.length < 28) return {};
  const roll = payload.readFloatLE(4) * (180 / Math.PI);
  const pitch = payload.readFloatLE(8) * (180 / Math.PI);
  return { rollDeg: roll, pitchDeg: pitch };
}

function parseSysStatus(payload: Buffer): Partial<DroneTelemetry> {
  // Field battery_remaining is at byte 30 (int8, percent)
  if (payload.length < 31) return {};
  const batteryPct = payload.readInt8(30);
  return { batteryPct: batteryPct < 0 ? 100 : batteryPct };
}

function parseVfrHud(payload: Buffer): Partial<DroneTelemetry> {
  // airspeed(4,float), groundspeed(4,float), alt(4,float), climb(4,float), heading(2,int16,deg), throttle(2,uint16)
  if (payload.length < 20) return {};
  const groundspeed = payload.readFloatLE(4);
  const heading = payload.readInt16LE(16);
  return { speedMs: groundspeed, headingDeg: ((heading % 360) + 360) % 360 };
}

// ─── Low-level MAVLink frame extraction ──────────────────────────────────────

interface MavFrame {
  version: 1 | 2;
  msgId: number;
  payload: Buffer;
}

function extractFrames(buf: Buffer): MavFrame[] {
  const frames: MavFrame[] = [];
  let i = 0;
  while (i < buf.length - 6) {
    const stx = buf[i];
    if (stx === MAVLINK_V1_STX) {
      const len = buf[i + 1];
      const total = len + 8; // STX(1)+LEN(1)+SEQ(1)+SYS(1)+COMP(1)+MSGID(1)+PAYLOAD(len)+CRC(2)
      if (i + total > buf.length) break;
      const msgId = buf[i + 5];
      const payload = buf.slice(i + 6, i + 6 + len);
      frames.push({ version: 1, msgId, payload });
      i += total;
    } else if (stx === MAVLINK_V2_STX) {
      if (i + 10 > buf.length) break;
      const len = buf[i + 1];
      const incompat = buf[i + 2];
      const total = len + 12; // STX(1)+LEN(1)+INCOMPAT(1)+COMPAT(1)+SEQ(1)+SYS(1)+COMP(1)+MSGID(3)+PAYLOAD(len)+CRC(2)
      if (i + total > buf.length) break;
      // MAVLink 2 msgId is 3 bytes little-endian at offset 7
      const msgId = buf[i + 7] | (buf[i + 8] << 8) | (buf[i + 9] << 16);
      // Skip signed frames (incompat & 0x01)
      if (!(incompat & 0x01)) {
        const payload = buf.slice(i + 10, i + 10 + len);
        frames.push({ version: 2, msgId, payload });
      }
      i += total;
    } else {
      i++;
    }
  }
  return frames;
}

// ─── MAVLinkBridge ────────────────────────────────────────────────────────────

export class MavLinkBridge extends EventEmitter {
  private _socket: dgram.Socket | null = null;
  private _port: number;
  private _connected = false;
  private _lastHeartbeat: number | null = null;
  private _remoteInfo: { address: string; port: number } | null = null;
  private _heartbeatTimeout: NodeJS.Timeout | null = null;
  private _telemetryPartial: Partial<DroneTelemetry> = {};

  constructor(port = 14550) {
    super();
    this._port = port;
  }

  get isListening(): boolean { return this._socket !== null; }
  get isSitlConnected(): boolean { return this._connected; }
  get remoteInfo() { return this._remoteInfo; }
  get port(): number { return this._port; }

  start(port?: number): void {
    if (this._socket) return;
    if (port) this._port = port;

    this._socket = dgram.createSocket("udp4");

    this._socket.on("message", (msg, rinfo) => {
      this._remoteInfo = { address: rinfo.address, port: rinfo.port };
      const frames = extractFrames(msg);
      for (const frame of frames) {
        this._handleFrame(frame);
      }
    });

    this._socket.on("error", (err) => {
      this.emit("error", err);
    });

    this._socket.bind(this._port, () => {
      this.emit("listening", this._port);
    });
  }

  stop(): void {
    if (this._heartbeatTimeout) {
      clearTimeout(this._heartbeatTimeout);
      this._heartbeatTimeout = null;
    }
    if (this._socket) {
      this._socket.close();
      this._socket = null;
    }
    if (this._connected) {
      this._connected = false;
      this.emit("sitl_disconnected");
    }
  }

  // ── Private ─────────────────────────────────────────────────────────────────

  private _handleFrame(frame: MavFrame): void {
    switch (frame.msgId) {
      case MSG_HEARTBEAT:
        this._onHeartbeat();
        break;
      case MSG_GLOBAL_POSITION_INT:
        Object.assign(this._telemetryPartial, parseGlobalPositionInt(frame.payload));
        this._flushTelemetry();
        break;
      case MSG_ATTITUDE:
        Object.assign(this._telemetryPartial, parseAttitude(frame.payload));
        break;
      case MSG_SYS_STATUS:
        Object.assign(this._telemetryPartial, parseSysStatus(frame.payload));
        break;
      case MSG_VFR_HUD:
        Object.assign(this._telemetryPartial, parseVfrHud(frame.payload));
        break;
    }
  }

  private _flushTelemetry(): void {
    if (Object.keys(this._telemetryPartial).length > 0) {
      this.emit("telemetry", { ...this._telemetryPartial });
      this._telemetryPartial = {};
    }
  }

  private _onHeartbeat(): void {
    this._lastHeartbeat = Date.now();
    if (!this._connected) {
      this._connected = true;
      this.emit("sitl_connected", this._remoteInfo);
    }
    // Reset timeout: if no heartbeat for 3s, consider disconnected
    if (this._heartbeatTimeout) clearTimeout(this._heartbeatTimeout);
    this._heartbeatTimeout = setTimeout(() => {
      this._connected = false;
      this.emit("sitl_disconnected");
    }, 3000);
  }
}
