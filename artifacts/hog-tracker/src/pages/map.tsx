import { useEffect, useRef, useState, useCallback } from "react";
import { useGetDroneStatus, useListDetections, getGetDroneStatusQueryKey, getListDetectionsQueryKey } from "@workspace/api-client-react";
import { useQueryClient } from "@tanstack/react-query";
import type { Map as LeafletMap, Marker, Circle, TileLayer, LayerGroup } from "leaflet";
import { cn } from "@/lib/utils";
import { Wifi, WifiOff } from "lucide-react";

declare global {
  interface Window { L: typeof import("leaflet"); }
}

interface LiveTelemetry {
  latitude: number; longitude: number; altitudeM: number;
  speedMs: number; headingDeg: number; batteryPct: number;
  isTracking: boolean; trackingMode: string; timestamp: number;
}

function formatCoord(val: number | null | undefined) {
  if (val == null) return "—";
  return val.toFixed(5);
}

function timeSince(dateStr: string) {
  const diff = Date.now() - new Date(dateStr).getTime();
  const s = Math.floor(diff / 1000);
  if (s < 60) return `${s}s ago`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m ago`;
  return `${Math.floor(m / 60)}h ago`;
}

function makeDroneIcon(L: typeof import("leaflet"), color: string) {
  return L.divIcon({
    className: "",
    html: `<div style="width:28px;height:28px;background:${color};border:2px solid ${color};border-radius:50%;display:flex;align-items:center;justify-content:center;box-shadow:0 0 12px ${color}88;">
      <svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="white" stroke-width="2.5">
        <path d="M12 2L2 7l10 5 10-5-10-5z"/><path d="M2 17l10 5 10-5"/><path d="M2 12l10 5 10-5"/>
      </svg>
    </div>`,
    iconSize: [28, 28], iconAnchor: [14, 14],
  });
}

// ─── WebSocket hook ───────────────────────────────────────────────────────────

function useSimWebSocket(onTelemetry: (t: LiveTelemetry) => void, onDetection: () => void) {
  const [wsStatus, setWsStatus] = useState<"connecting" | "connected" | "disconnected">("connecting");
  const wsRef = useRef<WebSocket | null>(null);
  const reconnectRef = useRef<NodeJS.Timeout | null>(null);

  const connect = useCallback(() => {
    if (wsRef.current?.readyState === WebSocket.OPEN) return;

    const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    const url = `${proto}//${window.location.host}/api/ws`;
    const ws = new WebSocket(url);
    wsRef.current = ws;
    setWsStatus("connecting");

    ws.onopen = () => setWsStatus("connected");

    ws.onmessage = (ev) => {
      try {
        const msg = JSON.parse(ev.data);
        if (msg.type === "telemetry") onTelemetry(msg.data as LiveTelemetry);
        if (msg.type === "detection") onDetection();
      } catch {}
    };

    ws.onclose = () => {
      setWsStatus("disconnected");
      reconnectRef.current = setTimeout(connect, 3000);
    };

    ws.onerror = () => ws.close();
  }, [onTelemetry, onDetection]);

  useEffect(() => {
    connect();
    return () => {
      reconnectRef.current && clearTimeout(reconnectRef.current);
      wsRef.current?.close();
    };
  }, [connect]);

  return wsStatus;
}

// ─── Component ────────────────────────────────────────────────────────────────

export default function MapPage() {
  const mapRef = useRef<HTMLDivElement>(null);
  const leafletMap = useRef<LeafletMap | null>(null);
  const droneMarkerRef = useRef<Marker | null>(null);
  const droneCircleRef = useRef<Circle | null>(null);
  const detectionLayerRef = useRef<LayerGroup | null>(null);
  const tileLayerRef = useRef<TileLayer | null>(null);
  const [leafletReady, setLeafletReady] = useState(false);
  const [liveTelemetry, setLiveTelemetry] = useState<LiveTelemetry | null>(null);
  const [selectedDetection, setSelectedDetection] = useState<number | null>(null);
  const [mapStyle, setMapStyle] = useState<"satellite" | "topo" | "dark">("dark");
  const queryClient = useQueryClient();

  const handleDetection = useCallback(() => {
    queryClient.invalidateQueries({ queryKey: getListDetectionsQueryKey({ limit: 100 }) });
  }, [queryClient]);

  const wsStatus = useSimWebSocket(setLiveTelemetry, handleDetection);

  // Fallback REST polling (used when WS disconnected, or for initial load)
  const { data: droneStatus } = useGetDroneStatus({
    query: {
      queryKey: getGetDroneStatusQueryKey(),
      refetchInterval: wsStatus === "connected" ? false : 5000,
    },
  });

  const { data: detections } = useListDetections(
    { limit: 100 },
    { query: { queryKey: getListDetectionsQueryKey({ limit: 100 }), refetchInterval: 10000 } }
  );

  // Derived: use live WS telemetry if available, else fall back to REST
  const lat = liveTelemetry?.latitude ?? droneStatus?.latitude;
  const lng = liveTelemetry?.longitude ?? droneStatus?.longitude;
  const altM = liveTelemetry?.altitudeM ?? droneStatus?.altitude;
  const speedMs = liveTelemetry?.speedMs ?? droneStatus?.speed;
  const headingDeg = liveTelemetry?.headingDeg ?? droneStatus?.heading;
  const batteryPct = liveTelemetry?.batteryPct ?? droneStatus?.batteryLevel;
  const isTracking = liveTelemetry?.isTracking ?? droneStatus?.isTracking;
  const trackingMode = liveTelemetry?.trackingMode ?? droneStatus?.trackingMode ?? "idle";

  // ── Leaflet init ──────────────────────────────────────────────────────────

  useEffect(() => {
    if (document.getElementById("leaflet-css")) { setLeafletReady(true); return; }
    const link = document.createElement("link");
    link.id = "leaflet-css"; link.rel = "stylesheet";
    link.href = "https://unpkg.com/leaflet@1.9.4/dist/leaflet.css";
    document.head.appendChild(link);
    const script = document.createElement("script");
    script.src = "https://unpkg.com/leaflet@1.9.4/dist/leaflet.js";
    script.onload = () => setLeafletReady(true);
    document.head.appendChild(script);
  }, []);

  useEffect(() => {
    if (!leafletReady || !mapRef.current || leafletMap.current) return;
    const L = window.L;
    const map = L.map(mapRef.current, { center: [lat ?? 30.2672, lng ?? -97.7431], zoom: 15 });
    leafletMap.current = map;

    const darkTile = L.tileLayer("https://tiles.stadiamaps.com/tiles/alidade_smooth_dark/{z}/{x}/{y}{r}.png", {
      attribution: "© Stadia Maps", maxZoom: 20,
    });
    darkTile.addTo(map);
    tileLayerRef.current = darkTile;
    detectionLayerRef.current = L.layerGroup().addTo(map);

    const dMarker = L.marker([lat ?? 30.2672, lng ?? -97.7431], { icon: makeDroneIcon(L, "#22c55e") })
      .bindPopup("<b>Drone</b>").addTo(map);
    droneMarkerRef.current = dMarker;
    droneCircleRef.current = L.circle([lat ?? 30.2672, lng ?? -97.7431], {
      radius: 80, color: "#22c55e", fillColor: "#22c55e", fillOpacity: 0.06, weight: 1, dashArray: "4 4",
    }).addTo(map);
  }, [leafletReady]);

  // Tile layer swap
  useEffect(() => {
    if (!leafletMap.current || !leafletReady) return;
    const L = window.L;
    if (tileLayerRef.current) leafletMap.current.removeLayer(tileLayerRef.current);
    const urls: Record<typeof mapStyle, string> = {
      dark: "https://tiles.stadiamaps.com/tiles/alidade_smooth_dark/{z}/{x}/{y}{r}.png",
      satellite: "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
      topo: "https://{s}.tile.opentopomap.org/{z}/{x}/{y}.png",
    };
    tileLayerRef.current = L.tileLayer(urls[mapStyle], { attribution: "© Map contributors", maxZoom: 20 }).addTo(leafletMap.current);
  }, [mapStyle, leafletReady]);

  // Drone marker live update — driven by WS telemetry at 10Hz
  useEffect(() => {
    if (!droneMarkerRef.current || lat == null || lng == null) return;
    const L = window.L;
    const pos: [number, number] = [lat, lng];
    droneMarkerRef.current.setLatLng(pos);
    droneCircleRef.current?.setLatLng(pos);
    const color = isTracking ? "#f59e0b" : "#22c55e";
    droneMarkerRef.current.setIcon(makeDroneIcon(L, color));
    droneMarkerRef.current.setPopupContent(
      `<b>Drone</b><br>Mode: ${trackingMode.toUpperCase()}<br>Alt: ${altM?.toFixed(1)}m<br>Battery: ${batteryPct?.toFixed(0)}%`
    );
    (droneCircleRef.current as any)?.setStyle({ color, fillColor: color });
  }, [lat, lng, altM, batteryPct, isTracking, trackingMode]);

  // Detection markers
  useEffect(() => {
    if (!detectionLayerRef.current || !leafletReady) return;
    const L = window.L;
    detectionLayerRef.current.clearLayers();
    (detections ?? []).filter(d => d.droneLatitude != null && d.droneLongitude != null).forEach(detection => {
      const dLat = detection.droneLatitude!;
      const dLng = detection.droneLongitude!;
      const hasHogs = detection.hogsDetected;
      const icon = L.divIcon({
        className: "",
        html: `<div style="width:22px;height:22px;background:${hasHogs ? "#ef4444" : "#374151"};border:2px solid ${hasHogs ? "#dc2626" : "#4b5563"};border-radius:50%;display:flex;align-items:center;justify-content:center;box-shadow:0 0 8px ${hasHogs ? "#ef444488" : "#37415188"};">
          <span style="color:white;font-size:10px;font-weight:bold;">${hasHogs ? detection.hogCount : "?"}</span></div>`,
        iconSize: [22, 22], iconAnchor: [11, 11],
      });
      const marker = L.marker([dLat, dLng], { icon })
        .bindPopup(`<b>${hasHogs ? `${detection.hogCount} Hog(s)` : "No Hogs"}</b><br>${(detection.confidence * 100).toFixed(0)}% conf · ${timeSince(detection.createdAt)}`);
      marker.on("click", () => setSelectedDetection(detection.id));
      detectionLayerRef.current!.addLayer(marker);
      if (hasHogs) L.circle([dLat, dLng], { radius: 40, color: "#ef4444", fillColor: "#ef4444", fillOpacity: 0.1, weight: 1 }).addTo(detectionLayerRef.current!);
    });
  }, [detections, leafletReady]);

  const selectedDet = detections?.find(d => d.id === selectedDetection);
  const withCoords = (detections ?? []).filter(d => d.droneLatitude != null);
  const hogDetections = withCoords.filter(d => d.hogsDetected);

  const flyToDrone = () => {
    if (!leafletMap.current || lat == null || lng == null) return;
    leafletMap.current.flyTo([lat, lng], 16, { duration: 1.2 });
  };

  return (
    <div className="space-y-4">
      <div className="flex items-center justify-between">
        <div>
          <h2 className="text-xl font-bold tracking-wider uppercase">Live Map</h2>
          <p className="text-xs text-muted-foreground uppercase tracking-wider mt-0.5">Drone GPS + Detection Locations</p>
        </div>
        <div className="flex items-center gap-3">
          {/* WebSocket status badge */}
          <div className={cn(
            "flex items-center gap-1.5 px-2 py-1 rounded-sm border text-xs font-mono uppercase tracking-wider",
            wsStatus === "connected" ? "border-green-500/30 text-green-400 bg-green-500/5" :
            wsStatus === "connecting" ? "border-amber-500/30 text-amber-400 bg-amber-500/5 animate-pulse" :
            "border-red-500/30 text-red-400 bg-red-500/5"
          )}>
            {wsStatus === "connected" ? <Wifi className="w-3 h-3" /> : <WifiOff className="w-3 h-3" />}
            {wsStatus === "connected" ? "Live" : wsStatus}
          </div>
          {(["dark", "satellite", "topo"] as const).map(style => (
            <button key={style} data-testid={`map-style-${style}`} onClick={() => setMapStyle(style)}
              className={cn("px-3 py-1.5 text-xs font-mono uppercase tracking-wider border transition-colors rounded-sm",
                mapStyle === style ? "bg-primary/10 border-primary/40 text-primary" : "border-border text-muted-foreground hover:text-foreground hover:border-muted-foreground"
              )}>
              {style}
            </button>
          ))}
        </div>
      </div>

      <div className="grid grid-cols-1 lg:grid-cols-4 gap-4">
        <div className="lg:col-span-3 relative">
          <div ref={mapRef} data-testid="map-container" className="w-full h-[500px] rounded border border-border overflow-hidden bg-card" />
          {!leafletReady && (
            <div className="absolute inset-0 flex items-center justify-center bg-card rounded border border-border">
              <span className="text-muted-foreground text-sm font-mono uppercase tracking-wider animate-pulse">Loading map...</span>
            </div>
          )}
          <div className="absolute bottom-4 left-4 z-[1000] bg-card/90 border border-border rounded p-3 space-y-2 backdrop-blur-sm text-xs font-mono">
            {[
              { color: "#22c55e", label: "Drone (idle)" },
              { color: "#f59e0b", label: "Drone (tracking)" },
              { color: "#ef4444", label: "Hog detected" },
              { color: "#374151", label: "No hogs" },
            ].map(({ color, label }) => (
              <div key={label} className="flex items-center gap-2">
                <span className="w-4 h-4 rounded-full shrink-0" style={{ background: color }} />
                <span className="text-muted-foreground uppercase tracking-wider">{label}</span>
              </div>
            ))}
          </div>
        </div>

        <div className="flex flex-col gap-3">
          <div className="bg-card border border-border rounded p-3 space-y-2">
            <div className="text-xs font-mono uppercase tracking-wider text-muted-foreground border-b border-border pb-2">Drone Position</div>
            <div className="space-y-1.5 text-xs font-mono">
              {[
                { label: "LAT", value: formatCoord(lat) },
                { label: "LNG", value: formatCoord(lng) },
                { label: "ALT", value: altM != null ? `${altM.toFixed(1)} m` : "—" },
                { label: "SPD", value: speedMs != null ? `${speedMs.toFixed(1)} m/s` : "—" },
                { label: "HDG", value: headingDeg != null ? `${headingDeg.toFixed(0)}°` : "—" },
                { label: "BAT", value: batteryPct != null ? `${batteryPct.toFixed(0)}%` : "—" },
              ].map(({ label, value }) => (
                <div key={label} className="flex justify-between">
                  <span className="text-muted-foreground">{label}</span>
                  <span className={cn("text-foreground", label === "BAT" && batteryPct != null && batteryPct < 20 ? "text-red-400" : "")}>
                    {value}
                  </span>
                </div>
              ))}
              <div className="flex justify-between">
                <span className="text-muted-foreground">MODE</span>
                <span className={isTracking ? "text-amber-400" : "text-green-400"}>
                  {trackingMode.toUpperCase()}
                </span>
              </div>
            </div>
            <button data-testid="btn-fly-to-drone" onClick={flyToDrone}
              className="w-full mt-1 px-3 py-1.5 text-xs font-mono uppercase tracking-wider border border-primary/30 text-primary hover:bg-primary/10 transition-colors rounded-sm">
              Center on Drone
            </button>
          </div>

          <div className="bg-card border border-border rounded p-3 space-y-2">
            <div className="text-xs font-mono uppercase tracking-wider text-muted-foreground border-b border-border pb-2">Map Summary</div>
            <div className="space-y-1.5 text-xs font-mono">
              <div className="flex justify-between"><span className="text-muted-foreground">Plotted</span><span>{withCoords.length}</span></div>
              <div className="flex justify-between"><span className="text-muted-foreground">Hog Sites</span><span className="text-red-400">{hogDetections.length}</span></div>
              <div className="flex justify-between"><span className="text-muted-foreground">Total Hogs</span><span className="text-amber-400">{hogDetections.reduce((s, d) => s + d.hogCount, 0)}</span></div>
            </div>
          </div>

          <div className="bg-card border border-border rounded p-3 flex-1">
            <div className="text-xs font-mono uppercase tracking-wider text-muted-foreground border-b border-border pb-2 mb-2">Recent Detections</div>
            <div className="space-y-1.5 overflow-y-auto max-h-48">
              {withCoords.length === 0 ? (
                <p className="text-xs text-muted-foreground font-mono">No GPS-tagged detections yet.</p>
              ) : (
                withCoords.slice(0, 10).map(d => (
                  <button key={d.id} data-testid={`map-detection-${d.id}`}
                    onClick={() => {
                      setSelectedDetection(d.id);
                      if (leafletMap.current && d.droneLatitude && d.droneLongitude)
                        leafletMap.current.flyTo([d.droneLatitude, d.droneLongitude], 17, { duration: 1 });
                    }}
                    className={cn("w-full text-left flex items-center gap-2 px-2 py-1.5 rounded-sm text-xs font-mono transition-colors",
                      selectedDetection === d.id ? "bg-primary/10 border border-primary/20 text-primary" : "hover:bg-muted text-muted-foreground hover:text-foreground"
                    )}>
                    <span className={cn("w-2 h-2 rounded-full shrink-0", d.hogsDetected ? "bg-red-500" : "bg-muted-foreground")} />
                    <span className="flex-1 truncate">{d.hogsDetected ? `${d.hogCount} hog${d.hogCount !== 1 ? "s" : ""}` : "No hogs"}</span>
                    <span className="text-[10px] text-muted-foreground shrink-0">{timeSince(d.createdAt)}</span>
                  </button>
                ))
              )}
            </div>
          </div>
        </div>
      </div>

      {selectedDet && (
        <div className="bg-card border border-border rounded p-4 space-y-2">
          <div className="flex items-center justify-between">
            <span className="text-xs font-mono uppercase tracking-wider text-muted-foreground">Detection #{selectedDet.id}</span>
            <button data-testid="btn-close-detection-detail" onClick={() => setSelectedDetection(null)}
              className="text-xs text-muted-foreground hover:text-foreground font-mono uppercase">Close</button>
          </div>
          <div className="grid grid-cols-2 md:grid-cols-4 gap-4 text-xs font-mono">
            {[
              { label: "Hogs", value: selectedDet.hogCount, cls: selectedDet.hogsDetected ? "text-red-400" : "text-muted-foreground" },
              { label: "Confidence", value: `${(selectedDet.confidence * 100).toFixed(0)}%`, cls: "text-amber-400" },
              { label: "Altitude", value: `${selectedDet.droneAltitude?.toFixed(1) ?? "—"} m`, cls: "text-foreground" },
              { label: "Time", value: timeSince(selectedDet.createdAt), cls: "text-foreground" },
            ].map(({ label, value, cls }) => (
              <div key={label}>
                <div className="text-muted-foreground uppercase tracking-wider mb-1">{label}</div>
                <div className={cn("text-lg font-bold", cls)}>{value}</div>
              </div>
            ))}
          </div>
          {selectedDet.aiAnalysis && (
            <p className="text-xs text-muted-foreground border-t border-border pt-2 font-mono leading-relaxed">{selectedDet.aiAnalysis}</p>
          )}
        </div>
      )}
    </div>
  );
}
