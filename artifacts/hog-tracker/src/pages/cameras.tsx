import { useState, useRef } from "react";
import {
  useListCameras, useCreateCamera, useUpdateCamera, useDeleteCamera,
  useCaptureSnapshot, useAnalyzeCamera, useListCameraDetections,
  getListCamerasQueryKey, getListCameraDetectionsQueryKey,
  useListVisionSamples, getListVisionSamplesQueryKey, getGetVisionStatusQueryKey,
} from "@workspace/api-client-react";
import { useQueryClient } from "@tanstack/react-query";
import { cn } from "@/lib/utils";
import {
  Camera, Plus, RefreshCw, Scan, Trash2, Eye, EyeOff,
  MapPin, AlertTriangle, ChevronDown, ChevronUp, X, ScanEye,
} from "lucide-react";

type StreamType = "rtsp" | "mjpeg" | "http_snapshot" | "simulated" | "video_file";

const STREAM_TYPE_LABELS: Record<StreamType, string> = {
  rtsp: "RTSP Stream",
  mjpeg: "MJPEG Stream",
  http_snapshot: "HTTP Snapshot",
  simulated: "Simulated (Test)",
  video_file: "Test Video (Vision)",
};

const STREAM_TYPE_HINTS: Record<StreamType, string> = {
  rtsp: "rtsp://user:pass@192.168.1.100:554/stream",
  mjpeg: "http://192.168.1.100:8080/video.mjpg",
  http_snapshot: "http://192.168.1.100/snapshot.jpg",
  simulated: "sim://test-camera-1",
  video_file: "Pick a bundled sample clip",
};

function timeSince(dateStr: string | null | undefined) {
  if (!dateStr) return "Never";
  const diff = Date.now() - new Date(dateStr).getTime();
  const s = Math.floor(diff / 1000);
  if (s < 60) return `${s}s ago`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m ago`;
  return `${Math.floor(m / 60)}h ago`;
}

// ─── Add Camera Form ──────────────────────────────────────────────────────────

function AddCameraModal({ onClose }: { onClose: () => void }) {
  const queryClient = useQueryClient();
  const createCamera = useCreateCamera({
    mutation: {
      onSuccess: () => {
        queryClient.invalidateQueries({ queryKey: getListCamerasQueryKey() });
        onClose();
      },
    },
  });

  const [form, setForm] = useState({
    name: "",
    streamUrl: "",
    streamType: "simulated" as StreamType,
    latitude: "",
    longitude: "",
    locationLabel: "",
    notes: "",
    visionEnabled: false,
  });
  const { data: samples } = useListVisionSamples({ query: { queryKey: getListVisionSamplesQueryKey() } });

  const set = (key: string, val: string | boolean) => setForm(f => ({ ...f, [key]: val }));

  const handleSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    createCamera.mutate({
      data: {
        name: form.name.trim(),
        streamUrl: form.streamUrl.trim() || `sim://${form.name.toLowerCase().replace(/\s+/g, "-")}`,
        streamType: form.streamType,
        latitude: form.latitude ? parseFloat(form.latitude) : form.streamType === "video_file" ? 30.2745 : null,
        longitude: form.longitude ? parseFloat(form.longitude) : form.streamType === "video_file" ? -97.7335 : null,
        locationLabel: form.locationLabel || null,
        notes: form.notes || null,
        isActive: true,
        visionEnabled: form.streamType === "video_file" ? true : form.visionEnabled,
      },
    });
  };

  return (
    <div className="fixed inset-0 bg-black/60 backdrop-blur-sm z-50 flex items-center justify-center p-4">
      <div className="bg-card border border-border rounded w-full max-w-lg">
        <div className="flex items-center justify-between px-5 py-4 border-b border-border">
          <span className="font-mono text-sm uppercase tracking-wider font-bold">Add Camera</span>
          <button onClick={onClose} className="text-muted-foreground hover:text-foreground transition-colors">
            <X className="w-4 h-4" />
          </button>
        </div>

        <form onSubmit={handleSubmit} className="p-5 space-y-4">
          {/* Stream type selector */}
          <div>
            <label className="block text-[10px] font-mono uppercase tracking-wider text-muted-foreground mb-2">
              Stream Type
            </label>
            <div className="grid grid-cols-2 gap-2">
              {(["simulated", "video_file", "http_snapshot", "mjpeg", "rtsp"] as StreamType[]).map(t => (
                <button
                  key={t} type="button"
                  onClick={() => { set("streamType", t); set("streamUrl", ""); }}
                  className={cn(
                    "px-3 py-2 text-left rounded-sm border text-xs font-mono transition-colors",
                    form.streamType === t
                      ? "border-primary/40 bg-primary/10 text-primary"
                      : "border-border text-muted-foreground hover:border-primary/20 hover:text-foreground"
                  )}
                >
                  <div className="uppercase tracking-wider font-bold">{t.replace("_", " ")}</div>
                  <div className="text-[10px] mt-0.5 opacity-70">{STREAM_TYPE_LABELS[t]}</div>
                </button>
              ))}
            </div>
          </div>

          {/* Name */}
          <div>
            <label className="block text-[10px] font-mono uppercase tracking-wider text-muted-foreground mb-1">
              Camera Name *
            </label>
            <input required value={form.name} onChange={e => set("name", e.target.value)} placeholder="North Gate Cam 1"
              className="w-full bg-background border border-border rounded-sm px-3 py-2 text-sm font-mono focus:outline-none focus:border-primary/40" />
          </div>

          {form.streamType === "video_file" && (
            <div>
              <label className="block text-[10px] font-mono uppercase tracking-wider text-muted-foreground mb-2">Sample Clip *</label>
              <div className="space-y-1.5 max-h-48 overflow-auto">
                {(samples ?? []).length === 0 && <div className="text-[10px] text-muted-foreground">No samples available.</div>}
                {(samples ?? []).map(sm => (
                  <button key={sm.id} type="button" data-testid={`button-pick-sample-${sm.id}`}
                    onClick={() => setForm(f => ({ ...f, streamUrl: sm.streamUrl, name: f.name || `Test / ${sm.name}`, notes: `${sm.attribution} (${sm.license}) ${sm.sourceUrl}` }))}
                    className={cn("w-full text-left px-3 py-2 rounded-sm border text-xs font-mono transition-colors",
                      form.streamUrl === sm.streamUrl ? "border-primary/40 bg-primary/10 text-primary" : "border-border text-muted-foreground hover:border-primary/20 hover:text-foreground")}>
                    <div className="font-bold">{sm.name} <span className="font-normal opacity-60">{sm.durationSeconds.toFixed(0)}s</span></div>
                    <div className="text-[10px] opacity-70 truncate">{sm.attribution} / {sm.license}</div>
                  </button>
                ))}
              </div>
            </div>
          )}

          {form.streamType !== "video_file" && (
            <label className="flex items-center gap-2 text-[10px] font-mono uppercase tracking-wider text-muted-foreground cursor-pointer">
              <input type="checkbox" data-testid="input-vision-enabled" checked={form.visionEnabled} onChange={e => set("visionEnabled", e.target.checked)} className="accent-[hsl(var(--primary))]" />
              Enable AI vision processing
            </label>
          )}

          {/* Stream URL */}
          {form.streamType !== "video_file" && <div>
            <label className="block text-[10px] font-mono uppercase tracking-wider text-muted-foreground mb-1">
              Stream URL {form.streamType !== "simulated" ? "*" : "(auto-generated if blank)"}
            </label>
            <input
              value={form.streamUrl}
              onChange={e => set("streamUrl", e.target.value)}
              placeholder={STREAM_TYPE_HINTS[form.streamType]}
              required={form.streamType !== "simulated"}
              className="w-full bg-background border border-border rounded-sm px-3 py-2 text-sm font-mono focus:outline-none focus:border-primary/40"
            />
          </div>}

          {/* Location fields */}
          <div className="grid grid-cols-2 gap-3">
            <div>
              <label className="block text-[10px] font-mono uppercase tracking-wider text-muted-foreground mb-1">Latitude</label>
              <input type="number" step="any" value={form.latitude} onChange={e => set("latitude", e.target.value)}
                placeholder="30.2672"
                className="w-full bg-background border border-border rounded-sm px-3 py-2 text-sm font-mono focus:outline-none focus:border-primary/40" />
            </div>
            <div>
              <label className="block text-[10px] font-mono uppercase tracking-wider text-muted-foreground mb-1">Longitude</label>
              <input type="number" step="any" value={form.longitude} onChange={e => set("longitude", e.target.value)}
                placeholder="-97.7431"
                className="w-full bg-background border border-border rounded-sm px-3 py-2 text-sm font-mono focus:outline-none focus:border-primary/40" />
            </div>
          </div>

          <div>
            <label className="block text-[10px] font-mono uppercase tracking-wider text-muted-foreground mb-1">Location Label</label>
            <input value={form.locationLabel} onChange={e => set("locationLabel", e.target.value)}
              placeholder="North perimeter fence, Gate 3"
              className="w-full bg-background border border-border rounded-sm px-3 py-2 text-sm font-mono focus:outline-none focus:border-primary/40" />
          </div>

          <div>
            <label className="block text-[10px] font-mono uppercase tracking-wider text-muted-foreground mb-1">Notes</label>
            <textarea value={form.notes} onChange={e => set("notes", e.target.value)} rows={2}
              placeholder="Covers the eastern hay field approach..."
              className="w-full bg-background border border-border rounded-sm px-3 py-2 text-sm font-mono focus:outline-none focus:border-primary/40 resize-none" />
          </div>

          <div className="flex gap-3 pt-2 border-t border-border">
            <button type="button" onClick={onClose}
              className="flex-1 px-4 py-2 text-xs font-mono uppercase tracking-wider border border-border text-muted-foreground hover:text-foreground transition-colors rounded-sm">
              Cancel
            </button>
            <button type="submit" disabled={createCamera.isPending || (form.streamType === "video_file" && !form.streamUrl)}
              className="flex-1 px-4 py-2 text-xs font-mono uppercase tracking-wider rounded-sm bg-primary text-primary-foreground hover:bg-primary/90 disabled:opacity-50 transition-colors">
              {createCamera.isPending ? "Adding..." : "Add Camera"}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}

// ─── Camera Card ──────────────────────────────────────────────────────────────

function CameraCard({ camera, onDeleted }: { camera: any; onDeleted: () => void }) {
  const queryClient = useQueryClient();
  const [expanded, setExpanded] = useState(false);
  const [liveSnapshot, setLiveSnapshot] = useState<{ base64: string; mime: string; at: string } | null>(null);
  const [analyzing, setAnalyzing] = useState(false);
  const [lastResult, setLastResult] = useState<any | null>(null);
  const [snapError, setSnapError] = useState<string | null>(null);

  const captureSnapshot = useCaptureSnapshot();
  const analyzeCamera = useAnalyzeCamera();
  const updateCamera = useUpdateCamera({
    mutation: { onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: getListCamerasQueryKey() });
      queryClient.invalidateQueries({ queryKey: getGetVisionStatusQueryKey() });
    } },
  });
  const toggleVision = () => updateCamera.mutate({ id: camera.id, data: { visionEnabled: !camera.visionEnabled } });
  const deleteCamera = useDeleteCamera({
    mutation: { onSuccess: onDeleted },
  });

  const { data: allDetections } = useListCameraDetections(camera.id, {
    query: { enabled: expanded, queryKey: getListCameraDetectionsQueryKey(camera.id) },
  });
  const detections = allDetections?.slice(0, 5);

  const snap = async () => {
    setSnapError(null);
    try {
      const result = await captureSnapshot.mutateAsync({ id: camera.id });
      setLiveSnapshot({ base64: result.imageBase64, mime: result.mimeType, at: result.capturedAt });
    } catch (err: any) {
      setSnapError(err?.response?.data?.error ?? err.message ?? "Snapshot failed");
    }
  };

  const analyze = async () => {
    setSnapError(null);
    setAnalyzing(true);
    try {
      const result = await analyzeCamera.mutateAsync({ id: camera.id });
      setLastResult(result);
      setLiveSnapshot({ base64: result.imageBase64 ?? "", mime: "image/jpeg", at: result.createdAt });
      queryClient.invalidateQueries({ queryKey: getListCamerasQueryKey() });
    } catch (err: any) {
      setSnapError(err?.response?.data?.error ?? err.message ?? "Analysis failed");
    } finally {
      setAnalyzing(false);
    }
  };

  const toggleActive = () => {
    updateCamera.mutate({ id: camera.id, data: { isActive: !camera.isActive } });
  };

  const displayImg = liveSnapshot?.base64 ?? camera.lastSnapshotBase64;
  const displayMime = liveSnapshot?.mime ?? "image/jpeg";

  return (
    <div className={cn(
      "bg-card border rounded overflow-hidden transition-colors",
      camera.isActive ? "border-border" : "border-border/40 opacity-60"
    )}>
      {/* Snapshot area */}
      <div className="relative bg-black aspect-video flex items-center justify-center group">
        {displayImg ? (
          <img
            src={`data:${displayMime};base64,${displayImg}`}
            alt={camera.name}
            className="w-full h-full object-cover"
          />
        ) : (
          <div className="flex flex-col items-center gap-2 text-muted-foreground">
            <Camera className="w-8 h-8 opacity-30" />
            <span className="text-xs font-mono uppercase tracking-wider opacity-50">No snapshot</span>
          </div>
        )}

        {/* Overlay badges */}
        <div className="absolute top-2 left-2 flex gap-1.5">
          <span className={cn(
            "px-1.5 py-0.5 rounded-sm text-[10px] font-mono uppercase tracking-wider border",
            camera.isActive
              ? "border-green-500/40 text-green-400 bg-black/60"
              : "border-red-500/40 text-red-400 bg-black/60"
          )}>
            {camera.isActive ? "Live" : "Off"}
          </span>
          <span className="px-1.5 py-0.5 rounded-sm text-[10px] font-mono uppercase tracking-wider border border-white/10 text-white/60 bg-black/60">
            {camera.streamType.replace("_", " ")}
          </span>
          {camera.visionEnabled && (
            <span data-testid={`status-vision-${camera.id}`} className="hud-in flex items-center gap-1 px-1.5 py-0.5 rounded-sm text-[10px] font-mono uppercase tracking-wider border border-primary/50 text-primary bg-black/60">
              <span className="w-1.5 h-1.5 rounded-full bg-primary animate-pulse" /> Vision
            </span>
          )}
        </div>

        {/* Last result overlay */}
        {lastResult && (
          <div className={cn(
            "absolute bottom-2 left-2 right-2 px-2 py-1.5 rounded-sm text-xs font-mono border backdrop-blur-sm",
            lastResult.hogsDetected
              ? "border-red-500/40 bg-red-950/80 text-red-300"
              : "border-green-500/40 bg-green-950/80 text-green-300"
          )}>
            {lastResult.hogsDetected
              ? `${lastResult.hogCount} HOG${lastResult.hogCount !== 1 ? "S" : ""} DETECTED — ${(lastResult.confidence * 100).toFixed(0)}% conf`
              : "No hogs detected"}
          </div>
        )}
      </div>

      {/* Camera info */}
      <div className="p-3 space-y-3">
        <div className="flex items-start justify-between gap-2">
          <div>
            <div className="text-sm font-mono font-bold truncate">{camera.name}</div>
            {camera.locationLabel && (
              <div className="flex items-center gap-1 text-[10px] text-muted-foreground mt-0.5">
                <MapPin className="w-3 h-3 shrink-0" />
                <span className="truncate">{camera.locationLabel}</span>
              </div>
            )}
          </div>
          <div className="flex items-center gap-1 shrink-0">
            <button onClick={toggleVision} data-testid={`button-toggle-vision-${camera.id}`} disabled={updateCamera.isPending}
              title={camera.visionEnabled ? "Stop AI vision" : "Start AI vision"}
              className={cn("p-1.5 rounded-sm transition-colors active:scale-95",
                camera.visionEnabled ? "text-primary bg-primary/10 hover:bg-primary/20" : "text-muted-foreground hover:bg-muted hover:text-foreground")}>
              <ScanEye className="w-3.5 h-3.5" />
            </button>
            <button onClick={toggleActive} title={camera.isActive ? "Disable camera" : "Enable camera"}
              className="p-1.5 rounded-sm hover:bg-muted text-muted-foreground hover:text-foreground transition-colors">
              {camera.isActive ? <Eye className="w-3.5 h-3.5" /> : <EyeOff className="w-3.5 h-3.5" />}
            </button>
            <button onClick={() => deleteCamera.mutate({ id: camera.id })}
              title="Remove camera"
              className="p-1.5 rounded-sm hover:bg-red-500/10 text-muted-foreground hover:text-red-400 transition-colors">
              <Trash2 className="w-3.5 h-3.5" />
            </button>
          </div>
        </div>

        {/* Snapshot URL truncated */}
        {/* Item 10: the server only ever sends the URL with the password replaced by *** */}
        <div className="text-[10px] font-mono text-muted-foreground truncate" title={camera.hasCredentials ? "password stored on the server, never shown" : undefined}>
          {camera.hasCredentials ? "🔒 " : ""}{camera.streamUrlRedacted ?? camera.streamUrl}
        </div>

        {/* Error */}
        {snapError && (
          <div className="flex items-center gap-1.5 text-[10px] font-mono text-red-400 bg-red-500/10 border border-red-500/20 rounded-sm px-2 py-1.5">
            <AlertTriangle className="w-3 h-3 shrink-0" />
            <span className="truncate">{snapError}</span>
          </div>
        )}

        {/* Action buttons */}
        <div className="flex gap-2">
          <button
            data-testid={`btn-snapshot-${camera.id}`}
            onClick={snap}
            disabled={!camera.isActive || captureSnapshot.isPending}
            className="flex-1 flex items-center justify-center gap-1.5 px-2 py-1.5 text-[10px] font-mono uppercase tracking-wider rounded-sm border border-border text-muted-foreground hover:text-foreground hover:border-primary/30 disabled:opacity-40 disabled:cursor-not-allowed transition-colors"
          >
            <RefreshCw className={cn("w-3 h-3", captureSnapshot.isPending && "animate-spin")} />
            Snapshot
          </button>
          <button
            data-testid={`btn-analyze-${camera.id}`}
            onClick={analyze}
            disabled={!camera.isActive || analyzing}
            className="flex-1 flex items-center justify-center gap-1.5 px-2 py-1.5 text-[10px] font-mono uppercase tracking-wider rounded-sm border border-primary/30 text-primary hover:bg-primary/10 disabled:opacity-40 disabled:cursor-not-allowed transition-colors"
          >
            <Scan className={cn("w-3 h-3", analyzing && "animate-pulse")} />
            {analyzing ? "Scanning..." : "AI Analyze"}
          </button>
        </div>

        {/* Last snapshot time */}
        <div className="text-[10px] text-muted-foreground font-mono">
          Last snapshot: {timeSince(liveSnapshot?.at ?? camera.lastSnapshotAt)}
        </div>

        {/* Expandable detection history */}
        <button
          onClick={() => setExpanded(!expanded)}
          className="w-full flex items-center justify-between text-[10px] font-mono uppercase tracking-wider text-muted-foreground hover:text-foreground transition-colors pt-2 border-t border-border"
        >
          <span>Detection History</span>
          {expanded ? <ChevronUp className="w-3 h-3" /> : <ChevronDown className="w-3 h-3" />}
        </button>

        {expanded && (
          <div className="space-y-1.5">
            {(detections ?? []).length === 0 ? (
              <div className="text-[10px] text-muted-foreground font-mono text-center py-2">No detections yet</div>
            ) : (
              (detections ?? []).map(d => (
                <div key={d.id} className={cn(
                  "flex items-center gap-2 px-2 py-1.5 rounded-sm border text-[10px] font-mono",
                  d.hogsDetected ? "border-red-500/20 bg-red-500/5 text-red-300" : "border-border text-muted-foreground"
                )}>
                  <span className={cn("w-1.5 h-1.5 rounded-full shrink-0", d.hogsDetected ? "bg-red-400" : "bg-muted-foreground")} />
                  <span className="flex-1 truncate">
                    {d.hogsDetected ? `${d.hogCount} hog${d.hogCount !== 1 ? "s" : ""} — ${(d.confidence * 100).toFixed(0)}%` : "No hogs"}
                  </span>
                  <span className="text-muted-foreground shrink-0">{timeSince(d.createdAt)}</span>
                </div>
              ))
            )}
          </div>
        )}
      </div>
    </div>
  );
}

// ─── Main Page ────────────────────────────────────────────────────────────────

export default function CamerasPage() {
  const queryClient = useQueryClient();
  const [showAdd, setShowAdd] = useState(false);
  const [analyzing, setAnalyzing] = useState<Set<number>>(new Set());
  const analyzeCamera = useAnalyzeCamera();

  const { data: cameras, isLoading } = useListCameras({
    query: { queryKey: getListCamerasQueryKey(), refetchInterval: 30000 },
  });

  const invalidate = () => queryClient.invalidateQueries({ queryKey: getListCamerasQueryKey() });

  const analyzeAll = async () => {
    if (!cameras?.length) return;
    const active = cameras.filter(c => c.isActive);
    setAnalyzing(new Set(active.map(c => c.id)));
    await Promise.allSettled(active.map(c => analyzeCamera.mutateAsync({ id: c.id })));
    setAnalyzing(new Set());
    invalidate();
  };

  return (
    <div className="space-y-6">
      {/* Header */}
      <div className="flex items-center justify-between">
        <div>
          <h2 className="text-xl font-bold tracking-wider uppercase">Surveillance Cameras</h2>
          <p className="text-xs text-muted-foreground uppercase tracking-wider mt-0.5">
            {cameras?.length ?? 0} camera{cameras?.length !== 1 ? "s" : ""} registered
            {cameras ? ` · ${cameras.filter(c => c.isActive).length} active` : ""}
          </p>
        </div>
        <div className="flex items-center gap-2">
          {(cameras?.length ?? 0) > 0 && (
            <button
              data-testid="btn-analyze-all"
              onClick={analyzeAll}
              disabled={analyzeCamera.isPending || analyzing.size > 0}
              className="flex items-center gap-2 px-3 py-1.5 text-xs font-mono uppercase tracking-wider border border-primary/30 text-primary hover:bg-primary/10 disabled:opacity-50 transition-colors rounded-sm"
            >
              <Scan className={cn("w-3.5 h-3.5", analyzing.size > 0 && "animate-pulse")} />
              {analyzing.size > 0 ? `Scanning ${analyzing.size}...` : "Analyze All"}
            </button>
          )}
          <button
            data-testid="btn-add-camera"
            onClick={() => setShowAdd(true)}
            className="flex items-center gap-2 px-3 py-1.5 text-xs font-mono uppercase tracking-wider rounded-sm bg-primary text-primary-foreground hover:bg-primary/90 transition-colors"
          >
            <Plus className="w-3.5 h-3.5" />
            Add Camera
          </button>
        </div>
      </div>

      {/* Empty state */}
      {!isLoading && (cameras?.length ?? 0) === 0 && (
        <div className="border border-dashed border-border rounded p-12 text-center space-y-4">
          <Camera className="w-12 h-12 mx-auto text-muted-foreground opacity-30" />
          <div>
            <div className="text-sm font-mono uppercase tracking-wider text-muted-foreground">No cameras configured</div>
            <div className="text-xs text-muted-foreground mt-1">Add RTSP, MJPEG, HTTP snapshot, or simulated cameras</div>
          </div>
          <button
            onClick={() => setShowAdd(true)}
            className="inline-flex items-center gap-2 px-4 py-2 text-xs font-mono uppercase tracking-wider rounded-sm bg-primary text-primary-foreground hover:bg-primary/90 transition-colors"
          >
            <Plus className="w-3.5 h-3.5" />
            Add First Camera
          </button>
        </div>
      )}

      {/* Loading */}
      {isLoading && (
        <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 xl:grid-cols-4 gap-4">
          {[1, 2, 3].map(i => (
            <div key={i} className="bg-card border border-border rounded overflow-hidden animate-pulse">
              <div className="aspect-video bg-muted" />
              <div className="p-3 space-y-2">
                <div className="h-4 bg-muted rounded w-3/4" />
                <div className="h-3 bg-muted rounded w-1/2" />
              </div>
            </div>
          ))}
        </div>
      )}

      {/* Camera grid */}
      {(cameras?.length ?? 0) > 0 && (
        <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 xl:grid-cols-4 gap-4">
          {cameras!.map(camera => (
            <CameraCard key={camera.id} camera={camera} onDeleted={invalidate} />
          ))}
        </div>
      )}

      {/* Stream type legend */}
      <div className="bg-card border border-border rounded p-4 space-y-3">
        <div className="text-xs font-mono uppercase tracking-wider text-muted-foreground">Supported Stream Types</div>
        <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-5 gap-3">
          {(Object.entries(STREAM_TYPE_LABELS) as [StreamType, string][]).map(([type, label]) => (
            <div key={type} className="space-y-1">
              <div className="text-xs font-mono font-bold uppercase tracking-wider">{label}</div>
              <div className="text-[10px] text-muted-foreground font-mono truncate">{STREAM_TYPE_HINTS[type]}</div>
              <div className="text-[10px] text-muted-foreground">
                {type === "rtsp" && "Requires ffmpeg installed on server"}
                {type === "mjpeg" && "HTTP multipart JPEG stream"}
                {type === "http_snapshot" && "Single JPEG/PNG image URL"}
                {type === "simulated" && "Synthetic frames for testing AI analysis"}
                {type === "video_file" && "Bundled boar footage, plays once through the vision engine"}
              </div>
            </div>
          ))}
        </div>
      </div>

      {/* Add camera modal */}
      {showAdd && <AddCameraModal onClose={() => setShowAdd(false)} />}
    </div>
  );
}
