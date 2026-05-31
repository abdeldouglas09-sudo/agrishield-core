import { useEffect, useRef, useState } from "react";
import { useGetDroneStatus, useListDetections, getGetDroneStatusQueryKey, getListDetectionsQueryKey } from "@workspace/api-client-react";
import { useQueryClient } from "@tanstack/react-query";
import type { Map as LeafletMap, Marker, Circle, TileLayer, LayerGroup } from "leaflet";
import { cn } from "@/lib/utils";

declare global {
  interface Window {
    L: typeof import("leaflet");
  }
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

export default function MapPage() {
  const mapRef = useRef<HTMLDivElement>(null);
  const leafletMap = useRef<LeafletMap | null>(null);
  const droneMarkerRef = useRef<Marker | null>(null);
  const droneCircleRef = useRef<Circle | null>(null);
  const detectionLayerRef = useRef<LayerGroup | null>(null);
  const tileLayerRef = useRef<TileLayer | null>(null);
  const [leafletReady, setLeafletReady] = useState(false);
  const [selectedDetection, setSelectedDetection] = useState<number | null>(null);
  const [mapStyle, setMapStyle] = useState<"satellite" | "topo" | "dark">("dark");
  const queryClient = useQueryClient();

  const { data: droneStatus } = useGetDroneStatus({
    query: {
      queryKey: getGetDroneStatusQueryKey(),
      refetchInterval: 3000,
    },
  });

  const { data: detections } = useListDetections(
    { limit: 100 },
    {
      query: {
        queryKey: getListDetectionsQueryKey({ limit: 100 }),
        refetchInterval: 5000,
      },
    }
  );

  // Load Leaflet CSS + JS dynamically
  useEffect(() => {
    if (document.getElementById("leaflet-css")) {
      setLeafletReady(true);
      return;
    }
    const link = document.createElement("link");
    link.id = "leaflet-css";
    link.rel = "stylesheet";
    link.href = "https://unpkg.com/leaflet@1.9.4/dist/leaflet.css";
    document.head.appendChild(link);

    const script = document.createElement("script");
    script.src = "https://unpkg.com/leaflet@1.9.4/dist/leaflet.js";
    script.onload = () => setLeafletReady(true);
    document.head.appendChild(script);
  }, []);

  // Init map
  useEffect(() => {
    if (!leafletReady || !mapRef.current || leafletMap.current) return;
    const L = window.L;

    const lat = droneStatus?.latitude ?? 30.2672;
    const lng = droneStatus?.longitude ?? -97.7431;

    const map = L.map(mapRef.current, {
      center: [lat, lng],
      zoom: 15,
      zoomControl: true,
    });
    leafletMap.current = map;

    const darkTile = L.tileLayer(
      "https://tiles.stadiamaps.com/tiles/alidade_smooth_dark/{z}/{x}/{y}{r}.png",
      { attribution: "© Stadia Maps", maxZoom: 20 }
    );
    darkTile.addTo(map);
    tileLayerRef.current = darkTile;

    const detectionLayer = L.layerGroup().addTo(map);
    detectionLayerRef.current = detectionLayer;

    // Drone marker (custom icon)
    const droneIcon = L.divIcon({
      className: "",
      html: `<div style="width:28px;height:28px;background:#22c55e;border:2px solid #16a34a;border-radius:50%;display:flex;align-items:center;justify-content:center;box-shadow:0 0 12px #22c55e88;font-size:14px;">
        <svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="white" stroke-width="2.5">
          <path d="M12 2L2 7l10 5 10-5-10-5z"/><path d="M2 17l10 5 10-5"/><path d="M2 12l10 5 10-5"/>
        </svg>
      </div>`,
      iconSize: [28, 28],
      iconAnchor: [14, 14],
    });

    const dMarker = L.marker([lat, lng], { icon: droneIcon })
      .bindPopup("<b>Drone</b><br>Current position")
      .addTo(map);
    droneMarkerRef.current = dMarker;

    const dCircle = L.circle([lat, lng], {
      radius: 80,
      color: "#22c55e",
      fillColor: "#22c55e",
      fillOpacity: 0.06,
      weight: 1,
      dashArray: "4 4",
    }).addTo(map);
    droneCircleRef.current = dCircle;
  }, [leafletReady]);

  // Update tile layer on style change
  useEffect(() => {
    if (!leafletMap.current || !leafletReady) return;
    const L = window.L;
    if (tileLayerRef.current) {
      leafletMap.current.removeLayer(tileLayerRef.current);
    }
    const urls: Record<typeof mapStyle, string> = {
      dark: "https://tiles.stadiamaps.com/tiles/alidade_smooth_dark/{z}/{x}/{y}{r}.png",
      satellite: "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
      topo: "https://{s}.tile.opentopomap.org/{z}/{x}/{y}.png",
    };
    tileLayerRef.current = L.tileLayer(urls[mapStyle], {
      attribution: "© Map contributors",
      maxZoom: 20,
    }).addTo(leafletMap.current);
  }, [mapStyle, leafletReady]);

  // Update drone marker
  useEffect(() => {
    if (!droneMarkerRef.current || !droneStatus?.latitude || !droneStatus?.longitude) return;
    const L = window.L;
    const pos: [number, number] = [droneStatus.latitude, droneStatus.longitude];
    droneMarkerRef.current.setLatLng(pos);
    droneCircleRef.current?.setLatLng(pos);
    const color = droneStatus.isTracking ? "#f59e0b" : "#22c55e";
    droneMarkerRef.current.setPopupContent(
      `<b>Drone</b><br>Mode: ${droneStatus.trackingMode.toUpperCase()}<br>Alt: ${droneStatus.altitude?.toFixed(1)}m<br>Battery: ${droneStatus.batteryLevel?.toFixed(0)}%`
    );
    if (droneCircleRef.current) {
      const c = droneCircleRef.current as any;
      c.setStyle({ color, fillColor: color });
    }
    if (droneMarkerRef.current) {
      const icon = L.divIcon({
        className: "",
        html: `<div style="width:28px;height:28px;background:${color};border:2px solid ${color};border-radius:50%;display:flex;align-items:center;justify-content:center;box-shadow:0 0 12px ${color}88;font-size:14px;">
          <svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="white" stroke-width="2.5">
            <path d="M12 2L2 7l10 5 10-5-10-5z"/><path d="M2 17l10 5 10-5"/><path d="M2 12l10 5 10-5"/>
          </svg>
        </div>`,
        iconSize: [28, 28],
        iconAnchor: [14, 14],
      });
      droneMarkerRef.current.setIcon(icon);
    }
  }, [droneStatus]);

  // Update detection markers
  useEffect(() => {
    if (!detectionLayerRef.current || !leafletReady) return;
    const L = window.L;
    detectionLayerRef.current.clearLayers();

    const withCoords = (detections ?? []).filter(
      (d) => d.droneLatitude != null && d.droneLongitude != null
    );

    withCoords.forEach((detection) => {
      const lat = detection.droneLatitude!;
      const lng = detection.droneLongitude!;
      const hasHogs = detection.hogsDetected;

      const icon = L.divIcon({
        className: "",
        html: `<div style="width:22px;height:22px;background:${hasHogs ? "#ef4444" : "#374151"};border:2px solid ${hasHogs ? "#dc2626" : "#4b5563"};border-radius:50%;display:flex;align-items:center;justify-content:center;box-shadow:0 0 8px ${hasHogs ? "#ef444488" : "#37415188"};">
          <span style="color:white;font-size:10px;font-weight:bold;">${hasHogs ? detection.hogCount : "?"}</span>
        </div>`,
        iconSize: [22, 22],
        iconAnchor: [11, 11],
      });

      const marker = L.marker([lat, lng], { icon }).bindPopup(
        `<b>${hasHogs ? `${detection.hogCount} Hog${detection.hogCount !== 1 ? "s" : ""} Detected` : "No Hogs"}</b><br>Confidence: ${(detection.confidence * 100).toFixed(0)}%<br>${timeSince(detection.createdAt)}`
      );
      marker.on("click", () => setSelectedDetection(detection.id));
      detectionLayerRef.current!.addLayer(marker);

      if (hasHogs) {
        L.circle([lat, lng], {
          radius: 40,
          color: "#ef4444",
          fillColor: "#ef4444",
          fillOpacity: 0.1,
          weight: 1,
        }).addTo(detectionLayerRef.current!);
      }
    });
  }, [detections, leafletReady]);

  const selectedDet = detections?.find((d) => d.id === selectedDetection);
  const withCoords = (detections ?? []).filter((d) => d.droneLatitude != null);
  const hogDetections = withCoords.filter((d) => d.hogsDetected);

  const flyToDrone = () => {
    if (!leafletMap.current || !droneStatus?.latitude || !droneStatus?.longitude) return;
    leafletMap.current.flyTo([droneStatus.latitude, droneStatus.longitude], 16, { duration: 1.2 });
  };

  return (
    <div className="space-y-4">
      <div className="flex items-center justify-between">
        <div>
          <h2 className="text-xl font-bold tracking-wider uppercase text-foreground">Live Map</h2>
          <p className="text-xs text-muted-foreground uppercase tracking-wider mt-0.5">
            Drone GPS + Detection Locations
          </p>
        </div>
        <div className="flex items-center gap-2">
          {(["dark", "satellite", "topo"] as const).map((style) => (
            <button
              key={style}
              data-testid={`map-style-${style}`}
              onClick={() => setMapStyle(style)}
              className={cn(
                "px-3 py-1.5 text-xs font-mono uppercase tracking-wider border transition-colors rounded-sm",
                mapStyle === style
                  ? "bg-primary/10 border-primary/40 text-primary"
                  : "border-border text-muted-foreground hover:text-foreground hover:border-muted-foreground"
              )}
            >
              {style}
            </button>
          ))}
        </div>
      </div>

      <div className="grid grid-cols-1 lg:grid-cols-4 gap-4">
        {/* Map */}
        <div className="lg:col-span-3 relative">
          <div
            ref={mapRef}
            className="w-full h-[500px] rounded border border-border overflow-hidden bg-card"
            data-testid="map-container"
          />
          {!leafletReady && (
            <div className="absolute inset-0 flex items-center justify-center bg-card rounded border border-border">
              <span className="text-muted-foreground text-sm font-mono uppercase tracking-wider animate-pulse">
                Loading map...
              </span>
            </div>
          )}
          {/* Map legend */}
          <div className="absolute bottom-4 left-4 z-[1000] bg-card/90 border border-border rounded p-3 space-y-2 backdrop-blur-sm text-xs font-mono">
            <div className="flex items-center gap-2">
              <span className="w-4 h-4 rounded-full bg-green-500 inline-block shrink-0" />
              <span className="text-muted-foreground uppercase tracking-wider">Drone (idle)</span>
            </div>
            <div className="flex items-center gap-2">
              <span className="w-4 h-4 rounded-full bg-amber-500 inline-block shrink-0" />
              <span className="text-muted-foreground uppercase tracking-wider">Drone (tracking)</span>
            </div>
            <div className="flex items-center gap-2">
              <span className="w-4 h-4 rounded-full bg-red-500 inline-block shrink-0" />
              <span className="text-muted-foreground uppercase tracking-wider">Hog detected</span>
            </div>
            <div className="flex items-center gap-2">
              <span className="w-4 h-4 rounded-full bg-muted inline-block shrink-0" />
              <span className="text-muted-foreground uppercase tracking-wider">No hogs</span>
            </div>
          </div>
        </div>

        {/* Side panel */}
        <div className="flex flex-col gap-3">
          {/* Drone telemetry */}
          <div className="bg-card border border-border rounded p-3 space-y-2">
            <div className="text-xs font-mono uppercase tracking-wider text-muted-foreground border-b border-border pb-2">
              Drone Position
            </div>
            <div className="space-y-1.5 text-xs font-mono">
              <div className="flex justify-between">
                <span className="text-muted-foreground">LAT</span>
                <span className="text-foreground">{formatCoord(droneStatus?.latitude)}</span>
              </div>
              <div className="flex justify-between">
                <span className="text-muted-foreground">LNG</span>
                <span className="text-foreground">{formatCoord(droneStatus?.longitude)}</span>
              </div>
              <div className="flex justify-between">
                <span className="text-muted-foreground">ALT</span>
                <span className="text-foreground">{droneStatus?.altitude?.toFixed(1) ?? "—"} m</span>
              </div>
              <div className="flex justify-between">
                <span className="text-muted-foreground">MODE</span>
                <span className={cn(
                  "uppercase",
                  droneStatus?.isTracking ? "text-amber-400" : "text-green-400"
                )}>
                  {droneStatus?.trackingMode ?? "—"}
                </span>
              </div>
            </div>
            <button
              data-testid="btn-fly-to-drone"
              onClick={flyToDrone}
              className="w-full mt-1 px-3 py-1.5 text-xs font-mono uppercase tracking-wider border border-primary/30 text-primary hover:bg-primary/10 transition-colors rounded-sm"
            >
              Center on Drone
            </button>
          </div>

          {/* Stats */}
          <div className="bg-card border border-border rounded p-3 space-y-2">
            <div className="text-xs font-mono uppercase tracking-wider text-muted-foreground border-b border-border pb-2">
              Map Summary
            </div>
            <div className="space-y-1.5 text-xs font-mono">
              <div className="flex justify-between">
                <span className="text-muted-foreground">Plotted</span>
                <span className="text-foreground">{withCoords.length}</span>
              </div>
              <div className="flex justify-between">
                <span className="text-muted-foreground">Hog Sites</span>
                <span className="text-red-400">{hogDetections.length}</span>
              </div>
              <div className="flex justify-between">
                <span className="text-muted-foreground">Total Hogs</span>
                <span className="text-amber-400">
                  {hogDetections.reduce((s, d) => s + d.hogCount, 0)}
                </span>
              </div>
            </div>
          </div>

          {/* Recent detections list */}
          <div className="bg-card border border-border rounded p-3 flex-1 min-h-0 overflow-hidden">
            <div className="text-xs font-mono uppercase tracking-wider text-muted-foreground border-b border-border pb-2 mb-2">
              Recent Detections
            </div>
            <div className="space-y-1.5 overflow-y-auto max-h-48">
              {withCoords.length === 0 ? (
                <p className="text-xs text-muted-foreground font-mono">
                  No GPS-tagged detections yet.
                </p>
              ) : (
                withCoords.slice(0, 10).map((d) => (
                  <button
                    key={d.id}
                    data-testid={`map-detection-${d.id}`}
                    onClick={() => {
                      setSelectedDetection(d.id);
                      if (leafletMap.current && d.droneLatitude && d.droneLongitude) {
                        leafletMap.current.flyTo([d.droneLatitude, d.droneLongitude], 17, { duration: 1 });
                      }
                    }}
                    className={cn(
                      "w-full text-left flex items-center gap-2 px-2 py-1.5 rounded-sm text-xs font-mono transition-colors",
                      selectedDetection === d.id
                        ? "bg-primary/10 border border-primary/20 text-primary"
                        : "hover:bg-muted text-muted-foreground hover:text-foreground"
                    )}
                  >
                    <span className={cn(
                      "w-2 h-2 rounded-full shrink-0",
                      d.hogsDetected ? "bg-red-500" : "bg-muted-foreground"
                    )} />
                    <span className="flex-1 truncate">
                      {d.hogsDetected ? `${d.hogCount} hog${d.hogCount !== 1 ? "s" : ""}` : "No hogs"}
                    </span>
                    <span className="text-[10px] text-muted-foreground shrink-0">{timeSince(d.createdAt)}</span>
                  </button>
                ))
              )}
            </div>
          </div>
        </div>
      </div>

      {/* Selected detection detail */}
      {selectedDet && (
        <div className="bg-card border border-border rounded p-4 space-y-2">
          <div className="flex items-center justify-between">
            <span className="text-xs font-mono uppercase tracking-wider text-muted-foreground">
              Detection #{selectedDet.id} Detail
            </span>
            <button
              data-testid="btn-close-detection-detail"
              onClick={() => setSelectedDetection(null)}
              className="text-xs text-muted-foreground hover:text-foreground font-mono uppercase"
            >
              Close
            </button>
          </div>
          <div className="grid grid-cols-2 md:grid-cols-4 gap-4 text-xs font-mono">
            <div>
              <div className="text-muted-foreground uppercase tracking-wider mb-1">Hogs</div>
              <div className={cn("text-lg font-bold", selectedDet.hogsDetected ? "text-red-400" : "text-muted-foreground")}>
                {selectedDet.hogCount}
              </div>
            </div>
            <div>
              <div className="text-muted-foreground uppercase tracking-wider mb-1">Confidence</div>
              <div className="text-lg font-bold text-amber-400">
                {(selectedDet.confidence * 100).toFixed(0)}%
              </div>
            </div>
            <div>
              <div className="text-muted-foreground uppercase tracking-wider mb-1">Altitude</div>
              <div className="text-lg font-bold text-foreground">
                {selectedDet.droneAltitude?.toFixed(1) ?? "—"} m
              </div>
            </div>
            <div>
              <div className="text-muted-foreground uppercase tracking-wider mb-1">Time</div>
              <div className="text-lg font-bold text-foreground">{timeSince(selectedDet.createdAt)}</div>
            </div>
          </div>
          {selectedDet.aiAnalysis && (
            <p className="text-xs text-muted-foreground border-t border-border pt-2 font-mono leading-relaxed">
              {selectedDet.aiAnalysis}
            </p>
          )}
        </div>
      )}
    </div>
  );
}
