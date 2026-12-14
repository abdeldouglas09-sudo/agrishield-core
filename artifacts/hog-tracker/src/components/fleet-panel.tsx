import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { useToast } from "@/hooks/use-toast";
import { Plane } from "lucide-react";

// Fleet view. The Python engine flies the drones; this only shows their state
// (GET /api/drone/fleet) and forwards operator commands (POST /api/drone/fleet/command).

interface FleetDrone {
  id: string;
  state: string;
  sector: string | null;
  arc: string | null;
  note: string;
  battery_pct: number | null;
  alt_m: number;
  mode: string;
  connected: boolean;
}

interface FleetStatus {
  running: boolean;
  mode: "perimeter" | "sectors";
  interval_min?: number;
  next_patrol_in_s?: number | null;
  weather: string;
  drones: FleetDrone[];
  herd: { drones: string[] } | null;
}

interface FleetResponse {
  engineReachable: boolean;
  enabled: boolean;
  fleet: FleetStatus | null;
}

const STATE_LABEL: Record<string, string> = {
  ground: "On pad (charging)",
  launching: "Launching",
  to_station: "En route",
  on_duty: "Patrolling",
  herding: "Herding",
  returning: "Returning",
  pilot: "Pilot / operator control",
  lost: "Link lost",
  fault: "Fault",
  verifying: "Verifying",
};

const AIRBORNE = new Set(["launching", "to_station", "on_duty", "herding", "returning", "verifying", "pilot"]);

async function sendFleetCommand(command: string, drone?: string): Promise<string> {
  const resp = await fetch("/api/drone/fleet/command", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(drone ? { command, drone } : { command }),
  });
  const body = (await resp.json().catch(() => ({}))) as { message?: string; error?: string };
  if (!resp.ok) throw new Error(body.error ?? `HTTP ${resp.status}`);
  return body.message ?? "ok";
}

export function FleetPanel() {
  const queryClient = useQueryClient();
  const { toast } = useToast();
  const { data } = useQuery<FleetResponse>({
    queryKey: ["drone-fleet"],
    queryFn: async () => {
      const resp = await fetch("/api/drone/fleet");
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      return (await resp.json()) as FleetResponse;
    },
    refetchInterval: 1000,
  });

  if (!data?.enabled || !data.fleet) return null;
  const f = data.fleet;

  const run = (command: string, drone?: string) => {
    sendFleetCommand(command, drone)
      .then((msg) => toast({ title: "Fleet command accepted", description: msg }))
      .catch((err: unknown) =>
        toast({
          title: "Fleet command failed",
          description: `${err instanceof Error ? err.message : String(err)} Use the RC transmitter if a drone is in danger.`,
          variant: "destructive",
        }),
      )
      .finally(() => void queryClient.invalidateQueries({ queryKey: ["drone-fleet"] }));
  };

  const flying = f.drones.filter((d) => AIRBORNE.has(d.state)).length;
  const next = f.next_patrol_in_s != null ? Math.max(0, f.next_patrol_in_s) : null;

  return (
    <Card className="bg-card/40 border-border">
      <CardHeader className="p-4 border-b border-border/50 bg-muted/20">
        <CardTitle className="text-sm uppercase tracking-widest flex items-center gap-2">
          <Plane className="w-4 h-4 text-primary" />
          Fleet · {flying}/{f.drones.length} airborne · {f.running ? "running" : "paused"}
        </CardTitle>
      </CardHeader>
      <CardContent className="p-4 space-y-3 font-mono text-xs">
        <div className="text-muted-foreground">
          {f.mode === "perimeter" ? `Perimeter patrols every ${Math.round(f.interval_min ?? 30)} min` : "Sector coverage"}
          {f.running && next != null ? ` · next in ${Math.floor(next / 60)}m ${next % 60}s` : ""}
          {f.weather !== "ok" ? ` · weather: ${f.weather}` : ""}
          {f.herd ? ` · HERDING with ${f.herd.drones.join(", ")}` : ""}
        </div>
        <div className="flex flex-wrap gap-2">
          <Button size="sm" variant="outline" className="rounded-none" disabled={!f.running} onClick={() => run("patrol_now")}>Patrol now</Button>
          <Button size="sm" variant="outline" className="rounded-none" disabled={f.running} onClick={() => run("resume")}>Resume patrols</Button>
          <Button size="sm" variant="destructive" className="rounded-none" onClick={() => run("recall_all")}>Recall all</Button>
        </div>
        <div className="divide-y divide-border/50">
          {f.drones.map((d) => (
            <div key={d.id} className="py-2 flex flex-wrap items-center justify-between gap-2">
              <span className="text-primary font-bold w-8">{d.id}</span>
              <span className="flex-1">
                {STATE_LABEL[d.state] ?? d.state}
                {d.arc ? ` · ${d.arc}` : d.sector ? ` · ${d.sector}` : ""}
              </span>
              <span className={d.battery_pct != null && d.battery_pct < 30 ? "text-destructive" : "text-foreground"}>
                {d.battery_pct != null ? `${d.battery_pct.toFixed(0)}%` : "—"}
              </span>
              <span className="text-muted-foreground">{d.alt_m.toFixed(0)} m · {d.mode}{d.connected ? "" : " · NO LINK"}</span>
              <span className="flex gap-1">
                {AIRBORNE.has(d.state) && d.state !== "returning" && (
                  <>
                    <Button size="sm" variant="outline" className="rounded-none h-7 px-2" onClick={() => run("rtl", d.id)}>RTL</Button>
                    <Button size="sm" variant="outline" className="rounded-none h-7 px-2" onClick={() => run("hold", d.id)}>HOLD</Button>
                    <Button size="sm" variant="destructive" className="rounded-none h-7 px-2" onClick={() => run("land", d.id)}>LAND</Button>
                  </>
                )}
                {d.state === "fault" && (
                  <Button size="sm" variant="outline" className="rounded-none h-7 px-2" onClick={() => run("clear_fault", d.id)}>Clear fault</Button>
                )}
              </span>
              {d.note && <div className="w-full text-muted-foreground text-[10px]">{d.note}</div>}
            </div>
          ))}
        </div>
      </CardContent>
    </Card>
  );
}
