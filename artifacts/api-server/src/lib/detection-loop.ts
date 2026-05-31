import { EventEmitter } from "events";
import type { DroneTelemetry } from "./drone-simulator";

// ─── DetectionLoop ────────────────────────────────────────────────────────────
//
// Fires periodic "scan" events so the SimController can trigger an AI detection
// run with the current telemetry. The actual image fetching / AI call lives in
// the route layer — this is just the timer / gate logic.

export interface ScanEvent {
  triggeredAt: number;
  telemetry: DroneTelemetry;
}

export class DetectionLoop extends EventEmitter {
  private _interval: NodeJS.Timeout | null = null;
  private _intervalSeconds: number;
  private _enabled: boolean;
  private _lastTelemetry: DroneTelemetry | null = null;
  private _scanCount = 0;

  constructor(intervalSeconds = 30, enabled = false) {
    super();
    this._intervalSeconds = intervalSeconds;
    this._enabled = enabled;
  }

  get enabled(): boolean { return this._enabled; }
  get intervalSeconds(): number { return this._intervalSeconds; }
  get scanCount(): number { return this._scanCount; }

  setEnabled(enabled: boolean): void {
    this._enabled = enabled;
    if (!enabled) this._stop();
    else if (this._lastTelemetry) this._start();
  }

  setIntervalSeconds(s: number): void {
    this._intervalSeconds = Math.max(5, s);
    if (this._interval) {
      this._stop();
      this._start();
    }
  }

  /** Call this every time fresh telemetry arrives so the loop knows where the drone is. */
  updateTelemetry(t: DroneTelemetry): void {
    const wasNull = this._lastTelemetry === null;
    this._lastTelemetry = t;
    if (this._enabled && wasNull) this._start();
  }

  stop(): void {
    this._stop();
  }

  private _start(): void {
    if (this._interval) return;
    this._interval = setInterval(() => {
      if (!this._enabled || !this._lastTelemetry) return;
      this._scanCount++;
      const event: ScanEvent = {
        triggeredAt: Date.now(),
        telemetry: { ...this._lastTelemetry },
      };
      this.emit("scan", event);
    }, this._intervalSeconds * 1000);
  }

  private _stop(): void {
    if (this._interval) {
      clearInterval(this._interval);
      this._interval = null;
    }
  }
}
