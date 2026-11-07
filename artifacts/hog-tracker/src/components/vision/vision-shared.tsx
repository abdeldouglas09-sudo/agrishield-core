import { useEffect, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { useCancelDispatch, getListDispatchesQueryKey, type Dispatch } from "@workspace/api-client-react";
import { RadioTower, Undo2 } from "lucide-react";
import { cn } from "@/lib/utils";
import { useToast } from "@/hooks/use-toast";

export function timeAgo(d?: string | null) {
  if (!d) return "--";
  const s = Math.max(0, Math.floor((Date.now() - new Date(d).getTime()) / 1000));
  if (s < 60) return `${s}s ago`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m ago`;
  return `${Math.floor(m / 60)}h ago`;
}

export const isActiveDispatch = (d: Dispatch) => d.status === "en_route" || d.status === "on_station";

export const DISPATCH_STYLE: Record<string, string> = {
  en_route: "border-secondary/50 text-secondary bg-secondary/10",
  on_station: "border-primary/50 text-primary bg-primary/10",
  completed: "border-border text-muted-foreground",
  cancelled: "border-border text-muted-foreground",
  failed: "border-destructive/50 text-destructive bg-destructive/10",
};

/** Animated counter: ticks from previous value to new value and flashes on increase. */
export function TickerNumber({ value, className, testId }: { value: number; className?: string; testId?: string }) {
  const [shown, setShown] = useState(value);
  const [flashKey, setFlashKey] = useState(0);
  const prev = useRef(value);
  useEffect(() => {
    const from = prev.current;
    prev.current = value;
    if (from === value) return;
    if (value > from) setFlashKey((k) => k + 1);
    const start = performance.now();
    const dur = 700;
    let raf = 0;
    const step = (t: number) => {
      const p = Math.min(1, (t - start) / dur);
      const e = 1 - Math.pow(1 - p, 3);
      setShown(Math.round(from + (value - from) * e));
      if (p < 1) raf = requestAnimationFrame(step);
    };
    raf = requestAnimationFrame(step);
    return () => cancelAnimationFrame(raf);
  }, [value]);
  return (
    <span key={flashKey} data-testid={testId} className={cn("inline-block px-1 -mx-1 rounded-sm tabular-nums", flashKey > 0 && "hud-flash", className)}>
      {shown}
    </span>
  );
}

export function RecallButton({ dispatch, compact }: { dispatch: Dispatch; compact?: boolean }) {
  const qc = useQueryClient();
  const { toast } = useToast();
  const cancel = useCancelDispatch({
    mutation: {
      onSuccess: () => {
        toast({ title: "Drone recalled", description: `Dispatch #${dispatch.id} cancelled. Resuming patrol.` });
        qc.invalidateQueries({ queryKey: getListDispatchesQueryKey() });
      },
      onError: () => {
        toast({ variant: "destructive", title: "Recall failed", description: "Dispatch is no longer active." });
        qc.invalidateQueries({ queryKey: getListDispatchesQueryKey() });
      },
    },
  });
  return (
    <button
      data-testid={`button-recall-${dispatch.id}`}
      onClick={() => cancel.mutate({ id: dispatch.id })}
      disabled={cancel.isPending}
      className={cn(
        "flex items-center gap-1.5 rounded-sm border border-destructive/40 text-destructive hover:bg-destructive/10 active:scale-95 disabled:opacity-50 transition font-mono uppercase tracking-wider",
        compact ? "px-2 py-1 text-[10px]" : "px-3 py-1.5 text-xs",
      )}
    >
      <Undo2 className={cn("w-3 h-3", cancel.isPending && "animate-spin")} />
      {cancel.isPending ? "Recalling" : "Recall"}
    </button>
  );
}

/** Banner for the current (or most recent) drone dispatch. */
export function DispatchBanner({ dispatch }: { dispatch: Dispatch }) {
  const active = isActiveDispatch(dispatch);
  const [, tick] = useState(0);
  useEffect(() => {
    if (!active) return;
    const t = setInterval(() => tick((n) => n + 1), 1000);
    return () => clearInterval(t);
  }, [active]);
  const elapsed = (Date.now() - new Date(dispatch.createdAt).getTime()) / 1000;
  const eta = dispatch.status === "en_route" && dispatch.etaSeconds != null ? Math.max(0, Math.round(dispatch.etaSeconds - elapsed)) : null;
  return (
    <div
      data-testid={`banner-dispatch-${dispatch.id}`}
      className={cn(
        "hud-in relative overflow-hidden border rounded-sm p-3 flex flex-wrap items-center gap-x-6 gap-y-2 font-mono",
        active ? "border-secondary/40 bg-secondary/5" : "border-border bg-card/40",
      )}
    >
      {active && <div className="absolute left-0 top-0 bottom-0 w-1 bg-secondary animate-pulse" />}
      <div className="flex items-center gap-2">
        <RadioTower className={cn("w-4 h-4", active ? "text-secondary" : "text-muted-foreground")} />
        <span className="text-[10px] uppercase tracking-widest text-muted-foreground">{active ? "Active Dispatch" : "Last Dispatch"}</span>
        <span className={cn("px-1.5 py-0.5 border rounded-sm text-[10px] uppercase tracking-wider", DISPATCH_STYLE[dispatch.status])}>
          {dispatch.status.replace("_", " ")}
        </span>
      </div>
      <Field label="Target" value={dispatch.cameraName ?? dispatch.targetLabel ?? "--"} />
      <Field label="Conf" value={`${(dispatch.confidence * 100).toFixed(1)}%`} />
      {dispatch.trackId != null && <Field label="Track" value={`#${dispatch.trackId}`} />}
      {dispatch.distanceM != null && <Field label="Dist" value={`${Math.round(dispatch.distanceM)} m`} />}
      {eta != null && <Field label="ETA" value={`${eta}s`} />}
      <Field label="Issued" value={timeAgo(dispatch.createdAt)} />
      {dispatch.statusReason && !active && <span className="text-[10px] text-muted-foreground truncate max-w-xs">{dispatch.statusReason}</span>}
      {active && <div className="ml-auto"><RecallButton dispatch={dispatch} /></div>}
    </div>
  );
}

function Field({ label, value }: { label: string; value: string }) {
  return (
    <div className="text-xs">
      <span className="text-[10px] text-muted-foreground uppercase mr-1.5">{label}</span>
      <span className="tabular-nums">{value}</span>
    </div>
  );
}
