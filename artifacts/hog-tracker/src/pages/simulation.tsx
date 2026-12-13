import { useState } from "react";
import {
  useGetSimStatus, useGetSimConfig, useGetSimWaypoints,
  useStartSim, useStopSim, useUpdateSimConfig, useSetSimWaypoints,
  getGetSimStatusQueryKey, getGetSimConfigQueryKey, getGetSimWaypointsQueryKey,
} from "@workspace/api-client-react";
import { useQueryClient } from "@tanstack/react-query";
import { cn } from "@/lib/utils";
import { Play, Square, Settings, Wifi, WifiOff, Map, Navigation } from "lucide-react";

const PATTERNS = ["patrol", "circle", "grid", "hover"] as const;
type Pattern = typeof PATTERNS[number];

const PATTERN_DESC: Record<Pattern, string> = {
  patrol: "Follows a sequence of GPS waypoints in a loop",
  circle: "Orbits a fixed center point at a set radius",
  grid: "Lawnmower search pattern across a rectangular area",
  hover: "Stays at current position (stationary)",
};

function StatusBadge({ ok, label }: { ok: boolean; label: string }) {
  return (
    <span className={cn(
      "inline-flex items-center gap-1.5 px-2 py-0.5 rounded-sm text-xs font-mono uppercase tracking-wider border",
      ok ? "border-green-500/30 text-green-400 bg-green-500/5" : "border-red-500/30 text-red-400 bg-red-500/5"
    )}>
      <span className={cn("w-1.5 h-1.5 rounded-full", ok ? "bg-green-400 animate-pulse" : "bg-red-400")} />
      {label}
    </span>
  );
}

export default function SimulationPage() {
  const queryClient = useQueryClient();
  const [editingConfig, setEditingConfig] = useState(false);
  const [editingWaypoints, setEditingWaypoints] = useState(false);
  const [waypointText, setWaypointText] = useState("");

  const invalidate = () => {
    queryClient.invalidateQueries({ queryKey: getGetSimStatusQueryKey() });
    queryClient.invalidateQueries({ queryKey: getGetSimConfigQueryKey() });
    queryClient.invalidateQueries({ queryKey: getGetSimWaypointsQueryKey() });
  };

  const { data: status, isLoading: statusLoading } = useGetSimStatus({
    query: { queryKey: getGetSimStatusQueryKey(), refetchInterval: 2000 },
  });
  const { data: config } = useGetSimConfig({
    query: { queryKey: getGetSimConfigQueryKey() },
  });
  const { data: waypointsData } = useGetSimWaypoints({
    query: { queryKey: getGetSimWaypointsQueryKey() },
  });

  const startSim = useStartSim({ mutation: { onSuccess: invalidate } });
  const stopSim = useStopSim({ mutation: { onSuccess: invalidate } });
  const updateConfig = useUpdateSimConfig({ mutation: { onSuccess: () => { invalidate(); setEditingConfig(false); } } });
  const setWaypoints = useSetSimWaypoints({ mutation: { onSuccess: () => { invalidate(); setEditingWaypoints(false); } } });

  // Local form state
  const [localConfig, setLocalConfig] = useState<Record<string, string | number | boolean>>({});

  const handleConfigSave = () => {
    if (!config) return;
    const merged = { ...config, ...localConfig };
    updateConfig.mutate({ data: merged });
  };

  const handleWaypointSave = () => {
    try {
      const lines = waypointText.trim().split("\n").filter(Boolean);
      const waypoints = lines.map(line => {
        const [lat, lng, label] = line.split(",").map(s => s.trim());
        return { lat: parseFloat(lat), lng: parseFloat(lng), label: label || undefined };
      });
      if (waypoints.some(w => isNaN(w.lat) || isNaN(w.lng))) throw new Error("Invalid lat/lng");
      setWaypoints.mutate({ data: { waypoints } });
    } catch (e) {
      alert("Invalid waypoints format. Use: lat, lng, label (one per line)");
    }
  };

  return (
    <div className="space-y-6">
      <div>
        <h2 className="text-xl font-bold tracking-wider uppercase">Simulation Control</h2>
        <p className="text-xs text-muted-foreground uppercase tracking-wider mt-0.5">
          Demo Simulator (UI only) · Python Flight Engine · Detection Loop
        </p>
      </div>

      {/* Status overview */}
      <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
        {/* Left: sim status */}
        <div className="bg-card border border-border rounded p-4 space-y-4">
          <div className="flex items-center justify-between">
            <span className="text-xs font-mono uppercase tracking-wider text-muted-foreground">Simulator</span>
            {statusLoading ? (
              <span className="text-xs text-muted-foreground animate-pulse font-mono">Loading...</span>
            ) : (
              <StatusBadge ok={status?.running ?? false} label={status?.running ? "Running" : "Stopped"} />
            )}
          </div>

          <div className="grid grid-cols-2 gap-3 text-xs font-mono">
            {[
              { label: "Mode", value: status?.mode?.toUpperCase() ?? "—" },
              { label: "Pattern", value: status?.flightPattern?.toUpperCase() ?? "—" },
              { label: "Tick Rate", value: status?.tickRateHz ? `${status.tickRateHz} Hz` : "—" },
              { label: "Uptime", value: status?.uptimeSeconds != null ? `${status.uptimeSeconds.toFixed(0)}s` : "—" },
              { label: "WS Clients", value: status?.wsClientsConnected ?? 0 },
              { label: "Det. Loop", value: status?.detectionLoopEnabled ? `Every ${status.detectionIntervalSeconds}s` : "Off" },
            ].map(({ label, value }) => (
              <div key={label}>
                <div className="text-muted-foreground uppercase tracking-wider text-[10px]">{label}</div>
                <div className="text-foreground mt-0.5">{String(value)}</div>
              </div>
            ))}
          </div>

          <div className="flex gap-2 pt-2 border-t border-border">
            <button
              data-testid="btn-start-sim"
              onClick={() => startSim.mutate()}
              disabled={status?.running || startSim.isPending}
              className="flex-1 flex items-center justify-center gap-2 px-3 py-2 text-xs font-mono uppercase tracking-wider rounded-sm border border-green-500/30 text-green-400 hover:bg-green-500/10 disabled:opacity-40 disabled:cursor-not-allowed transition-colors"
            >
              <Play className="w-3.5 h-3.5" />
              Start Simulator
            </button>
            <button
              data-testid="btn-stop-sim"
              onClick={() => stopSim.mutate()}
              disabled={!status?.running || stopSim.isPending}
              className="flex-1 flex items-center justify-center gap-2 px-3 py-2 text-xs font-mono uppercase tracking-wider rounded-sm border border-red-500/30 text-red-400 hover:bg-red-500/10 disabled:opacity-40 disabled:cursor-not-allowed transition-colors"
            >
              <Square className="w-3.5 h-3.5" />
              Stop Simulator
            </button>
          </div>
        </div>

        {/* Right: Python flight engine status (it owns the drone) */}
        <div className="bg-card border border-border rounded p-4 space-y-4">
          <div className="flex items-center justify-between">
            <span className="text-xs font-mono uppercase tracking-wider text-muted-foreground">Flight Engine (Python)</span>
            {status?.engineDroneConnected ? <Wifi className="w-4 h-4 text-green-400" /> : <WifiOff className="w-4 h-4 text-muted-foreground" />}
          </div>

          <div className="space-y-3 text-xs font-mono">
            <div className="flex items-center justify-between">
              <span className="text-muted-foreground">Engine</span>
              <StatusBadge ok={status?.engineReachable ?? false} label={status?.engineReachable ? "Reachable" : "Offline"} />
            </div>
            <div className="flex items-center justify-between">
              <span className="text-muted-foreground">Drone Link</span>
              <StatusBadge ok={status?.engineDroneConnected ?? false} label={status?.engineDroneConnected ? "Heartbeat OK" : "No heartbeat"} />
            </div>
            <div className="flex items-center justify-between">
              <span className="text-muted-foreground">Drone Type</span>
              <span className="text-foreground uppercase">{status?.engineDroneType ?? "—"}</span>
            </div>
            <div className="flex items-center justify-between">
              <span className="text-muted-foreground">Engine URL</span>
              <span className="text-foreground">{status?.engineUrl ?? "—"}</span>
            </div>
            {status?.engineError && (
              <div className="text-red-400 break-words">{status.engineError}</div>
            )}
          </div>

          <div className="mt-2 p-3 bg-muted/20 border border-border rounded text-xs font-mono text-muted-foreground space-y-1.5">
            <div className="text-foreground uppercase tracking-wider text-[10px] mb-2">The Python engine flies the drone</div>
            <div>1. Run it: <span className="text-amber-400">cd artifacts/vision-engine &amp;&amp; ./start.sh</span></div>
            <div>2. Pick the drone in config.yaml: <span className="text-amber-400">drone.type: sim | mavlink</span></div>
            <div>3. SITL: <span className="text-amber-400">connection: tcp:127.0.0.1:5760</span></div>
            <div>4. The demo simulator here is UI-only and stops when the engine is up</div>
          </div>
        </div>
      </div>

      {/* Config editor */}
      <div className="bg-card border border-border rounded p-4 space-y-4">
        <div className="flex items-center justify-between">
          <span className="text-xs font-mono uppercase tracking-wider text-muted-foreground flex items-center gap-2">
            <Settings className="w-4 h-4" /> Flight Configuration
          </span>
          <button
            data-testid="btn-toggle-config"
            onClick={() => { setEditingConfig(!editingConfig); setLocalConfig({}); }}
            className="text-xs font-mono uppercase tracking-wider text-primary hover:text-primary/80 transition-colors"
          >
            {editingConfig ? "Cancel" : "Edit"}
          </button>
        </div>

        {config && (
          <div className="grid grid-cols-2 md:grid-cols-3 lg:grid-cols-4 gap-4">
            {/* Flight pattern */}
            <div className="col-span-full">
              <div className="text-[10px] font-mono uppercase tracking-wider text-muted-foreground mb-2">Flight Pattern</div>
              <div className="grid grid-cols-2 md:grid-cols-4 gap-2">
                {PATTERNS.map(p => (
                  <button
                    key={p}
                    data-testid={`pattern-${p}`}
                    disabled={!editingConfig}
                    onClick={() => editingConfig && setLocalConfig(c => ({ ...c, flightPattern: p }))}
                    className={cn(
                      "flex flex-col gap-1 p-3 rounded-sm border text-left transition-colors",
                      (localConfig.flightPattern ?? config.flightPattern) === p
                        ? "border-primary/40 bg-primary/10 text-primary"
                        : "border-border text-muted-foreground",
                      editingConfig ? "cursor-pointer hover:border-primary/20" : "cursor-default"
                    )}
                  >
                    <span className="text-xs font-mono uppercase tracking-wider font-bold">{p}</span>
                    <span className="text-[10px] leading-tight">{PATTERN_DESC[p]}</span>
                  </button>
                ))}
              </div>
            </div>

            {/* Numeric fields */}
            {[
              { key: "speedMs", label: "Speed (m/s)", min: 1, max: 20, step: 0.5 },
              { key: "altitudeM", label: "Altitude (m)", min: 10, max: 120, step: 5 },
              { key: "circleRadiusM", label: "Circle Radius (m)", min: 20, max: 1000, step: 10 },
              { key: "gridWidthM", label: "Grid Width (m)", min: 50, max: 2000, step: 50 },
              { key: "gridHeightM", label: "Grid Height (m)", min: 50, max: 2000, step: 50 },
              { key: "gridLaneSpacingM", label: "Lane Spacing (m)", min: 20, max: 200, step: 10 },
              { key: "batteryDrainRatePerMin", label: "Battery Drain (%/min)", min: 0.1, max: 5, step: 0.1 },
              { key: "detectionIntervalSeconds", label: "Det. Interval (s)", min: 5, max: 300, step: 5 },
            ].map(({ key, label, min, max, step }) => (
              <div key={key}>
                <div className="text-[10px] font-mono uppercase tracking-wider text-muted-foreground mb-1">{label}</div>
                <input
                  type="number"
                  min={min} max={max} step={step}
                  disabled={!editingConfig}
                  value={String(localConfig[key] ?? (config as any)[key] ?? "")}
                  onChange={e => setLocalConfig(c => ({ ...c, [key]: parseFloat(e.target.value) }))}
                  data-testid={`config-${key}`}
                  className="w-full bg-background border border-border rounded-sm px-2 py-1.5 text-xs font-mono text-foreground disabled:opacity-50 focus:outline-none focus:border-primary/40"
                />
              </div>
            ))}

            {/* Detection loop toggle */}
            <div className="col-span-full flex items-center gap-3">
              <button
                data-testid="btn-toggle-detection-loop"
                disabled={!editingConfig}
                onClick={() => editingConfig && setLocalConfig(c => ({ ...c, detectionLoopEnabled: !(localConfig.detectionLoopEnabled ?? config.detectionLoopEnabled) }))}
                className={cn(
                  "relative inline-flex h-5 w-9 items-center rounded-full border transition-colors",
                  (localConfig.detectionLoopEnabled ?? config.detectionLoopEnabled) ? "bg-primary border-primary" : "bg-muted border-border",
                  editingConfig ? "cursor-pointer" : "cursor-default opacity-50"
                )}
              >
                <span className={cn(
                  "inline-block h-3.5 w-3.5 transform rounded-full bg-white transition-transform",
                  (localConfig.detectionLoopEnabled ?? config.detectionLoopEnabled) ? "translate-x-4" : "translate-x-0.5"
                )} />
              </button>
              <span className="text-xs font-mono text-muted-foreground uppercase tracking-wider">
                Auto Detection Loop {(localConfig.detectionLoopEnabled ?? config.detectionLoopEnabled) ? "(enabled)" : "(disabled)"}
              </span>
            </div>

            {editingConfig && (
              <div className="col-span-full flex gap-2 pt-2 border-t border-border">
                <button
                  data-testid="btn-save-config"
                  onClick={handleConfigSave}
                  disabled={updateConfig.isPending}
                  className="px-4 py-1.5 text-xs font-mono uppercase tracking-wider rounded-sm bg-primary text-primary-foreground hover:bg-primary/90 disabled:opacity-50 transition-colors"
                >
                  {updateConfig.isPending ? "Saving..." : "Save Config"}
                </button>
              </div>
            )}
          </div>
        )}
      </div>

      {/* Waypoints editor */}
      <div className="bg-card border border-border rounded p-4 space-y-4">
        <div className="flex items-center justify-between">
          <span className="text-xs font-mono uppercase tracking-wider text-muted-foreground flex items-center gap-2">
            <Navigation className="w-4 h-4" /> Patrol Waypoints ({waypointsData?.waypoints?.length ?? 0} points)
          </span>
          <button
            data-testid="btn-toggle-waypoints"
            onClick={() => {
              if (!editingWaypoints && waypointsData?.waypoints) {
                setWaypointText(waypointsData.waypoints.map(w => `${w.lat}, ${w.lng}${w.label ? `, ${w.label}` : ""}`).join("\n"));
              }
              setEditingWaypoints(!editingWaypoints);
            }}
            className="text-xs font-mono uppercase tracking-wider text-primary hover:text-primary/80 transition-colors"
          >
            {editingWaypoints ? "Cancel" : "Edit"}
          </button>
        </div>

        {!editingWaypoints ? (
          <div className="overflow-x-auto">
            <table className="w-full text-xs font-mono">
              <thead>
                <tr className="text-muted-foreground uppercase tracking-wider border-b border-border">
                  <th className="text-left py-1.5 pr-4">#</th>
                  <th className="text-left py-1.5 pr-4">Latitude</th>
                  <th className="text-left py-1.5 pr-4">Longitude</th>
                  <th className="text-left py-1.5">Label</th>
                </tr>
              </thead>
              <tbody>
                {(waypointsData?.waypoints ?? []).map((wp, i) => (
                  <tr key={i} className="border-b border-border/50 hover:bg-muted/20">
                    <td className="py-1.5 pr-4 text-muted-foreground">{i + 1}</td>
                    <td className="py-1.5 pr-4">{wp.lat.toFixed(5)}</td>
                    <td className="py-1.5 pr-4">{wp.lng.toFixed(5)}</td>
                    <td className="py-1.5 text-muted-foreground">{wp.label ?? "—"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : (
          <div className="space-y-3">
            <div className="text-xs text-muted-foreground font-mono">
              One waypoint per line: <span className="text-amber-400">lat, lng, label (optional)</span>
            </div>
            <textarea
              data-testid="textarea-waypoints"
              value={waypointText}
              onChange={e => setWaypointText(e.target.value)}
              rows={8}
              className="w-full bg-background border border-border rounded-sm px-3 py-2 text-xs font-mono text-foreground focus:outline-none focus:border-primary/40 resize-y"
              placeholder={"30.27000, -97.75000, North Gate\n30.27500, -97.74000, NE Corner\n..."}
            />
            <button
              data-testid="btn-save-waypoints"
              onClick={handleWaypointSave}
              disabled={setWaypoints.isPending}
              className="px-4 py-1.5 text-xs font-mono uppercase tracking-wider rounded-sm bg-primary text-primary-foreground hover:bg-primary/90 disabled:opacity-50 transition-colors"
            >
              {setWaypoints.isPending ? "Saving..." : "Save Waypoints"}
            </button>
          </div>
        )}
      </div>

      {/* WebSocket frame */}
      <div className="bg-card border border-border rounded p-4">
        <div className="text-xs font-mono uppercase tracking-wider text-muted-foreground mb-3 flex items-center gap-2">
          <Map className="w-4 h-4" /> Live Telemetry Stream
        </div>
        <p className="text-xs text-muted-foreground font-mono leading-relaxed">
          WebSocket endpoint: <span className="text-amber-400">ws://[host]/api/ws</span>
          <br />
          Message types: <span className="text-green-400">telemetry</span> (10 Hz) ·{" "}
          <span className="text-red-400">detection</span> · <span className="text-blue-400">command_ack</span> ·{" "}
          <span className="text-amber-400">engine_status</span> · <span className="text-amber-400">drone_connected</span> · <span className="text-amber-400">drone_lost</span> ·{" "}
          <span className="text-amber-400">waypoint_reached</span> · <span className="text-red-400">low_battery</span>
          <br />
          Connect with the Live Map page or any WebSocket client (e.g. <span className="text-amber-400">wscat -c ws://[host]/api/ws</span>)
        </p>
      </div>
    </div>
  );
}
