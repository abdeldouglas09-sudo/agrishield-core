import { useState } from "react";
import {
  useGetDetectionStats, useGetDroneStatus, useListDetections, useListDispatches,
  getGetDetectionStatsQueryKey, getGetDroneStatusQueryKey, getListDetectionsQueryKey, getListDispatchesQueryKey,
} from "@workspace/api-client-react";
import { useLiveEvent } from "@/lib/live-events";
import { TickerNumber, DispatchBanner } from "@/components/vision/vision-shared";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Activity, Target, AlertTriangle, Battery, Navigation, Crosshair } from "lucide-react";
import { Skeleton } from "@/components/ui/skeleton";
import { Badge } from "@/components/ui/badge";

export default function Dashboard() {
  const { data: stats, isLoading: statsLoading } = useGetDetectionStats({
    query: { queryKey: getGetDetectionStatsQueryKey(), refetchInterval: 5000 }
  });

  const [newHogs, setNewHogs] = useState<{ n: number; k: number } | null>(null);
  useLiveEvent("detection", (det) => {
    const n = det.newHogCount ?? 0;
    if (n > 0) setNewHogs((p) => ({ n, k: (p?.k ?? 0) + 1 }));
  });

  const { data: dispatches } = useListDispatches({ limit: 1 }, {
    query: { queryKey: getListDispatchesQueryKey({ limit: 1 }), refetchInterval: 5000 }
  });
  const latestDispatch = dispatches?.[0];

  const { data: drone, isLoading: droneLoading } = useGetDroneStatus({
    query: { queryKey: getGetDroneStatusQueryKey(), refetchInterval: 5000 }
  });

  const { data: detections, isLoading: detectionsLoading } = useListDetections(
    { limit: 4 },
    { query: { queryKey: getListDetectionsQueryKey({ limit: 4 }), refetchInterval: 5000 } }
  );

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between">
        <h2 className="text-xl font-bold tracking-tight uppercase border-b-2 border-primary pb-1 inline-block">Operations Dashboard</h2>
      </div>

      <div className="grid grid-cols-1 md:grid-cols-4 gap-4">
        <Card className="bg-card/50 border-border">
          <CardContent className="p-4 flex items-center justify-between">
            <div>
              <p className="text-xs text-muted-foreground uppercase tracking-wider">Total Hogs</p>
              {statsLoading ? <Skeleton className="h-8 w-16 mt-1" /> : <p className="text-2xl font-bold text-secondary flex items-baseline gap-2"><TickerNumber testId="text-total-hogs" value={stats?.totalHogsDetected || 0} />{newHogs && <span key={newHogs.k} className="hud-in text-xs text-secondary/80">+{newHogs.n}</span>}</p>}
            </div>
            <Target className="w-8 h-8 text-secondary/50" />
          </CardContent>
        </Card>
        <Card className="bg-card/50 border-border">
          <CardContent className="p-4 flex items-center justify-between">
            <div>
              <p className="text-xs text-muted-foreground uppercase tracking-wider">Active Sessions</p>
              {statsLoading ? <Skeleton className="h-8 w-16 mt-1" /> : <p className="text-2xl font-bold text-primary">{stats?.activeSessions || 0}</p>}
            </div>
            <Activity className="w-8 h-8 text-primary/50" />
          </CardContent>
        </Card>
        <Card className="bg-card/50 border-border">
          <CardContent className="p-4 flex items-center justify-between">
            <div>
              <p className="text-xs text-muted-foreground uppercase tracking-wider">Detection Rate</p>
              {statsLoading ? <Skeleton className="h-8 w-16 mt-1" /> : <p className="text-2xl font-bold">{stats?.detectionRate ? (stats.detectionRate * 100).toFixed(1) : 0}%</p>}
            </div>
            <AlertTriangle className="w-8 h-8 text-muted-foreground/50" />
          </CardContent>
        </Card>
        <Card className="bg-card/50 border-border">
          <CardContent className="p-4 flex items-center justify-between">
            <div>
              <p className="text-xs text-muted-foreground uppercase tracking-wider">Drone Battery</p>
              {droneLoading ? <Skeleton className="h-8 w-16 mt-1" /> : <p className={drone?.stale ? "text-2xl font-bold text-muted-foreground" : "text-2xl font-bold text-primary"} title={drone?.stale ? "stale or cached value" : undefined}>{drone?.batteryLevel != null ? `${drone.batteryLevel.toFixed(0)}%` : "—"}{drone?.stale ? " (stale)" : ""}</p>}
            </div>
            <Battery className="w-8 h-8 text-primary/50" />
          </CardContent>
        </Card>
      </div>

      {latestDispatch && <DispatchBanner dispatch={latestDispatch} />}

      <div className="grid grid-cols-1 md:grid-cols-3 gap-6">
        <Card className="md:col-span-2 bg-card/40 border-border">
          <CardHeader className="p-4 border-b border-border/50 bg-muted/20">
            <CardTitle className="text-sm uppercase tracking-widest flex items-center gap-2">
              <Crosshair className="w-4 h-4 text-primary" />
              Live Detection Feed
            </CardTitle>
          </CardHeader>
          <CardContent className="p-4">
            {detectionsLoading ? (
              <div className="grid grid-cols-2 gap-4">
                {[1,2,3,4].map(i => <Skeleton key={i} className="h-32 w-full rounded-sm" />)}
              </div>
            ) : detections?.length === 0 ? (
              <div className="text-center p-8 text-muted-foreground border border-dashed border-border rounded-sm">
                No hogs detected yet — standby for incoming data.
              </div>
            ) : (
              <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
                {detections?.map(det => (
                  <div key={det.id} className="relative group overflow-hidden border border-border rounded-sm bg-black/50">
                    <img src={det.imageUrl || det.imageBase64 || ""} alt={`Detection ${det.id}`} className="w-full h-40 object-cover opacity-80 group-hover:opacity-100 transition-opacity" />
                    <div className="absolute top-2 left-2 flex gap-2">
                      <Badge variant="secondary" className="bg-secondary/20 text-secondary border border-secondary/50 font-mono">
                        {det.hogCount} HOGS
                      </Badge>
                      <Badge variant="outline" className="bg-black/50 text-primary border-primary/50 font-mono">
                        {(det.confidence * 100).toFixed(0)}% CONF
                      </Badge>
                    </div>
                  </div>
                ))}
              </div>
            )}
          </CardContent>
        </Card>

        <Card className="bg-card/40 border-border">
          <CardHeader className="p-4 border-b border-border/50 bg-muted/20">
            <CardTitle className="text-sm uppercase tracking-widest flex items-center gap-2">
              <Navigation className="w-4 h-4 text-secondary" />
              Telemetry
            </CardTitle>
          </CardHeader>
          <CardContent className="p-4 font-mono text-sm space-y-4">
            {droneLoading ? (
               <Skeleton className="h-32 w-full" />
            ) : (
              <>
                <div className="flex justify-between items-center border-b border-border/30 pb-2">
                  <span className="text-muted-foreground">STATUS</span>
                  <span className={drone?.isConnected ? "text-primary" : "text-destructive"}>
                    {drone?.isConnected ? "CONNECTED" : "OFFLINE"}
                  </span>
                </div>
                <div className="flex justify-between items-center border-b border-border/30 pb-2">
                  <span className="text-muted-foreground">MODE</span>
                  <span className="uppercase">{drone?.trackingMode}</span>
                </div>
                <div className="flex justify-between items-center border-b border-border/30 pb-2">
                  <span className="text-muted-foreground">ALTITUDE</span>
                  <span>{drone?.altitude?.toFixed(1) || 0} m</span>
                </div>
                <div className="flex justify-between items-center border-b border-border/30 pb-2">
                  <span className="text-muted-foreground">SPEED</span>
                  <span>{drone?.speed?.toFixed(1) || 0} m/s</span>
                </div>
                <div className="flex justify-between items-center pb-2">
                  <span className="text-muted-foreground">HEADING</span>
                  <span>{drone?.heading?.toFixed(0) || 0}°</span>
                </div>
              </>
            )}
          </CardContent>
        </Card>
      </div>
    </div>
  );
}
