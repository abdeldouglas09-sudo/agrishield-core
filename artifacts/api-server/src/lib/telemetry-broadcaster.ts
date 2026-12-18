import { WebSocketServer, WebSocket } from "ws";
import type { IncomingMessage, Server } from "http";
import type { DroneTelemetry } from "./drone-simulator";
import { operatorFromCookieHeader } from "./auth";

// ─── Message types ────────────────────────────────────────────────────────────

export type WsMessageType =
  | "telemetry"
  | "detection"
  | "command_ack"
  | "sim_status"
  | "waypoint_reached"
  | "low_battery"
  | "engine_status"
  | "drone_connected"
  | "drone_lost"
  | "stats"
  | "dispatch"
  | "camera_updated"
  | "ai"
  | "ping";

export interface WsMessage {
  type: WsMessageType;
  data: unknown;
  ts: number;
}

// ─── TelemetryBroadcaster ─────────────────────────────────────────────────────

export class TelemetryBroadcaster {
  private _wss: WebSocketServer | null = null;
  private _pingInterval: NodeJS.Timeout | null = null;
  private _clients = new Set<WebSocket>();

  get clientCount(): number { return this._clients.size; }

  attach(server: Server): void {
    if (this._wss) return;
    // Safety review item 1: the upgrade needs a logged-in operator's cookie.
    this._wss = new WebSocketServer({
      server,
      path: "/api/ws",
      verifyClient: (info, done) => {
        if (operatorFromCookieHeader(info.req.headers.cookie)) done(true);
        else done(false, 401, "login required");
      },
    });

    this._wss.on("connection", (ws: WebSocket, _req: IncomingMessage) => {
      this._clients.add(ws);

      ws.on("pong", () => {
        (ws as any).isAlive = true;
      });

      ws.on("message", (raw) => {
        try {
          const msg = JSON.parse(raw.toString());
          if (msg.type === "ping") {
            this._send(ws, { type: "ping", data: { pong: true }, ts: Date.now() });
          }
        } catch {}
      });

      ws.on("close", () => {
        this._clients.delete(ws);
      });

      ws.on("error", () => {
        this._clients.delete(ws);
      });

      // Send welcome with current timestamp
      this._send(ws, {
        type: "sim_status",
        data: { message: "Connected to Wild Hog Tracker telemetry stream" },
        ts: Date.now(),
      });
    });

    // Heartbeat: prune dead connections every 15s
    this._pingInterval = setInterval(() => {
      this._wss?.clients.forEach((ws) => {
        if ((ws as any).isAlive === false) {
          this._clients.delete(ws);
          ws.terminate();
          return;
        }
        (ws as any).isAlive = false;
        ws.ping();
      });
    }, 15000);
  }

  broadcast(type: WsMessageType, data: unknown): void {
    const msg: WsMessage = { type, data, ts: Date.now() };
    const payload = JSON.stringify(msg);
    this._clients.forEach((ws) => {
      if (ws.readyState === WebSocket.OPEN) {
        ws.send(payload, (err) => {
          if (err) this._clients.delete(ws);
        });
      }
    });
  }

  broadcastTelemetry(t: DroneTelemetry): void {
    this.broadcast("telemetry", t);
  }

  stop(): void {
    if (this._pingInterval) {
      clearInterval(this._pingInterval);
      this._pingInterval = null;
    }
    this._wss?.close();
    this._wss = null;
    this._clients.clear();
  }

  private _send(ws: WebSocket, msg: WsMessage): void {
    if (ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify(msg));
    }
  }
}
