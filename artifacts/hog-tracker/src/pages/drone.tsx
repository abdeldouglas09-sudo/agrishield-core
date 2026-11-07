import { useGetDroneStatus, useSendDroneCommand, useListDroneCommands, getListDroneCommandsQueryKey, getGetDroneStatusQueryKey } from "@workspace/api-client-react";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { useQueryClient } from "@tanstack/react-query";
import { format } from "date-fns";
import { RadioTower, Play, Square, Crosshair, Home, ArrowUpCircle, Navigation } from "lucide-react";
import { useToast } from "@/hooks/use-toast";

export default function Drone() {
  const { data: drone, isLoading: droneLoading } = useGetDroneStatus({
    query: { queryKey: getGetDroneStatusQueryKey(), refetchInterval: 2000 }
  });
  
  const { data: commands, isLoading: commandsLoading } = useListDroneCommands({
    query: { queryKey: getListDroneCommandsQueryKey(), refetchInterval: 2000 }
  });

  const sendCommand = useSendDroneCommand();
  const queryClient = useQueryClient();
  const { toast } = useToast();

  const handleCommand = (command: any, params?: any) => {
    sendCommand.mutate(
      { data: { command, parameters: params ? JSON.stringify(params) : undefined } },
      {
        onSuccess: () => {
          queryClient.invalidateQueries({ queryKey: getListDroneCommandsQueryKey() });
          toast({ title: "Command Transmitted", description: `Directive ${command.toUpperCase()} sent.` });
        }
      }
    );
  };

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between">
        <h2 className="text-xl font-bold tracking-tight uppercase border-b-2 border-primary pb-1 inline-block">Tactical Drone Control</h2>
      </div>

      <div className="grid grid-cols-1 lg:grid-cols-3 gap-6">
        <div className="lg:col-span-2 space-y-6">
          <Card className="bg-card/40 border-border">
            <CardHeader className="p-4 border-b border-border/50 bg-muted/20">
              <CardTitle className="text-sm uppercase tracking-widest flex items-center gap-2">
                <RadioTower className="w-4 h-4 text-primary" />
                Command Interface
              </CardTitle>
            </CardHeader>
            <CardContent className="p-6">
              <div className="grid grid-cols-2 md:grid-cols-3 gap-4">
                <Button 
                  variant="outline" 
                  className="h-24 flex flex-col gap-2 rounded-none border-primary/30 hover:border-primary hover:bg-primary/10"
                  onClick={() => handleCommand('start_tracking')}
                  disabled={sendCommand.isPending || drone?.isTracking}
                >
                  <Play className="w-6 h-6 text-primary" />
                  <span className="font-mono text-xs">START PATROL</span>
                </Button>
                
                <Button 
                  variant="outline" 
                  className="h-24 flex flex-col gap-2 rounded-none border-destructive/30 hover:border-destructive hover:bg-destructive/10"
                  onClick={() => handleCommand('stop_tracking')}
                  disabled={sendCommand.isPending || !drone?.isTracking}
                >
                  <Square className="w-6 h-6 text-destructive" />
                  <span className="font-mono text-xs">HALT PATROL</span>
                </Button>

                <Button 
                  variant="outline" 
                  className="h-24 flex flex-col gap-2 rounded-none border-secondary/30 hover:border-secondary hover:bg-secondary/10"
                  onClick={() => handleCommand('hover')}
                  disabled={sendCommand.isPending}
                >
                  <Crosshair className="w-6 h-6 text-secondary" />
                  <span className="font-mono text-xs">HOLD POSITION</span>
                </Button>

                <Button 
                  variant="outline" 
                  className="h-24 flex flex-col gap-2 rounded-none border-primary/30 hover:border-primary hover:bg-primary/10"
                  onClick={() => handleCommand('return_home')}
                  disabled={sendCommand.isPending}
                >
                  <Home className="w-6 h-6 text-primary" />
                  <span className="font-mono text-xs">RETURN TO BASE</span>
                </Button>

                <Button 
                  variant="outline" 
                  className="h-24 flex flex-col gap-2 rounded-none border-primary/30 hover:border-primary hover:bg-primary/10"
                  onClick={() => handleCommand('set_altitude', { altitude: 100 })}
                  disabled={sendCommand.isPending}
                >
                  <ArrowUpCircle className="w-6 h-6 text-primary" />
                  <span className="font-mono text-xs">SET ALT 100M</span>
                </Button>

                <Button 
                  variant="outline" 
                  className="h-24 flex flex-col gap-2 rounded-none border-primary/30 hover:border-primary hover:bg-primary/10"
                  onClick={() => handleCommand('move_to', { lat: 30.2, lng: -97.7 })}
                  disabled={sendCommand.isPending}
                >
                  <Navigation className="w-6 h-6 text-primary" />
                  <span className="font-mono text-xs">WAYPOINT ALPHA</span>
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
                      <div key={cmd.id} className="flex justify-between items-center p-3 hover:bg-muted/10 font-mono text-xs">
                        <div className="flex gap-4">
                          <span className="text-muted-foreground">{format(new Date(cmd.createdAt), "HH:mm:ss")}</span>
                          <span className="text-primary font-bold">{cmd.command.toUpperCase()}</span>
                        </div>
                        <span className={cmd.status === 'executed' ? 'text-primary' : cmd.status === 'failed' ? 'text-destructive' : 'text-secondary'}>
                          [{cmd.status.toUpperCase()}]
                        </span>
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
                  <div className="bg-black/40 p-3 border border-border/50">
                    <div className="text-[10px] text-muted-foreground uppercase mb-1">Link Status</div>
                    <div className={drone?.isConnected ? "text-primary font-bold text-lg" : "text-destructive font-bold text-lg"}>
                      {drone?.isConnected ? "ACTIVE" : "DISCONNECTED"}
                    </div>
                  </div>
                  
                  <div className="bg-black/40 p-3 border border-border/50">
                    <div className="text-[10px] text-muted-foreground uppercase mb-1">Tracking Mode</div>
                    <div className="text-secondary font-bold text-lg uppercase">{drone?.trackingMode}</div>
                  </div>

                  <div className="grid grid-cols-2 gap-4">
                    <div className="bg-black/40 p-3 border border-border/50">
                      <div className="text-[10px] text-muted-foreground uppercase mb-1">Battery</div>
                      <div className="text-foreground text-lg">{drone?.batteryLevel}%</div>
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

                  <div className="bg-black/40 p-3 border border-border/50">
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
    </div>
  );
}
