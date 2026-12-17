import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { useQueryClient } from "@tanstack/react-query";
import {
  getGetDetectionStatsQueryKey,
  getListDetectionsQueryKey,
  getListDispatchesQueryKey,
  getListCamerasQueryKey,
  getListCameraDetectionsQueryKey,
  type AiExplanation,
  type Detection,
  type DetectionStats,
  type Dispatch,
} from "@workspace/api-client-react";
import { toast } from "@/hooks/use-toast";

// ─── Message types pushed by the API server on /api/ws ────────────────────────

export interface LiveTelemetry {
  latitude: number;
  longitude: number;
  altitudeM: number;
  speedMs: number;
  headingDeg: number;
  batteryPct: number;
  isTracking: boolean;
  trackingMode: string;
  timestamp: number;
}

export interface CameraUpdatedEvent {
  id: number;
  visionEnabled: boolean;
  visionEnabledAt: string | null;
}

export interface LiveEventMap {
  telemetry: LiveTelemetry;
  /** A new detection row. Vision-engine detections have sourceType "vision". */
  detection: Detection;
  /** Fresh detection stats, pushed after every new detection. */
  stats: DetectionStats;
  /** A dispatch was created or changed status. */
  dispatch: Dispatch;
  /** A camera's vision state changed server-side (e.g. a test clip finished). */
  camera_updated: CameraUpdatedEvent;
  /** One line of the tactical AI brain's reasoning, streamed from the flight engine. */
  ai: AiExplanation;
}

export type LiveEventType = keyof LiveEventMap;
export type LiveConnectionState = "connecting" | "open" | "closed";

type Listener = (data: unknown, ts: number) => void;

interface LiveEventsContextValue {
  state: LiveConnectionState;
  subscribe: (type: LiveEventType, listener: Listener) => () => void;
}

const LiveEventsContext = createContext<LiveEventsContextValue | null>(null);

function wsUrl(): string {
  const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
  return `${proto}//${window.location.host}${import.meta.env.BASE_URL}api/ws`;
}

function dispatchToast(d: Dispatch) {
  const where = d.cameraName ?? d.targetLabel ?? "target";
  const pct = `${Math.round(d.confidence * 100)}%`;
  switch (d.status) {
    case "en_route":
      toast({
        title: "Drone dispatched",
        description: `Hog confirmed at ${pct} confidence on ${where}. Drone en route${
          d.etaSeconds != null ? `, ETA ${Math.round(d.etaSeconds)}s` : ""
        }.`,
      });
      break;
    case "on_station":
      toast({ title: "Drone on station", description: `Orbiting ${where}.` });
      break;
    case "failed":
      toast({
        variant: "destructive",
        title: "Dispatch failed",
        description: d.statusReason ?? `Could not dispatch to ${where}.`,
      });
      break;
    default:
      break;
  }
}

/**
 * Single WebSocket connection to the API server, shared by the whole app.
 * Keeps React Query caches fresh (stats, detections, dispatches, cameras) and
 * lets components subscribe to individual event types via useLiveEvent().
 */
export function LiveEventsProvider({ children }: { children: ReactNode }) {
  const queryClient = useQueryClient();
  const [state, setState] = useState<LiveConnectionState>("connecting");
  const listeners = useRef(new Map<LiveEventType, Set<Listener>>());
  const lastDispatchStatus = useRef(new Map<number, string>());

  useEffect(() => {
    let ws: WebSocket | null = null;
    let retryTimer: ReturnType<typeof setTimeout> | null = null;
    let attempt = 0;
    let disposed = false;

    const handle = (type: string, data: unknown, ts: number) => {
      switch (type) {
        case "stats":
          queryClient.setQueryData(getGetDetectionStatsQueryKey(), data as DetectionStats);
          break;
        case "detection": {
          const det = data as Detection;
          queryClient.invalidateQueries({ queryKey: getListDetectionsQueryKey() });
          if (det.cameraId != null) {
            queryClient.invalidateQueries({ queryKey: getListCameraDetectionsQueryKey(det.cameraId) });
          }
          break;
        }
        case "dispatch": {
          const d = data as Dispatch;
          queryClient.invalidateQueries({ queryKey: getListDispatchesQueryKey() });
          if (lastDispatchStatus.current.get(d.id) !== d.status) {
            lastDispatchStatus.current.set(d.id, d.status);
            dispatchToast(d);
          }
          break;
        }
        case "camera_updated":
          queryClient.invalidateQueries({ queryKey: getListCamerasQueryKey() });
          break;
        default:
          break;
      }
      listeners.current.get(type as LiveEventType)?.forEach((fn) => {
        try {
          fn(data, ts);
        } catch (err) {
          console.error("live event listener failed", err);
        }
      });
    };

    const connect = () => {
      if (disposed) return;
      setState("connecting");
      ws = new WebSocket(wsUrl());
      ws.onopen = () => {
        attempt = 0;
        setState("open");
        // Catch up on anything missed while disconnected.
        queryClient.invalidateQueries({ queryKey: getGetDetectionStatsQueryKey() });
        queryClient.invalidateQueries({ queryKey: getListDispatchesQueryKey() });
      };
      ws.onmessage = (ev) => {
        try {
          const msg = JSON.parse(ev.data as string) as { type: string; data: unknown; ts: number };
          handle(msg.type, msg.data, msg.ts);
        } catch {
          /* ignore malformed frames */
        }
      };
      ws.onclose = () => {
        setState("closed");
        if (disposed) return;
        const delay = Math.min(15000, 1000 * 2 ** attempt++);
        retryTimer = setTimeout(connect, delay);
      };
      ws.onerror = () => ws?.close();
    };

    connect();
    return () => {
      disposed = true;
      if (retryTimer) clearTimeout(retryTimer);
      ws?.close();
    };
  }, [queryClient]);

  const subscribe = useCallback((type: LiveEventType, listener: Listener) => {
    const set = listeners.current.get(type) ?? new Set<Listener>();
    set.add(listener);
    listeners.current.set(type, set);
    return () => {
      set.delete(listener);
    };
  }, []);

  const value = useMemo(() => ({ state, subscribe }), [state, subscribe]);

  return <LiveEventsContext.Provider value={value}>{children}</LiveEventsContext.Provider>;
}

function useLiveEventsContext(): LiveEventsContextValue {
  const ctx = useContext(LiveEventsContext);
  if (!ctx) throw new Error("useLiveEvent must be used inside <LiveEventsProvider>");
  return ctx;
}

/** Connection state of the shared live-events WebSocket. */
export function useLiveConnectionState(): LiveConnectionState {
  return useLiveEventsContext().state;
}

/** Subscribe to one live event type. The handler may change between renders. */
export function useLiveEvent<T extends LiveEventType>(
  type: T,
  handler: (data: LiveEventMap[T], ts: number) => void,
) {
  const { subscribe } = useLiveEventsContext();
  const handlerRef = useRef(handler);
  handlerRef.current = handler;
  useEffect(
    () => subscribe(type, (data, ts) => handlerRef.current(data as LiveEventMap[T], ts)),
    [subscribe, type],
  );
}
