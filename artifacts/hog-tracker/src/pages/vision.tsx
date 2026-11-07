import { useMemo, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import {
  useGetVisionStatus, useListVisionSamples, useListDispatches, useListCameras, useCreateCamera, useUpdateCamera,
  getGetVisionStatusQueryKey, getListVisionSamplesQueryKey, getListDispatchesQueryKey, getListCamerasQueryKey,
  type Camera, type VisionStream, type VisionSample,
} from "@workspace/api-client-react";
import { ScanEye, Play, Square, RotateCcw, Plus, Cpu, Power, AlertTriangle, Film, ExternalLink, X, Radio } from "lucide-react";
import { cn } from "@/lib/utils";
import { useToast } from "@/hooks/use-toast";
import { useLiveConnectionState, useLiveEvent } from "@/lib/live-events";
import { DispatchBanner, RecallButton, DISPATCH_STYLE, isActiveDispatch, timeAgo, TickerNumber } from "@/components/vision/vision-shared";

const MAX_LIVE = 4;
const STATE_STYLE: Record<string, string> = {
  starting: "border-secondary/50 text-secondary",
  running: "border-primary/50 text-primary",
  reconnecting: "border-secondary/50 text-secondary",
  completed: "border-border text-muted-foreground",
  error: "border-destructive/50 text-destructive",
  stopped: "border-border text-muted-foreground",
};

function Stat({ label, value, accent }: { label: string; value: React.ReactNode; accent?: string }) {
  return (
    <div className="bg-black/40 border border-border/50 px-2 py-1.5 min-w-0">
      <div className="text-[9px] text-muted-foreground uppercase tracking-wider">{label}</div>
      <div className={cn("text-sm font-bold tabular-nums truncate", accent)}>{value}</div>
    </div>
  );
}

function FeedTile({ camera, stream, live, index }: { camera: Camera; stream?: VisionStream; live: boolean; index: number }) {
  const qc = useQueryClient();
  const { toast } = useToast();
  const update = useUpdateCamera({
    mutation: {
      onSuccess: (_c, vars) => {
        qc.invalidateQueries({ queryKey: getListCamerasQueryKey() });
        qc.invalidateQueries({ queryKey: getGetVisionStatusQueryKey() });
        toast({ title: vars.data.visionEnabled ? "Vision started" : "Vision stopped", description: camera.name });
      },
      onError: () => toast({ variant: "destructive", title: "Command failed", description: camera.name }),
    },
  });
  const setVision = (on: boolean) => update.mutate({ id: camera.id, data: { visionEnabled: on } });
  const state = stream?.state ?? (camera.visionEnabled ? "starting" : "stopped");
  const base = import.meta.env.BASE_URL;
  const src = `${base}api/vision/streams/${camera.id}/mjpeg?v=${encodeURIComponent(camera.visionEnabledAt ?? "")}`;
  const still = `${base}api/vision/streams/${camera.id}/frame.jpg?v=${encodeURIComponent(camera.visionEnabledAt ?? "")}`;
  const hot = (stream?.hogsInView ?? 0) > 0;

  return (
    <div
      data-testid={`card-feed-${camera.id}`}
      className={cn("hud-in bg-card border rounded-sm overflow-hidden transition-colors", hot ? "border-secondary/60" : "border-border")}
      style={{ animationDelay: `${index * 60}ms` }}
    >
      <div className="relative bg-black aspect-video">
        {live ? (
          <img src={src} alt={`${camera.name} annotated feed`} className="w-full h-full object-contain" />
        ) : camera.visionEnabled || stream ? (
          <img src={still} alt={`${camera.name} last frame`} className="w-full h-full object-contain opacity-50"
            onError={(e) => { (e.currentTarget as HTMLImageElement).style.display = "none"; }} />
        ) : null}
        {!live && (
          <div className="absolute inset-0 flex flex-col items-center justify-center gap-1 text-muted-foreground pointer-events-none">
            <ScanEye className="w-7 h-7 opacity-40" />
            <span className="text-[10px] uppercase tracking-widest">{camera.visionEnabled ? "Live slot full" : "Vision off"}</span>
          </div>
        )}
        {state === "starting" && <div className="absolute inset-x-0 h-1/3 bg-gradient-to-b from-transparent via-primary/10 to-transparent hud-scan pointer-events-none" />}
        <div className="absolute top-2 right-2 flex gap-1.5">
          <span className={cn("px-1.5 py-0.5 border rounded-sm text-[10px] uppercase tracking-wider bg-black/70", STATE_STYLE[state])}>
            {state === "running" && <span className="inline-block w-1.5 h-1.5 rounded-full bg-primary animate-pulse mr-1 align-middle" />}
            {state}
          </span>
        </div>
        {stream?.progress != null && (
          <div className="absolute bottom-0 left-0 right-0 h-1 bg-black/60">
            <div className="h-full bg-primary origin-left transition-transform duration-1000 ease-linear" style={{ transform: `scaleX(${stream.progress})` }} />
          </div>
        )}
      </div>
      <div className="p-3 space-y-2.5">
        <div className="flex items-center justify-between gap-2">
          <div className="min-w-0">
            <div className="text-sm font-bold truncate" data-testid={`text-feed-name-${camera.id}`}>{camera.name}</div>
            <div className="text-[10px] text-muted-foreground uppercase tracking-wider truncate">
              {camera.streamType.replace("_", " ")}{camera.locationLabel ? ` / ${camera.locationLabel}` : ""}
            </div>
          </div>
          <div className="flex gap-1 shrink-0">
            {camera.visionEnabled && state !== "completed" && state !== "stopped" && state !== "error" ? (
              <button data-testid={`button-stop-${camera.id}`} onClick={() => setVision(false)} disabled={update.isPending}
                className="flex items-center gap-1 px-2 py-1 text-[10px] uppercase tracking-wider border border-destructive/40 text-destructive hover:bg-destructive/10 rounded-sm active:scale-95 transition disabled:opacity-50">
                <Square className="w-3 h-3" /> Stop
              </button>
            ) : (
              <button data-testid={`button-start-${camera.id}`} onClick={() => setVision(true)} disabled={update.isPending}
                className="flex items-center gap-1 px-2 py-1 text-[10px] uppercase tracking-wider border border-primary/40 text-primary hover:bg-primary/10 rounded-sm active:scale-95 transition disabled:opacity-50">
                {state === "completed" ? <RotateCcw className={cn("w-3 h-3", update.isPending && "animate-spin")} /> : <Play className="w-3 h-3" />}
                {state === "completed" ? "Replay" : "Start"}
              </button>
            )}
            {camera.visionEnabled && camera.streamType === "video_file" && state !== "completed" && (
              <button data-testid={`button-replay-${camera.id}`} onClick={() => setVision(true)} disabled={update.isPending} title="Replay from start"
                className="p-1 border border-border text-muted-foreground hover:text-foreground rounded-sm active:scale-95 transition">
                <RotateCcw className="w-3 h-3" />
              </button>
            )}
          </div>
        </div>
        {stream ? (
          <div className="grid grid-cols-4 gap-1.5">
            <Stat label="In view" value={<TickerNumber value={stream.hogsInView} />} accent={hot ? "text-secondary" : undefined} />
            <Stat label="Unique" value={<TickerNumber value={stream.uniqueHogs} />} accent="text-secondary" />
            <Stat label="Max conf" value={stream.maxConfidence ? `${(stream.maxConfidence * 100).toFixed(0)}%` : "--"} />
            <Stat label="Progress" value={stream.progress != null ? `${(stream.progress * 100).toFixed(0)}%` : "LIVE"} />
            <Stat label="FPS" value={stream.fps.toFixed(1)} />
            <Stat label="Infer" value={`${stream.inferenceMs.toFixed(0)}ms`} />
            <Stat label="Frames" value={stream.framesProcessed} />
            <Stat label="Last hit" value={timeAgo(stream.lastDetectionAt)} />
          </div>
        ) : (
          <div className="text-[10px] text-muted-foreground uppercase tracking-wider border border-dashed border-border px-2 py-2 text-center">
            {camera.visionEnabled ? "Waiting for engine..." : "Not processing"}
          </div>
        )}
        {stream?.error && (
          <div className="flex items-center gap-1.5 text-[10px] text-destructive bg-destructive/10 border border-destructive/20 rounded-sm px-2 py-1.5">
            <AlertTriangle className="w-3 h-3 shrink-0" /><span className="truncate">{stream.error}</span>
          </div>
        )}
        {stream?.lastDispatchAt && <div className="text-[10px] text-secondary uppercase tracking-wider">Drone dispatched {timeAgo(stream.lastDispatchAt)}</div>}
      </div>
    </div>
  );
}

function AddSampleModal({ samples, onClose }: { samples: VisionSample[]; onClose: () => void }) {
  const qc = useQueryClient();
  const { toast } = useToast();
  const create = useCreateCamera({
    mutation: {
      onSuccess: (c) => {
        qc.invalidateQueries({ queryKey: getListCamerasQueryKey() });
        qc.invalidateQueries({ queryKey: getGetVisionStatusQueryKey() });
        toast({ title: "Test feed added", description: `${c.name} is now processing.` });
        onClose();
      },
      onError: () => toast({ variant: "destructive", title: "Could not add feed" }),
    },
  });
  const add = (s: VisionSample, i: number) =>
    create.mutate({
      data: {
        name: `Test / ${s.name}`, streamType: "video_file", streamUrl: s.streamUrl,
        latitude: 30.2745 + i * 0.0021, longitude: -97.7335 - i * 0.0018,
        locationLabel: "Test footage", visionEnabled: true, isActive: true,
        notes: `${s.attribution} (${s.license}) ${s.sourceUrl}`,
      },
    });
  return (
    <div className="fixed inset-0 bg-black/60 backdrop-blur-sm z-50 flex items-center justify-center p-4">
      <div className="hud-in bg-card border border-border rounded w-full max-w-2xl max-h-[85dvh] flex flex-col">
        <div className="flex items-center justify-between px-5 py-4 border-b border-border">
          <span className="text-sm uppercase tracking-wider font-bold">Add Test Video Feed</span>
          <button data-testid="button-close-samples" onClick={onClose} className="text-muted-foreground hover:text-foreground"><X className="w-4 h-4" /></button>
        </div>
        <div className="p-4 space-y-2 overflow-auto">
          {samples.length === 0 && <div className="text-xs text-muted-foreground text-center py-6">No bundled samples available.</div>}
          {samples.map((s, i) => (
            <div key={s.id} data-testid={`row-sample-${s.id}`} className="hud-in border border-border rounded-sm p-3 flex gap-3 items-start hover:border-primary/30 transition-colors" style={{ animationDelay: `${i * 50}ms` }}>
              <Film className="w-5 h-5 text-primary shrink-0 mt-0.5" />
              <div className="flex-1 min-w-0 space-y-1">
                <div className="flex items-center gap-2"><span className="text-sm font-bold">{s.name}</span><span className="text-[10px] text-muted-foreground">{s.durationSeconds.toFixed(0)}s</span></div>
                <div className="text-xs text-muted-foreground">{s.description}</div>
                <div className="text-[10px] text-muted-foreground flex flex-wrap gap-x-2">
                  <span>{s.attribution}</span><span className="text-primary/80">{s.license}</span>
                  <a href={s.sourceUrl} target="_blank" rel="noreferrer" className="inline-flex items-center gap-0.5 hover:text-foreground underline-offset-2 hover:underline">source <ExternalLink className="w-2.5 h-2.5" /></a>
                </div>
              </div>
              <button data-testid={`button-add-sample-${s.id}`} onClick={() => add(s, i)} disabled={create.isPending}
                className="shrink-0 flex items-center gap-1 px-2.5 py-1.5 text-[10px] uppercase tracking-wider rounded-sm bg-primary text-primary-foreground hover:bg-primary/90 active:scale-95 transition disabled:opacity-50">
                <Plus className="w-3 h-3" /> Add
              </button>
            </div>
          ))}
        </div>
      </div>
    </div>
  );
}

export default function VisionPage() {
  const [showAdd, setShowAdd] = useState(false);
  const conn = useLiveConnectionState();
  const qc = useQueryClient();
  const status = useGetVisionStatus({ query: { queryKey: getGetVisionStatusQueryKey(), refetchInterval: 1500, retry: false } });
  const { data: samples } = useListVisionSamples({ query: { queryKey: getListVisionSamplesQueryKey() } });
  const { data: dispatches, isLoading: dLoading } = useListDispatches({ limit: 20 }, { query: { queryKey: getListDispatchesQueryKey({ limit: 20 }), refetchInterval: 5000 } });
  const { data: cameras, isLoading: cLoading } = useListCameras({ query: { queryKey: getListCamerasQueryKey(), refetchInterval: 10000 } });
  useLiveEvent("camera_updated", () => qc.invalidateQueries({ queryKey: getGetVisionStatusQueryKey() }));

  const vs = status.data;
  const offline = status.isError || (vs && !vs.online);
  const streamMap = useMemo(() => new Map((vs?.streams ?? []).map((s) => [s.cameraId, s])), [vs]);

  const feeds = useMemo(() => {
    const list = (cameras ?? []).filter((c) => c.visionEnabled || streamMap.has(c.id) || c.streamType === "video_file");
    const rank = (c: Camera) => {
      const st = streamMap.get(c.id)?.state;
      return st === "running" || st === "starting" || st === "reconnecting" ? 0 : st === "completed" ? 1 : c.visionEnabled ? 2 : 3;
    };
    return [...list].sort((a, b) => rank(a) - rank(b));
  }, [cameras, streamMap]);

  const liveIds = useMemo(() => {
    const ids = new Set<number>();
    for (const c of feeds) {
      if (ids.size >= MAX_LIVE) break;
      const st = streamMap.get(c.id)?.state;
      if (st === "running" || st === "starting" || st === "reconnecting" || st === "completed") ids.add(c.id);
    }
    return ids;
  }, [feeds, streamMap]);

  const current = dispatches?.find(isActiveDispatch);
  const totalUnique = (vs?.streams ?? []).reduce((a, s) => a + s.uniqueHogs, 0);
  const inView = (vs?.streams ?? []).reduce((a, s) => a + s.hogsInView, 0);
  const p = vs?.pipeline;

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h2 className="text-xl font-bold tracking-tight uppercase border-b-2 border-primary pb-1 inline-block">AI Vision</h2>
          <p className="text-[10px] text-muted-foreground uppercase tracking-wider mt-1 flex items-center gap-1.5">
            <Radio className={cn("w-3 h-3", conn === "open" ? "text-primary" : "text-secondary")} /> Event link {conn}
          </p>
        </div>
        <button data-testid="button-add-test-feed" onClick={() => setShowAdd(true)}
          className="flex items-center gap-2 px-3 py-1.5 text-xs uppercase tracking-wider rounded-sm bg-primary text-primary-foreground hover:bg-primary/90 active:scale-95 transition">
          <Plus className="w-3.5 h-3.5" /> Add Test Feed
        </button>
      </div>

      {/* Engine strip */}
      <div className="bg-card/50 border border-border rounded-sm" data-testid="panel-engine">
        <div className="flex flex-wrap items-center gap-x-5 gap-y-2 px-4 py-3 border-b border-border/50 bg-muted/20">
          <div className="flex items-center gap-2">
            <Power className={cn("w-4 h-4", offline ? "text-destructive" : "text-primary")} />
            <span className={cn("text-sm font-bold uppercase tracking-wider", offline ? "text-destructive" : "text-primary")} data-testid="status-engine">
              {status.isLoading ? "Contacting..." : offline ? "Engine Offline" : "Engine Online"}
            </span>
          </div>
          {vs && !offline && (
            <>
              <span className={cn("text-[10px] uppercase tracking-wider px-1.5 py-0.5 border rounded-sm", vs.modelsReady ? "border-primary/40 text-primary" : "border-secondary/40 text-secondary animate-pulse")}>
                {vs.modelsReady ? "Models ready" : "Loading models"}
              </span>
              <span className="text-[10px] text-muted-foreground uppercase">v{vs.version} / up {Math.floor(vs.uptimeSeconds / 60)}m {Math.floor(vs.uptimeSeconds % 60)}s</span>
              <span className={cn("text-[10px] uppercase", vs.bridge.connected ? "text-primary" : "text-destructive")}>
                Bridge {vs.bridge.connected ? "linked" : "down"} / {vs.bridge.eventsSent} sent{vs.bridge.eventsFailed ? ` / ${vs.bridge.eventsFailed} failed` : ""}
              </span>
            </>
          )}
          <div className="ml-auto flex gap-4 text-xs">
            <span><span className="text-[10px] text-muted-foreground uppercase mr-1">In view</span><TickerNumber value={inView} className="text-secondary font-bold" /></span>
            <span><span className="text-[10px] text-muted-foreground uppercase mr-1">Unique</span><TickerNumber value={totalUnique} className="text-secondary font-bold" /></span>
          </div>
        </div>
        {status.isLoading ? (
          <div className="p-4 grid grid-cols-2 md:grid-cols-6 gap-2">{[...Array(6)].map((_, i) => <div key={i} className="h-10 bg-muted animate-pulse" />)}</div>
        ) : offline ? (
          <div className="p-4 flex flex-wrap items-center gap-3 text-xs text-muted-foreground">
            <AlertTriangle className="w-4 h-4 text-destructive" />
            The vision engine is not responding. Feeds will resume once it comes back.
            <button data-testid="button-retry-engine" onClick={() => status.refetch()} className="px-2 py-1 border border-border rounded-sm uppercase text-[10px] tracking-wider hover:text-foreground">Retry now</button>
          </div>
        ) : p && (
          <div className="p-3 grid grid-cols-2 sm:grid-cols-4 lg:grid-cols-8 gap-1.5">
            <Stat label="Mode" value={p.mode.replace("_", "-")} />
            <Stat label="Detector" value={p.detectorModel} />
            <Stat label="Classifier" value={p.classifierModel ?? "--"} />
            <Stat label="Device" value={`${p.device} / ${p.imageSize}px`} />
            <Stat label="Det thresh" value={`${(p.detectionThreshold * 100).toFixed(0)}%`} />
            <Stat label="Hog thresh" value={`${(p.hogThreshold * 100).toFixed(0)}%`} />
            <Stat label="Dispatch at" value={`${(p.dispatchThreshold * 100).toFixed(0)}%`} accent="text-secondary" />
            <Stat label="Cooldown / max" value={`${p.dispatchCooldownSeconds}s / ${p.maxFps}fps`} />
          </div>
        )}
        {vs?.modelError && <div className="mx-3 mb-3 text-[10px] text-destructive bg-destructive/10 border border-destructive/20 px-2 py-1.5 rounded-sm">Model error: {vs.modelError}</div>}
        {vs?.bridge.lastError && <div className="mx-3 mb-3 text-[10px] text-secondary">Bridge: {vs.bridge.lastError}</div>}
      </div>

      {current && <DispatchBanner dispatch={current} />}

      <div className="grid grid-cols-1 xl:grid-cols-3 gap-5">
        <div className="xl:col-span-2">
          {cLoading ? (
            <div className="grid grid-cols-1 md:grid-cols-2 gap-4">{[1, 2].map((i) => <div key={i} className="aspect-video bg-muted animate-pulse rounded-sm" />)}</div>
          ) : feeds.length === 0 ? (
            <div className="border border-dashed border-border rounded-sm p-10 text-center space-y-3">
              <ScanEye className="w-10 h-10 mx-auto text-muted-foreground opacity-40" />
              <div className="text-sm uppercase tracking-wider text-muted-foreground">No vision feeds</div>
              <div className="text-xs text-muted-foreground">Add a bundled boar clip, or enable vision on a camera.</div>
              <button data-testid="button-add-first-feed" onClick={() => setShowAdd(true)} className="inline-flex items-center gap-2 px-3 py-1.5 text-xs uppercase tracking-wider rounded-sm bg-primary text-primary-foreground">
                <Plus className="w-3.5 h-3.5" /> Add Test Feed
              </button>
            </div>
          ) : (
            <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
              {feeds.map((c, i) => <FeedTile key={c.id} camera={c} stream={streamMap.get(c.id)} live={liveIds.has(c.id)} index={i} />)}
            </div>
          )}
        </div>

        <div className="bg-card/40 border border-border rounded-sm self-start">
          <div className="px-4 py-3 border-b border-border/50 bg-muted/20 text-sm uppercase tracking-widest flex items-center gap-2">
            <Cpu className="w-4 h-4 text-secondary" /> Dispatch Log
          </div>
          <div className="max-h-[560px] overflow-auto divide-y divide-border/50">
            {dLoading ? (
              <div className="p-3 space-y-2">{[1, 2, 3].map((i) => <div key={i} className="h-12 bg-muted animate-pulse" />)}</div>
            ) : !dispatches?.length ? (
              <div className="p-6 text-center text-xs text-muted-foreground">No dispatches. The drone launches automatically at {p ? `${(p.dispatchThreshold * 100).toFixed(0)}%` : "80%"} hog confidence.</div>
            ) : dispatches.map((d) => (
              <div key={d.id} data-testid={`row-dispatch-${d.id}`} className="hud-in px-3 py-2.5 text-xs space-y-1">
                <div className="flex items-center justify-between gap-2">
                  <span className="font-bold truncate">#{d.id} {d.cameraName ?? d.targetLabel ?? "Target"}</span>
                  <span className={cn("px-1.5 py-0.5 border rounded-sm text-[9px] uppercase tracking-wider shrink-0", DISPATCH_STYLE[d.status])}>{d.status.replace("_", " ")}</span>
                </div>
                <div className="flex items-center justify-between gap-2 text-[10px] text-muted-foreground">
                  <span className="tabular-nums">
                    {(d.confidence * 100).toFixed(1)}%{d.trackId != null ? ` / trk ${d.trackId}` : ""}{d.distanceM != null ? ` / ${Math.round(d.distanceM)}m` : ""} / {timeAgo(d.createdAt)}
                  </span>
                  {isActiveDispatch(d) && <RecallButton dispatch={d} compact />}
                </div>
                {d.statusReason && <div className="text-[10px] text-muted-foreground/80 truncate">{d.statusReason}</div>}
              </div>
            ))}
          </div>
        </div>
      </div>

      {showAdd && <AddSampleModal samples={samples ?? []} onClose={() => setShowAdd(false)} />}
    </div>
  );
}
