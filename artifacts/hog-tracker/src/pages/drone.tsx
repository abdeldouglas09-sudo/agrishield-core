import { useGetDroneStatus, useGetDroneLink, useSendDroneCommand, useListDroneCommands, getListDroneCommandsQueryKey, getGetDroneStatusQueryKey, getGetDroneLinkQueryKey, useGetDroneAi, getGetDroneAiQueryKey } from "@workspace/api-client-react";
import { Link } from "wouter";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { useQueryClient } from "@tanstack/react-query";
import { format } from "date-fns";
import { RadioTower, Crosshair, Home, ArrowDownCircle, OctagonX, PowerOff } from "lucide-react";
import { useToast } from "@/hooks/use-toast";
import { FleetPanel } from "@/components/fleet-panel";
import { EmergencyStop } from "@/components/emergency-stop";
import { staleText } from "@/components/data-origin-badge";
import { cn } from "@/lib/utils";

// Item 10: what each command actually did (telemetry-confirmed, refused, ...).
const STATUS_TONE: Record<string, string> = {
  confirmed: "text-primary", executed: "text-primary", acknowledged: "text-secondary", requested: "text-secondary",
  pending: "text-secondary", rejected: "text-destructive", failed: "text-destructive", timed_out: "text-amber-400",
};

export default function Drone() {
  const { data: drone, isLoading: droneLoading } = useGetDroneStatus({
    query: { queryKey: getGetDroneStatusQueryKey(), refetchInterval: 2000 }
  });
  
  const { data: commands, isLoading: commandsLoading } = useListDroneCommands({
    query: { queryKey: getListDroneCommandsQueryKey(), refetchInterval: 2000 }
  });

  const { data: link } = useGetDroneLink({
    query: { queryKey: getGetDroneLinkQueryKey(), refetchInterval: 1000 }
  });

  const { data: ai } = useGetDroneAi(undefined, {
    query: { queryKey: getGetDroneAiQueryKey(), refetchInterval: 2000 }
  });
  const lastReason = ai?.explanations?.length ? ai.explanations[ai.explanations.length - 1] : null;

  const sendCommand = useSendDroneCommand();
  const queryClient = useQueryClient();
  const { toast } = useToast();

  const handleCommand = (command: "hold" | "rtl" | "land" | "abort" | "disarm") => {
    sendCommand.mutate(
      { data: { command } },
      {
        onSuccess: () => {
          queryClient.invalidateQueries({ queryKey: getListDroneCommandsQueryKey() });
          toast({ title: "Command acknowledged", description: `${command.toUpperCase()} taken by the flight engine; the history shows when telemetry confirms it.` });
        },
        onError: (err: unknown) => {
          queryClient.invalidateQueries({ queryKey: getListDroneCommandsQueryKey() });
          const detail = (err as { data?: { error?: string } })?.data?.error ?? (err instanceof Error ? err.message : "Unknown error");
          toast({ title: `${command.toUpperCase()} failed`, description: `${detail} Use the RC transmitter if the drone is in danger.`, variant: "destructive" });
        },
      }
    );
  };

  const linkReady = Boolean(link?.engineReachable && link?.connected);
  const busy = sendCommand.isPending || !linkReady;

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between">
        <h2 className="text-xl font-bold tracking-tight uppercase border-b-2 border-primary pb-1 inline-block">Tactical Drone Control</h2>
      </div>

      <div className="grid grid-cols-1 lg:grid-cols-3 gap-6">
        <div className="lg:col-span-2 space-y-6">
          <Card className="bg-card/40 border-border">
            <CardHeader className="p-4 border-b border-border/50 bg-muted/20 flex flex-row items-center justify-between">
              <CardTitle className="text-sm uppercase tracking-widest">AI Brain</CardTitle>
              <Link href="/ai" className="font-mono text-xs text-primary hover:underline">Open AI Command →</Link>
            </CardHeader>
            <CardContent className="p-4 font-mono text-xs space-y-1">
              <div className="flex justify-between"><span className="text-muted-foreground">Autonomy</span><span>{ai?.enabled ? "ON" : "OFF"}</span></div>
              <div className="flex justify-between"><span className="text-muted-foreground">Phase</span><span className="text-secondary">{ai?.phase?.toUpperCase() ?? (ai?.active ? "ENGAGED" : "STANDBY")}</span></div>
              {lastReason && <div className="text-muted-foreground break-words pt-1">[{lastReason.kind}] {lastReason.text}</div>}
            </CardContent>
          </Card>
          <FleetPanel />
          <Card className="bg-card/40 border-border">
            <CardHeader className="p-4 border-b border-border/50 bg-muted/20">
              <CardTitle className="text-sm uppercase tracking-widest flex items-center gap-2">
                <RadioTower className="w-4 h-4 text-primary" />
                Command Interface
              </CardTitle>
            </CardHeader>
            <CardContent className="p-6">
              {!linkReady && (
                <div className="mb-4 p-3 border border-destructive/50 bg-destructive/10 font-mono text-xs text-destructive">
                  {link?.engineReachable ? "Flight engine is up but has no drone heartbeat." : "Flight engine (Python) not reachable."} Commands are disabled.
                </div>
              )}
              {link?.rcOverride && (
                <div className="mb-4 p-3 border border-secondary/50 bg-secondary/10 font-mono text-xs text-secondary">
                  PILOT HAS CONTROL ({link.mode}). AgriShield will not send the drone until the pilot hands back.
                </div>
              )}
              <div className="grid grid-cols-2 md:grid-cols-3 gap-4">
                <Button
                  variant="outline"
                  className="h-24 flex flex-col gap-2 rounded-none border-secondary/30 hover:border-secondary hover:bg-secondary/10"
                  onClick={() => handleCommand('hold')}
                  disabled={busy}
                >
                  <Crosshair className="w-6 h-6 text-secondary" />
                  <span className="font-mono text-xs">HOLD (BRAKE)</span>
                </Button>
                <Button
                  variant="outline"
                  className="h-24 flex flex-col gap-2 rounded-none border-primary/30 hover:border-primary hover:bg-primary/10"
                  onClick={() => handleCommand('rtl')}
                  disabled={busy}
                >
                  <Home className="w-6 h-6 text-primary" />
                  <span className="font-mono text-xs">RETURN TO LAUNCH</span>
                </Button>
                <Button
                  variant="outline"
                  className="h-24 flex flex-col gap-2 rounded-none border-primary/30 hover:border-primary hover:bg-primary/10"
                  onClick={() => handleCommand('land')}
                  disabled={busy}
                >
                  <ArrowDownCircle className="w-6 h-6 text-primary" />
                  <span className="font-mono text-xs">LAND HERE</span>
                </Button>
                <Button
                  variant="outline"
                  className="h-24 flex flex-col gap-2 rounded-none border-destructive/30 hover:border-destructive hover:bg-destructive/10"
                  onClick={() => handleCommand('abort')}
                  disabled={busy}
                >
                  <OctagonX className="w-6 h-6 text-destructive" />
                  <span className="font-mono text-xs">ABORT MISSION</span>
                </Button>
                <Button
                  variant="outline"
                  className="h-24 flex flex-col gap-2 rounded-none border-destructive/30 hover:border-destructive hover:bg-destructive/10"
                  onClick={() => handleCommand('disarm')}
                  disabled={busy}
                >
                  <PowerOff className="w-6 h-6 text-destructive" />
                  <span className="font-mono text-xs">DISARM (ON GROUND)</span>
                </Button>
              </div>
            </CardContent>
          </Card>

          <Card className="bg-card/40 border-border">
            <CardHeader className="p-4 border-b border-border/50 bg-muted/20">
              <CardTitle className="text-sm uppercase tracking-widest">Command History</CardTitle>
            </CardHeader>
            <CardContent className="p-0">
              <div className="max-h-[300px] overflow-auto">
                {commandsLoading ? (
                   <div className="p-4 space-y-2"><Skeleton className="h-8 w-full" /><Skeleton className="h-8 w-full" /></div>
                ) : commands?.length === 0 ? (
                  <div className="p-6 text-center text-muted-foreground font-mono text-sm">No command history.</div>
                ) : (
                  <div className="divide-y divide-border/50">
                    {commands?.map(cmd => (
                      <div key={cmd.id} data-testid="command-row" data-id={cmd.id} data-status={cmd.status} className="p-3 hover:bg-muted/10 font-mono text-xs space-y-1">
                        <div className="flex justify-between items-center">
                          <div className="flex gap-4">
                            <span className="text-muted-foreground">{format(new Date(cmd.createdAt), "HH:mm:ss")}</span>
                            <span className="text-primary font-bold">{cmd.command.toUpperCase()}</span>
                            {cmd.operator && <span className="text-muted-foreground">{cmd.operator}</span>}
                          </div>
                          <span className={STATUS_TONE[cmd.status] ?? "text-secondary"}>
                            [{cmd.status.replace("_", " ").toUpperCase()}]
                          </span>
                        </div>
                        {cmd.outcome && <div className="text-[10px] text-muted-foreground break-words">{cmd.outcome}</div>}
                      </div>
                    ))}
                  </div>
                )}
              </div>
            </CardContent>
          </Card>
        </div>

        <div>
          <Card className="bg-card/40 border-border h-full">
            <CardHeader className="p-4 border-b border-border/50 bg-muted/20">
              <CardTitle className="text-sm uppercase tracking-widest">Live Telemetry</CardTitle>
            </CardHeader>
            <CardContent className="p-4 font-mono space-y-6">
              {droneLoading ? (
                <div className="space-y-4"><Skeleton className="h-12 w-full" /><Skeleton className="h-12 w-full" /></div>
              ) : (
                <>
                  {staleText(drone) && (
                    <div data-testid="telemetry-stale" className="bg-amber-500/10 border border-amber-500/30 text-amber-400 p-2 text-xs">
                      {staleText(drone)}
                    </div>
                  )}
                  <div className="bg-black/40 p-3 border border-border/50">
                    <div className="text-[10px] text-muted-foreground uppercase mb-1">Link Status</div>
                    <div className={drone?.isConnected ? "text-primary font-bold text-lg" : "text-destructive font-bold text-lg"}>
                      {drone?.isConnected ? "ACTIVE" : "DISCONNECTED"}
                    </div>
                  </div>
                  
                  <div className="bg-black/40 p-3 border border-border/50 space-y-1 text-xs">
                    <div className="text-[10px] text-muted-foreground uppercase mb-1">Flight Link</div>
                    <div className="flex justify-between"><span className="text-muted-foreground">Mode</span><span className="text-foreground">{link?.mode ?? "—"}{link?.modeSource ? ` (${link.modeSource})` : ""}</span></div>
                    <div className="flex justify-between"><span className="text-muted-foreground">Armed</span><span className="text-foreground">{link?.armed == null ? "—" : link.armed ? "YES" : "NO"}</span></div>
                    <div className="flex justify-between"><span className="text-muted-foreground">Heartbeat</span><span className="text-foreground">{link?.heartbeatAgeS != null ? `${link.heartbeatAgeS.toFixed(1)} s ago` : "—"}</span></div>
                    <div className="flex justify-between"><span className="text-muted-foreground">Packet loss</span><span className="text-foreground">{typeof link?.link?.["loss_pct"] === "number" ? `${link.link["loss_pct"]}%` : "—"}</span></div>
                    <div className="flex justify-between"><span className="text-muted-foreground">GPS</span><span className="text-foreground">{link?.gpsFix != null ? `fix ${link.gpsFix} · ${link.gpsSats ?? 0} sats` : "—"}</span></div>
                    <div className="flex justify-between"><span className="text-muted-foreground">Battery temp</span><span className="text-foreground">{link?.batteryTempC != null ? `${link.batteryTempC.toFixed(1)} °C` : "—"}</span></div>
                    <div className="flex justify-between"><span className="text-muted-foreground">Wind</span><span className="text-foreground">{link?.windSpeedMs != null ? `${link.windSpeedMs.toFixed(1)} m/s from ${link.windDirDeg?.toFixed(0)}°` : "—"}</span></div>
                    {link?.lastMessage && <div className="text-amber-400 break-words pt-1">{link.lastMessage}</div>}
                  </div>

                  <div className="bg-black/40 p-3 border border-border/50">
                    <div className="text-[10px] text-muted-foreground uppercase mb-1">Tracking Mode</div>
                    <div className="text-secondary font-bold text-lg uppercase">{drone?.trackingMode}</div>
                  </div>

                  <div className={cn("grid grid-cols-2 gap-4", drone?.stale && "opacity-50")} data-testid="telemetry-values">
                    <div className="bg-black/40 p-3 border border-border/50">
                      <div className="text-[10px] text-muted-foreground uppercase mb-1">Battery</div>
                      <div className="text-foreground text-lg">{drone?.batteryLevel != null ? `${drone.batteryLevel.toFixed(0)}%` : "—"}</div>
                    </div>
                    <div className="bg-black/40 p-3 border border-border/50">
                      <div className="text-[10px] text-muted-foreground uppercase mb-1">Altitude</div>
                      <div className="text-foreground text-lg">{drone?.altitude?.toFixed(1)}M</div>
                    </div>
                    <div className="bg-black/40 p-3 border border-border/50">
                      <div className="text-[10px] text-muted-foreground uppercase mb-1">Speed</div>
                      <div className="text-foreground text-lg">{drone?.speed?.toFixed(1)} M/S</div>
                    </div>
                    <div className="bg-black/40 p-3 border border-border/50">
                      <div className="text-[10px] text-muted-foreground uppercase mb-1">Heading</div>
                      <div className="text-foreground text-lg">{drone?.heading?.toFixed(0)}°</div>
                    </div>
                  </div>

                  <div className={cn("bg-black/40 p-3 border border-border/50", drone?.stale && "opacity-50")}>
                    <div className="text-[10px] text-muted-foreground uppercase mb-1">GPS Coordinates</div>
                    <div className="text-foreground text-sm">
                      {drone?.latitude?.toFixed(6)}, {drone?.longitude?.toFixed(6)}
                    </div>
                  </div>
                </>
              )}
            </CardContent>
          </Card>
        </div>
      </div>
      <EmergencyStop />
    </div>
  );
}
