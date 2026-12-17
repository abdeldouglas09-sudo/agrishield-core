import { useMemo, useState } from "react";
import {
  useGetDroneAi,
  useGetDroneHealth,
  useGetDroneModel,
  getGetDroneAiQueryKey,
  getGetDroneHealthQueryKey,
  getGetDroneModelQueryKey,
  type AiExplanation,
} from "@workspace/api-client-react";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { BrainCircuit, ShieldAlert, Database, Radio, Target, Wind, Camera, Bell } from "lucide-react";
import { useLiveEvent, useLiveConnectionState } from "@/lib/live-events";

// AI Command: the tactical brain of the Python flight engine, live.
// Everything here is read-only; the drone is flown by the engine, and the
// pilot's RC transmitter always wins. Data: GET /api/drone/ai (+ WebSocket "ai"
// stream, incl. `perception`: live camera detections + alerts), /api/drone/health,
// /api/drone/model. Alert snapshots: /api/drone/snapshots/<day>/<file>.jpg.

type Rec = Record<string, unknown>;

const num = (v: unknown): number | null => (typeof v === "number" && Number.isFinite(v) ? v : null);
const str = (v: unknown): string | null => (typeof v === "string" ? v : null);
const rec = (v: unknown): Rec | null => (v && typeof v === "object" && !Array.isArray(v) ? (v as Rec) : null);
const arr = (v: unknown): unknown[] => (Array.isArray(v) ? v : []);
const fmt = (v: unknown, digits = 1, unit = ""): string => {
  const n = num(v);
  return n == null ? "—" : `${n.toFixed(digits)}${unit}`;
};
const pct = (v: unknown): string => {
  const n = num(v);
  return n == null ? "—" : `${(n * 100).toFixed(1)}%`;
};

const KIND_STYLE: Record<string, string> = {
  classify: "text-sky-400 border-sky-400/40",
  target: "text-primary border-primary/40",
  predict: "text-violet-400 border-violet-400/40",
  intercept: "text-cyan-400 border-cyan-400/40",
  push: "text-emerald-400 border-emerald-400/40",
  tactic: "text-amber-400 border-amber-400/40",
  safety: "text-destructive border-destructive/40",
  battery: "text-orange-400 border-orange-400/40",
  phase: "text-muted-foreground border-border",
};

const PHASE_LABEL: Record<string, string> = {
  patrol: "PATROL",
  autonomous_intercept: "AUTONOMOUS INTERCEPT",
  target_verify: "TARGET VERIFY",
  deterrence: "DETERRENCE",
  search: "SEARCH",
};

function Row({ k, v, warn }: { k: string; v: React.ReactNode; warn?: boolean }) {
  return (
    <div className="flex justify-between gap-4">
      <span className="text-muted-foreground">{k}</span>
      <span className={warn ? "text-destructive font-bold text-right" : "text-foreground text-right"}>{v}</span>
    </div>
  );
}

function Panel({ title, icon: Icon, children }: { title: string; icon: typeof BrainCircuit; children: React.ReactNode }) {
  return (
    <Card className="bg-card/40 border-border">
      <CardHeader className="p-4 border-b border-border/50 bg-muted/20">
        <CardTitle className="text-sm uppercase tracking-widest flex items-center gap-2">
          <Icon className="w-4 h-4 text-primary" />
          {title}
        </CardTitle>
      </CardHeader>
      <CardContent className="p-4 font-mono text-xs space-y-2">{children}</CardContent>
    </Card>
  );
}

export default function AiCommandPage() {
  const { data: ai } = useGetDroneAi(undefined, { query: { queryKey: getGetDroneAiQueryKey(), refetchInterval: 1500 } });
  const { data: health } = useGetDroneHealth({ query: { queryKey: getGetDroneHealthQueryKey(), refetchInterval: 2000 } });
  const { data: model } = useGetDroneModel({ query: { queryKey: getGetDroneModelQueryKey(), refetchInterval: 15000 } });
  const wsState = useLiveConnectionState();
  const [streamed, setStreamed] = useState<AiExplanation[]>([]);

  useLiveEvent("ai", (e) => {
    setStreamed((prev) => (prev.some((p) => p.seq === e.seq && p.at === e.at) ? prev : [e, ...prev].slice(0, 200)));
  });

  const feed = useMemo(() => {
    const byKey = new Map<string, AiExplanation>();
    for (const e of [...(ai?.explanations ?? []), ...streamed]) byKey.set(`${e.seq}:${e.at}`, e);
    return [...byKey.values()].sort((a, b) => b.at - a.at || b.seq - a.seq).slice(0, 150);
  }, [ai?.explanations, streamed]);

  const brain = rec(ai?.brain);
  const target = rec(brain?.target);
  const push = rec(brain?.push);
  const tactic = rec(brain?.tactic) ?? null;
  const prediction = rec(brain?.prediction);
  const intercept = rec(brain?.intercept);
  const threats = arr(brain?.threats).map(rec).filter(Boolean) as Rec[];
  const buffers = arr(brain?.buffers).map(rec).filter(Boolean) as Rec[];
  const habituation = rec(ai?.habituation) ?? {};
  const payload = rec(ai?.payload) ?? {};

  const res = rec(health?.resilience);
  const fs = rec(health?.failsafe);
  const limits = rec(res?.limits) ?? {};
  const sensors = rec(res?.sensors) ?? {};
  const blockers = arr(res?.launch_blockers).map(String);

  const bench = rec(model?.bench);
  const hog = rec(bench?.hog);
  const conditions = rec(bench?.conditions) ?? {};
  const dataset = rec(model?.dataset);
  const training = rec(model?.training);
  const trainMetrics = rec(training?.metrics);

  const perception = ai?.perception;
  const cams = perception?.cameras ?? [];
  const alerts = perception?.alerts ?? [];

  const phase = ai?.phase ? PHASE_LABEL[ai.phase] ?? ai.phase.toUpperCase() : ai?.active ? "ENGAGED" : "STANDBY";

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h2 className="text-xl font-bold tracking-tight uppercase border-b-2 border-primary pb-1 inline-block">
          AI Command Center
        </h2>
        <div className="flex items-center gap-3 font-mono text-xs">
          <span className={ai?.engineReachable ? "text-primary" : "text-destructive"}>
            ENGINE {ai?.engineReachable ? "ONLINE" : "OFFLINE"}
          </span>
          <span className={wsState === "open" ? "text-primary" : "text-amber-400"}>LIVE {wsState.toUpperCase()}</span>
          <span className={`px-2 py-1 border ${ai?.active ? "border-secondary text-secondary" : "border-border text-muted-foreground"}`}>
            {phase}
          </span>
        </div>
      </div>

      {!ai?.enabled && ai?.engineReachable && (
        <div className="p-3 border border-amber-400/50 bg-amber-400/10 font-mono text-xs text-amber-400">
          Autonomy is off in the engine config (autonomy.enabled: false). Confirmed hogs get a verify mission, not an autonomous pursuit.
        </div>
      )}

      <div className="grid grid-cols-1 xl:grid-cols-3 gap-6">
        <div className="xl:col-span-2 space-y-6">
          <div className="grid grid-cols-1 md:grid-cols-2 gap-6">
            <Panel title="Engagement" icon={Target}>
              {target ? (
                <>
                  <Row k="Target group" v={`#${target.id} · ${target.size} animal(s)`} />
                  <Row k="Adults / piglets" v={`${target.adults ?? "—"} / ${target.piglets ?? "—"}`} />
                  <Row k="Confidence" v={pct(target.confidence)} />
                  <Row k="Thermal confirmed" v={target.thermal ? "YES" : "NO"} />
                  <Row k="Speed / heading" v={`${fmt(target.speed_ms, 1, " m/s")} · ${fmt(target.heading_deg, 0, "°")}`} />
                  <Row k="Cohesion" v={fmt(target.cohesion, 2)} />
                  <Row k="Push direction" v={fmt(push?.bearing_deg, 0, "°")} />
                  {arr(push?.reasons).length > 0 && (
                    <div className="text-muted-foreground">{arr(push?.reasons).map(String).join(" · ")}</div>
                  )}
                  <Row k="Intercept lead" v={intercept?.lead_m != null ? `${fmt(intercept.lead_m, 0, " m")} in ${fmt(intercept.t_s, 0, " s")}` : "—"} />
                  <Row k="Battery budget" v={fmt(brain?.engage_budget_s, 0, " s")} warn={(num(brain?.engage_budget_s) ?? 999) < 90} />
                </>
              ) : (
                <div className="text-muted-foreground">No engagement. The brain wakes up when a confirmed hog launches the drone.</div>
              )}
            </Panel>

            <Panel title="Deterrence (anti-habituation)" icon={BrainCircuit}>
              <Row k="Current tactic" v={str(tactic?.tactic) ?? "—"} />
              {str(tactic?.text) && <div className="text-muted-foreground">{str(tactic?.text)}</div>}
              <Row k="Herd reacted" v={tactic?.responded == null ? "—" : tactic.responded ? "YES" : "NOT YET"} />
              <Row k="Switches" v={String(tactic?.switches ?? 0)} />
              <Row k="Payload" v={payload.fitted ? `light ${payload.light} · sound ${payload.sound}` : "none fitted (flight tactics only)"} />
              <div className="pt-2 space-y-1">
                {Object.entries(habituation).map(([name, v]) => {
                  const r = rec(v);
                  const eff = num(r?.effectiveness) ?? 0.5;
                  return (
                    <div key={name}>
                      <div className="flex justify-between">
                        <span>{name}</span>
                        <span className="text-muted-foreground">{(eff * 100).toFixed(0)}% · {fmt(r?.trials, 1)} tries</span>
                      </div>
                      <div className="h-1 bg-muted">
                        <div className="h-1 bg-primary" style={{ width: `${Math.round(eff * 100)}%` }} />
                      </div>
                    </div>
                  );
                })}
              </div>
            </Panel>
          </div>

          <div className="grid grid-cols-1 md:grid-cols-2 gap-6">
            <Panel title="Live detections" icon={Camera}>
              {cams.length === 0 && (
                <div className="text-muted-foreground">
                  No cameras in this engine. Run <span className="text-foreground">python -m agrishield</span> for live camera detections.
                </div>
              )}
              {cams.map((c) => {
                const down = !c.connected || c.stale;
                const state = !c.connected
                  ? "OFFLINE"
                  : c.frozenS >= 3
                    ? `FROZEN ${c.frozenS.toFixed(0)} s`
                    : c.stale
                      ? `STALE ${fmt(c.frameAgeS, 1, " s")}`
                      : c.standby
                        ? "STANDBY"
                        : `${c.fps.toFixed(0)} fps · AI ${c.analysisFps.toFixed(1)}/s`;
                return (
                  <div key={c.name} className={`border p-2 space-y-1 ${down ? "border-destructive/50" : "border-border/50"}`}>
                    <Row k={`${c.name} (${c.kind} · ${c.backend})`} v={state} warn={down || c.frozenS >= 3} />
                    {c.error && <div className="text-amber-400 break-words">{c.error}</div>}
                    {(c.reconnects > 0 || c.freezes > 0) && (
                      <div className="text-muted-foreground">reconnects {c.reconnects} · frozen-stream restarts {c.freezes}</div>
                    )}
                    {c.detections.length === 0 ? (
                      <div className="text-muted-foreground">nothing detected{c.scene ? ` · scene ${c.scene}` : ""}</div>
                    ) : (
                      c.detections.map((d, i) => (
                        <div key={`${d.trackId ?? i}`} className="flex items-center gap-2">
                          <span className={d.dispatch ? "text-secondary font-bold" : "text-foreground"}>{d.name}</span>
                          {d.trackId != null && <span className="text-muted-foreground">#{d.trackId}</span>}
                          <div className="flex-1 h-1 bg-muted">
                            <div className={`h-1 ${d.confidence >= 0.5 ? "bg-primary" : "bg-amber-400"}`} style={{ width: `${Math.round(d.confidence * 100)}%` }} />
                          </div>
                          <span className="shrink-0">{(d.confidence * 100).toFixed(0)}%</span>
                        </div>
                      ))
                    )}
                    {c.detectionsTotal > c.detections.length && (
                      <div className="text-muted-foreground">+ {c.detectionsTotal - c.detections.length} less confident</div>
                    )}
                    {c.ignored.length > 0 && (
                      <div className="text-muted-foreground">
                        ignored: {c.ignored.map((d) => `${d.label} ${(d.confidence * 100).toFixed(0)}% (${d.reason ?? "—"})`).join(" · ")}
                      </div>
                    )}
                  </div>
                );
              })}
            </Panel>

            <Panel title="Alerts" icon={Bell}>
              {alerts.length === 0 ? (
                <div className="text-muted-foreground">No alerts yet.</div>
              ) : (
                <div className="max-h-[360px] overflow-auto space-y-2">
                  {alerts.map((a) => (
                    <div key={a.id} className="flex gap-2 items-start border-b border-border/40 pb-2">
                      {a.snapshot ? (
                        <a href={`/api/drone/snapshots/${a.snapshot}`} target="_blank" rel="noreferrer" className="shrink-0">
                          <img src={`/api/drone/snapshots/${a.snapshot}`} alt={a.kind} className="w-20 h-14 object-cover border border-border" loading="lazy" />
                        </a>
                      ) : (
                        <div className="w-20 h-14 shrink-0 border border-border/40" />
                      )}
                      <div className="flex-1 min-w-0">
                        <div className="flex justify-between gap-2">
                          <span className="uppercase text-[10px] px-1 border border-border">{a.kind}</span>
                          <span className="text-muted-foreground">{new Date(a.time * 1000).toLocaleTimeString()}</span>
                        </div>
                        <div className="break-words whitespace-pre-line" dir="auto">{a.message}</div>
                        <div className="text-muted-foreground">
                          {[a.camera, a.name ?? a.label, a.confidence != null ? `${(a.confidence * 100).toFixed(0)}%` : null].filter(Boolean).join(" · ")}
                        </div>
                      </div>
                    </div>
                  ))}
                </div>
              )}
            </Panel>
          </div>

          <Panel title="Live AI reasoning" icon={Radio}>
            <div className="max-h-[420px] overflow-auto divide-y divide-border/40">
              {feed.length === 0 ? (
                <div className="text-muted-foreground py-4 text-center">No decisions yet.</div>
              ) : (
                feed.map((e) => (
                  <div key={`${e.seq}:${e.at}`} className="py-2 flex gap-3 items-start">
                    <span className="text-muted-foreground shrink-0">{new Date(e.at * 1000).toLocaleTimeString()}</span>
                    <span className={`shrink-0 px-1 border uppercase text-[10px] ${KIND_STYLE[e.kind] ?? "border-border"}`}>{e.kind}</span>
                    <span className="flex-1 break-words">{e.text}</span>
                    {e.confidence != null && <span className="text-muted-foreground shrink-0">{(e.confidence * 100).toFixed(0)}%</span>}
                  </div>
                ))
              )}
            </div>
          </Panel>

          <div className="grid grid-cols-1 md:grid-cols-2 gap-6">
            <Panel title="Threat ranking" icon={Target}>
              {threats.length === 0 ? (
                <div className="text-muted-foreground">No tracked groups.</div>
              ) : (
                threats.map((t) => (
                  <div key={String(t.sounder_id)} className={`border p-2 ${t.sounder_id === target?.id ? "border-primary" : "border-border/50"}`}>
                    <Row k={`Group #${t.sounder_id}`} v={`score ${fmt(t.score, 1)}`} />
                    <div className="text-muted-foreground">{arr(t.reasons).map(String).join(" · ")}</div>
                  </div>
                ))
              )}
            </Panel>
            <Panel title="Protection & prediction" icon={ShieldAlert}>
              <Row k="Protected animals / people" v={String(buffers.length)} warn={buffers.length > 0} />
              {buffers.map((b, i) => (
                <div key={i} className="text-muted-foreground">
                  {String(b.what)} · {fmt(b.radius_m, 0, " m")} buffer at {fmt(b.lat, 5)}, {fmt(b.lon, 5)}
                </div>
              ))}
              <Row k="Escape model" v={str(prediction?.model) ?? "—"} />
              {prediction?.cover != null && (
                <Row k="Expected cover" v={`${String(prediction.cover_kind)} '${String(prediction.cover)}'${prediction.cover_inside_farm ? " (inside farm)" : ""}`} warn={Boolean(prediction.cover_inside_farm)} />
              )}
              <Row k="Path crosses crops" v={prediction ? (prediction.into_crops ? "YES" : "NO") : "—"} warn={Boolean(prediction?.into_crops)} />
              <Row k="Terrain features mapped" v={String(ai?.terrainFeatures ?? 0)} />
            </Panel>
          </div>
        </div>

        <div className="space-y-6">
          <Panel title="Link, wind & failsafe" icon={Wind}>
            <Row k="Link" v={String(res?.link_state ?? "—").toUpperCase()} warn={["flapping", "degraded", "lost"].includes(String(res?.link_state))} />
            <Row k="Packet loss (20 s)" v={fmt(res?.loss_pct_recent, 1, "%")} />
            <Row k="Wind / gust" v={`${fmt(res?.wind_mean_ms, 1)} / ${fmt(res?.wind_gust_ms, 1)} m/s`} warn={(num(res?.wind_gust_ms) ?? 0) >= (num(limits.gust_abort_ms) ?? 99)} />
            <Row k="Limits" v={`launch ${fmt(limits.wind_launch_max_ms, 0)} · RTL ${fmt(limits.wind_abort_ms, 0)} / gust ${fmt(limits.gust_abort_ms, 0)} m/s`} />
            <Row k="Return margin" v={res?.wind_margin != null ? `+${fmt((num(res.wind_margin) ?? 0) * 100, 0)}%` : "—"} />
            <Row k="Battery temp" v={fmt(res?.battery_temp_c, 0, " °C")} warn={(num(res?.battery_temp_c) ?? 0) >= (num(limits.battery_hot_c) ?? 999)} />
            <Row k="Return needs" v={fmt(fs?.return_need_pct, 0, "%")} />
            <Row k="Drain" v={fmt(fs?.drain_pct_per_min, 1, " %/min")} />
            <Row k="Pilot override" v={fs?.pilot_override ? "PILOT HAS CONTROL" : "no"} warn={Boolean(fs?.pilot_override)} />
            {blockers.length > 0 && (
              <div className="p-2 border border-destructive/50 text-destructive">No autonomous launch: {blockers.join("، ")}</div>
            )}
            <div className="pt-2 text-[10px] uppercase text-muted-foreground">Cameras</div>
            {Object.entries(sensors).length === 0 && <div className="text-muted-foreground">No camera status.</div>}
            {Object.entries(sensors).map(([name, v]) => {
              const s = rec(v) ?? {};
              return (
                <Row key={name} k={`${name} (${String(s.kind)})`} v={s.stale ? `STALE ${fmt(s.frame_age_s, 1, " s")}` : `${fmt(s.fps, 0)} fps`} warn={Boolean(s.stale)} />
              );
            })}
            <div className="pt-2 text-[10px] uppercase text-muted-foreground">Recent failsafe events</div>
            {(health?.events ?? []).slice(0, 6).map((e, i) => {
              const r = rec(e) ?? {};
              return (
                <div key={i} className={r.action !== "none" ? "text-destructive" : "text-muted-foreground"}>
                  {String(r.kind)} → {String(r.action)}: {String(r.reason)}
                </div>
              );
            })}
          </Panel>

          <Panel title="Model & dataset" icon={Database}>
            <Row k="Live model" v={model?.liveModel ?? "—"} />
            <Row k="Farm frames collected" v={String(model?.farmDatasetImages ?? 0)} />
            <div className="pt-1 text-[10px] uppercase text-muted-foreground">Dataset</div>
            {dataset ? (
              <>
                <Row k="Images" v={String(dataset.images ?? "—")} />
                <div className="text-muted-foreground break-words">
                  boxes: {Object.entries(rec(dataset.class_counts) ?? {}).map(([k, v]) => `${k} ${v}`).join(" · ") || "—"}
                </div>
                {arr(dataset.notes).map((n, i) => <div key={i} className="text-amber-400">{String(n)}</div>)}
              </>
            ) : (
              <div className="text-muted-foreground">Not built yet: tools/prepare_hog_dataset.py</div>
            )}
            <div className="pt-1 text-[10px] uppercase text-muted-foreground">Training</div>
            {training ? (
              <>
                <Row k="State" v={String(training.state ?? "—").toUpperCase()} warn={training.state === "failed"} />
                <Row k="Model" v={String(training.model ?? "—")} />
                {trainMetrics && <Row k="mAP50 / P / R" v={`${fmt(trainMetrics.map50, 3)} / ${fmt(trainMetrics.precision, 3)} / ${fmt(trainMetrics.recall, 3)}`} />}
                {training.error != null && <div className="text-destructive break-words">{String(training.error)}</div>}
              </>
            ) : (
              <div className="text-muted-foreground">No run yet: tools/train_hog_detector.py on the GPU laptop</div>
            )}
            <div className="pt-1 text-[10px] uppercase text-muted-foreground">Benchmark</div>
            {bench ? (
              <>
                <Row k="Model" v={String(bench.model ?? "—")} />
                <Row k="Hog precision / recall" v={`${pct(hog?.precision)} / ${pct(hog?.recall)}`} />
                <Row k="False alarms (hog-free images)" v={pct(bench.false_alarm_rate)} warn={(num(bench.false_alarm_rate) ?? 0) > 0.05} />
                <Row k="Livestock called hog" v={String(bench.livestock_as_hog ?? "—")} warn={(num(bench.livestock_as_hog) ?? 0) > 0} />
                {Object.entries(conditions).map(([cond, v]) => {
                  const c = rec(v) ?? {};
                  const h = rec(c.hog) ?? {};
                  return <Row key={cond} k={cond} v={`P ${pct(h.precision)} · R ${pct(h.recall)} · FA ${pct(c.false_alarm_rate)}`} />;
                })}
              </>
            ) : (
              <div className="text-muted-foreground">Not measured yet: tools/bench_detection.py --labelled</div>
            )}
          </Panel>
        </div>
      </div>
    </div>
  );
}
