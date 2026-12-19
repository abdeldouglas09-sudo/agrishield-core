import { useGetDroneLink, getGetDroneLinkQueryKey } from "@workspace/api-client-react";
import { cn } from "@/lib/utils";

// Safety review item 10: say where flight data comes from. Before this the
// header always read "System Online", even with the engine down.
const LABEL: Record<string, { text: string; dot: string; tone: string }> = {
  simulation: { text: "Simulation", dot: "bg-amber-400", tone: "text-amber-400" },
  sitl: { text: "SITL", dot: "bg-amber-400", tone: "text-amber-400" },
  real: { text: "Real drone", dot: "bg-green-500", tone: "text-green-400" },
  none: { text: "No drone", dot: "bg-muted-foreground", tone: "text-muted-foreground" },
  unknown: { text: "Origin unknown", dot: "bg-muted-foreground", tone: "text-muted-foreground" },
};

export function DataOriginBadge() {
  const { data: link } = useGetDroneLink({ query: { queryKey: getGetDroneLinkQueryKey(), refetchInterval: 2000 } });
  if (!link) return <span className="text-[10px] text-muted-foreground uppercase">Checking engine…</span>;
  if (!link.engineReachable) {
    return (
      <span data-testid="origin-badge" data-origin="offline" className="text-[10px] uppercase flex items-center gap-1 text-destructive">
        <span className="w-2 h-2 rounded-full bg-destructive" />
        Flight engine offline
      </span>
    );
  }
  const o = LABEL[link.dataOrigin ?? "unknown"] ?? LABEL["unknown"];
  return (
    <span data-testid="origin-badge" data-origin={link.dataOrigin ?? "unknown"}
      className={cn("text-[10px] uppercase flex items-center gap-1", o.tone)}>
      <span className={cn("w-2 h-2 rounded-full", o.dot, link.connected && "animate-pulse")} />
      {o.text}{link.controller ? ` · ${link.controller}` : ""}{link.connected ? "" : " · drone not connected"}
    </span>
  );
}

/** "last seen 12 s ago" for cached / stale telemetry. */
export function staleText(d: { cached?: boolean; stale?: boolean; ageS?: number | null } | undefined): string | null {
  if (!d || !d.stale) return null;
  const age = d.ageS == null ? "unknown time" : d.ageS < 90 ? `${Math.round(d.ageS)} s` : `${Math.round(d.ageS / 60)} min`;
  return d.cached ? `Engine offline: cached values, last seen ${age} ago` : `Stale telemetry: last update ${age} ago`;
}
