"""Texas feral hog behaviour model for the tactical brain (pure logic, no I/O).

What this module knows, and where it comes from (full citations in
agrishield/knowledge/kb, ids in brackets):

  * Sounders are family groups of related females and their young, 2-20
    animals in Texas, up to 40-50 in drought [b6149, tamu-ecology]; boars are
    usually alone [tamu-ecology]. Sows lead and protect their litters
    [mayer-behavior]. We cannot recognise an individual sow from the air, so
    the "lead" is the front-most adult-sized animal along the direction of
    travel: a proxy, not an identification.
  * Hogs rest in dense cover and prefer riparian (creek) and bottomland
    habitat; they need water, shade and *escape cover* [b6149, mayer-behavior].
    So when pushed they are expected to run to the nearest dense cover or
    creek bed: the push should point at cover OUTSIDE the farm, never at brush
    inside it (knowledge: habitat).
  * Hogs reach 20-30 mph over open ground and jump about 3 ft barriers
    [mayer-behavior]; a sighting implying more than ~13.5 m/s is a wrong track.
  * Animals habituate quickly to frightening devices; random stimuli and sight
    plus sound combinations delay it (Gilsdorf, Hygnstrom & VerCauteren 2002,
    Integrated Pest Management Reviews 7:29-45). USDA APHIS states frightening
    devices are ineffective against wild pigs over time [aphis-managing]: the
    drone buys the crop time; removal (traps) is the lasting fix.

Everything else (flee speed, buffer distances, response thresholds) is a
GUESS in TexasConfig, to tune against real field telemetry.

Coordinates: every function works in a LocalFrame (x east, y north, metres);
bearings are compass degrees (0 = north, 90 = east), like fleet/geometry.py.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from ..fleet.geometry import LocalFrame, bearing, contains, dist, offset, ray_exit
from .config import TexasConfig

XY = tuple[float, float]

# Label vocabularies: the engine's watch labels and the dataset classes
# (tools/prepare_hog_dataset.py) both map here.
HOG_LABELS = {"wild boar", "feral_hog", "feral hog", "hog", "wild pig", "boar", "piglet_sounder", "pig"}
LIVESTOCK_LABELS = {"cattle", "cow", "horse", "cattle_livestock", "goat", "sheep", "donkey", "livestock"}
DOG_LABELS = {"dog", "dog_predator", "coyote"}
HUMAN_LABELS = {"person", "human", "people", "car", "vehicle"}

POLYGON_KINDS = {"brush", "water", "crop", "building"}
LINE_KINDS = {"creek", "fence", "road"}
COVER_KINDS = {"brush", "creek"}


def kind_of(label: str) -> str:
    """hog | livestock | dog | human | other"""
    lab = label.lower().strip()
    if lab in HOG_LABELS:
        return "hog"
    if lab in LIVESTOCK_LABELS:
        return "livestock"
    if lab in DOG_LABELS:
        return "dog"
    if lab in HUMAN_LABELS:
        return "human"
    return "other"


@dataclass
class Sighting:
    """One located detection, as the perception side reports it."""
    label: str
    lat: float
    lon: float
    t: float                    # mission-time seconds
    confidence: float = 0.0
    source: str = ""
    size_m: float | None = None # body length / height on the ground, when the camera can size it
    thermal: bool | None = None # True: thermal saw a warm body there
    group: int | None = None    # how many animals the camera counted in this group


# ── Terrain ───────────────────────────────────────────────────────────────────


@dataclass
class Feature:
    kind: str
    pts: list[XY]
    name: str = ""
    value: float = 1.0
    hog_proof: bool = False

    @property
    def polygon(self) -> bool:
        return self.kind in POLYGON_KINDS and len(self.pts) >= 3

    def distance(self, p: XY) -> float:
        if self.polygon and contains(self.pts, p):
            return 0.0
        pts = self.pts + ([self.pts[0]] if self.polygon else [])
        if len(pts) == 1:
            return dist(p, pts[0])
        return min(_seg_dist(p, a, b) for a, b in zip(pts, pts[1:]))

    def nearest(self, p: XY) -> XY:
        pts = self.pts + ([self.pts[0]] if self.polygon else [])
        if len(pts) == 1:
            return pts[0]
        best = min(((_closest(p, a, b)) for a, b in zip(pts, pts[1:])), key=lambda q: dist(p, q))
        return best


def _closest(p: XY, a: XY, b: XY) -> XY:
    dx, dy = b[0] - a[0], b[1] - a[1]
    L2 = dx * dx + dy * dy
    if L2 == 0:
        return a
    t = max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / L2))
    return a[0] + t * dx, a[1] + t * dy


def _seg_dist(p: XY, a: XY, b: XY) -> float:
    return dist(p, _closest(p, a, b))


def _segments_cross(a: XY, b: XY, c: XY, d: XY) -> bool:
    def orient(p, q, r):
        return (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])
    o1, o2, o3, o4 = orient(a, b, c), orient(a, b, d), orient(c, d, a), orient(c, d, b)
    return (o1 * o2 < 0) and (o3 * o4 < 0)


class Terrain:
    """The farm's features in the local frame."""

    def __init__(self, frame: LocalFrame, items: list[dict], boundary_xy: list[XY]):
        self.frame = frame
        self.boundary = boundary_xy
        self.features: list[Feature] = []
        for it in items or []:
            kind = str(it.get("kind", "")).lower()
            pts = [frame.to_xy(float(a), float(b)) for a, b in it.get("points", [])]
            if kind not in POLYGON_KINDS | LINE_KINDS or not pts:
                continue
            self.features.append(Feature(kind, pts, str(it.get("name", kind)), float(it.get("value", 1.0)),
                                         bool(it.get("hog_proof", False))))

    def of(self, *kinds: str) -> list[Feature]:
        return [f for f in self.features if f.kind in kinds]

    def inside_farm(self, p: XY) -> bool:
        return contains(self.boundary, p) if len(self.boundary) >= 3 else True

    def nearest_cover(self, p: XY, within_m: float, *, outside_only: bool = False) -> tuple[Feature, XY] | None:
        best: tuple[float, Feature, XY] | None = None
        for f in self.of(*COVER_KINDS):
            q = f.nearest(p) if not (f.polygon and contains(f.pts, p)) else p
            if outside_only and self.inside_farm(q):
                # A creek / brush belt that leaves the farm: take its first point outside.
                outs = [v for v in f.pts if not self.inside_farm(v)]
                if not outs:
                    continue
                q = min(outs, key=lambda v: dist(p, v))
            d = dist(p, q)
            if d <= within_m and (best is None or d < best[0]):
                best = (d, f, q)
        return None if best is None else (best[1], best[2])


# ── Sounder tracking ──────────────────────────────────────────────────────────


@dataclass
class Sounder:
    id: int
    members: list[Sighting] = field(default_factory=list)         # latest frame's animals
    track: list[tuple[float, float, float]] = field(default_factory=list)   # (t, x, y) centroids
    first_seen: float = 0.0
    last_seen: float = 0.0
    best_conf: float = 0.0
    thermal: bool = False
    counted: int = 0           # largest group count reported by a camera
    # When each piece of evidence was last refreshed (item 6: evidence expires).
    best_conf_at: float = 0.0
    thermal_at: float = 0.0
    counted_at: float = 0.0

    @property
    def pos(self) -> XY:
        return (self.track[-1][1], self.track[-1][2]) if self.track else (0.0, 0.0)

    @property
    def size(self) -> int:
        return max(len(self.members), self.counted, 1)


@dataclass
class Motion:
    vx: float = 0.0
    vy: float = 0.0
    speed_ms: float = 0.0
    heading_deg: float | None = None
    cohesion: float = 1.0      # 1 = tight group, 0 = scattered
    lead: XY | None = None     # front-most adult-sized member (proxy for the lead sow)
    piglets: int = 0
    adults: int = 0


def fit_motion(track: list[tuple[float, float, float]], window_s: float, min_span_s: float = 3.0
               ) -> tuple[float, float]:
    """Least-squares velocity (m/s) over the last window_s of centroid positions.
    Needs 3+ positions spanning min_span_s: two noisy fixes a second apart
    would otherwise invent a heading."""
    if len(track) < 3 or track[-1][0] - track[0][0] < min_span_s:
        return 0.0, 0.0
    t_end = track[-1][0]
    pts = [p for p in track if t_end - p[0] <= window_s] or track[-2:]
    if len(pts) < 2:
        pts = track[-2:]
    n = len(pts)
    mt = sum(p[0] for p in pts) / n
    var = sum((p[0] - mt) ** 2 for p in pts)
    if var < 1e-6:
        return 0.0, 0.0
    vx = sum((p[0] - mt) * p[1] for p in pts) / var
    vy = sum((p[0] - mt) * p[2] for p in pts) / var
    return vx, vy


class SounderTracker:
    """Groups located hog sightings into sounders and follows each one."""

    def __init__(self, cfg: TexasConfig, frame: LocalFrame):
        self.cfg = cfg
        self.frame = frame
        self.sounders: dict[int, Sounder] = {}
        self._next = 1

    def update(self, hogs: list[Sighting], now: float) -> list[Sounder]:
        """One batch of hog sightings (one camera frame, or one update). Returns the sounders touched."""
        if not hogs:
            return []
        pts = [(s, self.frame.to_xy(s.lat, s.lon)) for s in hogs]
        clusters: list[list[tuple[Sighting, XY]]] = []
        for s, p in pts:   # simple single-link clustering, groups are small
            for c in clusters:
                if any(dist(p, q) <= self.cfg.cluster_radius_m for _, q in c):
                    c.append((s, p))
                    break
            else:
                clusters.append([(s, p)])
        touched = []
        for c in clusters:
            cx = sum(p[0] for _, p in c) / len(c)
            cy = sum(p[1] for _, p in c) / len(c)
            t = max(s.t for s, _ in c)
            snd = self._match((cx, cy), t)
            if snd is None:
                snd = Sounder(self._next, first_seen=t)
                self.sounders[snd.id] = snd
                self._next += 1
            snd.members = [s for s, _ in c]
            if snd.track and t <= snd.track[-1][0]:
                snd.track[-1] = (snd.track[-1][0], (snd.track[-1][1] + cx) / 2, (snd.track[-1][2] + cy) / 2)
            else:
                snd.track.append((t, cx, cy))
            del snd.track[:-60]
            snd.last_seen = t
            self._refresh_evidence(snd, [s for s, _ in c], t)
            touched.append(snd)
        return touched

    def _refresh_evidence(self, snd: Sounder, seen: list[Sighting], t: float) -> None:
        ttl = self.cfg.evidence_ttl_s
        if t - snd.best_conf_at > ttl:
            snd.best_conf = 0.0
        if t - snd.thermal_at > ttl:
            snd.thermal = False
        if t - snd.counted_at > ttl:
            snd.counted = 0
        conf = max(s.confidence for s in seen)
        if conf >= snd.best_conf:
            snd.best_conf, snd.best_conf_at = conf, t
        if any(s.thermal for s in seen):
            snd.thermal, snd.thermal_at = True, t
        group = max(s.group or 0 for s in seen)
        if group and group >= snd.counted:
            snd.counted, snd.counted_at = group, t

    def track_point(self, snd: Sounder, xy: XY, t: float, confidence: float) -> None:
        """A single-point position fix of a known group: moves its track, keeps
        its members (the last full scene), refreshes nothing but confidence."""
        if snd.track and t <= snd.track[-1][0]:
            snd.track[-1] = (snd.track[-1][0], xy[0], xy[1])
        else:
            snd.track.append((t, xy[0], xy[1]))
        del snd.track[:-60]
        snd.last_seen = max(snd.last_seen, t)
        if t - snd.best_conf_at > self.cfg.evidence_ttl_s or confidence >= snd.best_conf:
            snd.best_conf, snd.best_conf_at = confidence, t

    def _match(self, p: XY, t: float) -> Sounder | None:
        best, best_d = None, float("inf")
        for s in self.sounders.values():
            if t - s.last_seen > self.cfg.max_match_gap_s:
                continue           # stale group: a new sighting is a new group, not its continuation
            dt = max(t - s.last_seen, 0.5)
            reach = self.cfg.cluster_radius_m + self.cfg.max_speed_ms * dt
            d = dist(p, s.pos)
            if d <= reach and d < best_d:
                best, best_d = s, d
        return best

    def prune(self, now: float, max_age_s: float) -> None:
        for sid in [k for k, s in self.sounders.items() if now - s.last_seen > max_age_s]:
            del self.sounders[sid]

    def motion(self, s: Sounder) -> Motion:
        vx, vy = fit_motion(s.track, self.cfg.track_window_s)
        sp = math.hypot(vx, vy)
        heading = (math.degrees(math.atan2(vx, vy)) + 360.0) % 360.0 if sp > 0.15 else None
        pts = [self.frame.to_xy(m.lat, m.lon) for m in s.members]
        c = s.pos
        rms = math.sqrt(sum(dist(p, c) ** 2 for p in pts) / len(pts)) if pts else 0.0
        cohesion = max(0.0, 1.0 - rms / max(self.cfg.cohesion_scale_m, 1.0))
        sizes = [m.size_m for m in s.members if m.size_m]
        big = max(sizes) if sizes else None
        adults = [(m, p) for m, p in zip(s.members, pts)
                  if big is None or not m.size_m or m.size_m >= self.cfg.piglet_rel_size * big]
        piglets = len(s.members) - len(adults)
        lead = None
        if adults:
            if heading is not None:
                ux, uy = math.sin(math.radians(heading)), math.cos(math.radians(heading))
                lead = max((p for _, p in adults), key=lambda p: (p[0] - c[0]) * ux + (p[1] - c[1]) * uy)
            elif len(adults) == 1:
                lead = adults[0][1]
        return Motion(vx, vy, sp, heading, round(cohesion, 2), lead, piglets, len(adults))


# ── Prediction and interception ───────────────────────────────────────────────


def predict_escape(pos: XY, motion: Motion, drone: XY | None, terrain: Terrain, cfg: TexasConfig,
                   *, disturbed: bool, step_s: float = 5.0) -> tuple[list[XY], dict]:
    """Where the group will be over the next horizon_s.

    Undisturbed: keep the fitted velocity. Disturbed (drone close): run away
    from the drone, bending toward the nearest escape cover (brush / creek bed).
    Returns (path, why).
    """
    why: dict = {"model": "constant_velocity"}
    if not disturbed or drone is None:
        path = [(pos[0] + motion.vx * t, pos[1] + motion.vy * t)
                for t in _frange(step_s, cfg.horizon_s, step_s)]
        return path, why
    away = bearing(drone, pos) if dist(drone, pos) > 1.0 else (motion.heading_deg or 0.0)
    head = away
    cover = terrain.nearest_cover(pos, cfg.cover_search_m)
    if cover is not None:
        to_cover = bearing(pos, cover[1]) if dist(pos, cover[1]) > 1.0 else away
        # Bend toward cover, but never toward the drone (they will not run past it).
        diff = (to_cover - away + 540.0) % 360.0 - 180.0
        if abs(diff) <= 120.0:
            head = (away + cfg.cover_pull * diff) % 360.0
        why = {"model": "flee_to_cover", "cover": cover[0].name, "cover_kind": cover[0].kind,
               "cover_inside_farm": terrain.inside_farm(cover[1])}
    else:
        why = {"model": "flee_from_drone"}
    speed = max(cfg.flee_speed_ms, motion.speed_ms)
    path = [offset(pos, head, speed * t) for t in _frange(step_s, cfg.horizon_s, step_s)]
    why["heading_deg"] = round(head, 1)
    return path, why


def _frange(a: float, b: float, step: float):
    t = a
    while t <= b + 1e-9:
        yield t
        t += step


def intercept_time(drone: XY, speed_ms: float, target: XY, vel: XY) -> float | None:
    """Earliest t with |target + vel*t - drone| = speed*t (constant velocity), or None."""
    rx, ry = target[0] - drone[0], target[1] - drone[1]
    a = vel[0] ** 2 + vel[1] ** 2 - speed_ms ** 2
    b = 2 * (rx * vel[0] + ry * vel[1])
    c = rx * rx + ry * ry
    if abs(a) < 1e-9:
        return None if abs(b) < 1e-9 else (t if (t := -c / b) > 0 else None)
    disc = b * b - 4 * a * c
    if disc < 0:
        return None
    r = math.sqrt(disc)
    ts = [t for t in ((-b - r) / (2 * a), (-b + r) / (2 * a)) if t > 0]
    return min(ts) if ts else None


# ── Push direction (where to drive the herd) ─────────────────────────────────


@dataclass
class PushChoice:
    bearing_deg: float
    exit_xy: XY | None
    score: float
    reasons: list[str]


def choose_push(herd: XY, base_deg: float, terrain: Terrain, protected: list[list[XY]],
                buffers: list[tuple[XY, float, str]], max_dev_deg: float) -> PushChoice:
    """Score push directions around the geometric one (fleet/herding.push_bearing).

    With no terrain, livestock or buffers the base direction wins unchanged.
    Penalties: crops crossed, water inside the farm on the way (they stop to
    drink / wallow), a hog-proof fence across the path (they turn along it and
    scatter), protected animals near the path. Bonus: dense cover or a creek
    bed just outside the boundary along the push (they go there willingly).
    """
    has_terrain = bool(terrain.features) or bool(buffers)
    cands = [base_deg] if not has_terrain else \
        [(base_deg + d) % 360.0 for d in range(-int(max_dev_deg), int(max_dev_deg) + 1, 10)]
    best: PushChoice | None = None
    outside_cover = [f for f in terrain.of(*COVER_KINDS)]
    for b in cands:
        exit_pt = ray_exit(terrain.boundary, herd, b) if len(terrain.boundary) >= 3 and terrain.inside_farm(herd) else None
        end = exit_pt or offset(herd, b, 300.0)
        L = dist(herd, end)
        score = -L / 100.0 - 0.02 * abs((b - base_deg + 540.0) % 360.0 - 180.0) / 10.0
        reasons: list[str] = []
        # A zone the herd is already standing in has to be crossed to get out: no penalty.
        for zone in protected:
            if not contains(zone, herd) and _path_hits(zone, herd, end):
                score -= 50.0
                reasons.append("warning: crosses protected crops")
        for f in terrain.of("crop"):
            if not contains(f.pts, herd) and _path_hits(f.pts, herd, end):
                score -= 20.0 * f.value
                reasons.append(f"warning: crosses crop '{f.name}'")
        for f in terrain.of("water"):
            if f.polygon and _path_hits(f.pts, herd, end) and terrain.inside_farm(f.pts[0]):
                score -= 8.0
                reasons.append(f"warning: passes water '{f.name}' inside the farm")
        for f in terrain.of("fence"):
            if f.hog_proof and any(_segments_cross(herd, end, a, c) for a, c in zip(f.pts, f.pts[1:])):
                score -= 15.0
                reasons.append(f"warning: hog-proof fence '{f.name}' in the way")
        for (p, r, what) in buffers:
            if _seg_dist(p, herd, end) < r * 1.5:
                score -= 25.0
                reasons.append(f"warning: {what} near the path")
        far = offset(end, b, 80.0)
        for f in outside_cover:
            if f.distance(far) <= 60.0 and not terrain.inside_farm(far):
                score += 6.0
                reasons.append(f"leads to {f.kind} '{f.name}' outside the farm")
                break
        if best is None or score > best.score:
            best = PushChoice(b, exit_pt, score, reasons)
    assert best is not None
    return best


def _path_hits(zone: list[XY], a: XY, b: XY, samples: int = 24) -> bool:
    if len(zone) < 3:
        return False
    return any(contains(zone, (a[0] + (b[0] - a[0]) * i / samples, a[1] + (b[1] - a[1]) * i / samples))
               for i in range(1, samples + 1))


# ── Threat ranking ────────────────────────────────────────────────────────────


@dataclass
class Threat:
    sounder_id: int
    score: float
    size: int
    distance_to_crops_m: float | None
    distance_to_fence_m: float | None
    heading_to_crops: bool
    reasons: list[str]


def rank(sounders: list[Sounder], motions: dict[int, Motion], terrain: Terrain,
         protected: list[list[XY]]) -> list[Threat]:
    """Large groups close to valuable crops / fences, moving toward them, first."""
    crops = [(z, 1.0, "crops") for z in protected] + [(f.pts, f.value, f.name) for f in terrain.of("crop")]
    out = []
    for s in sounders:
        p = s.pos
        m = motions.get(s.id, Motion())
        size_f = 1.0 + math.log1p(s.size)
        dcrop, value, hit = None, 1.0, ""
        for z, v, name in crops:
            d = 0.0 if contains(z, p) else min(_seg_dist(p, a, b) for a, b in zip(z, z[1:] + z[:1]))
            if dcrop is None or d < dcrop:
                dcrop, value, hit = d, v, name
        prox = 1.0 / (1.0 + (dcrop if dcrop is not None else 400.0) / 100.0)
        toward = False
        if m.heading_deg is not None and dcrop is not None and dcrop > 0:
            zone = next(z for z, _, n in crops if n == hit)
            cx = sum(q[0] for q in zone) / len(zone)
            cy = sum(q[1] for q in zone) / len(zone)
            diff = abs((bearing(p, (cx, cy)) - m.heading_deg + 540.0) % 360.0 - 180.0)
            toward = diff < 60.0
        dfence = None
        if len(terrain.boundary) >= 3:
            b = terrain.boundary
            dfence = min(_seg_dist(p, a, c) for a, c in zip(b, b[1:] + b[:1]))
        score = size_f * (1.0 + 3.0 * prox * value) * (1.5 if toward else 1.0) * max(s.best_conf, 0.3)
        reasons = [f"{s.size} animal(s)"]
        if dcrop is not None:
            reasons.append(f"{dcrop:.0f} m from {hit}")
        if toward:
            reasons.append("moving toward the crops")
        if s.thermal:
            reasons.append("thermal confirmed")
        out.append(Threat(s.id, round(score, 3), s.size, None if dcrop is None else round(dcrop, 1),
                          None if dfence is None else round(dfence, 1), toward, reasons))
    return sorted(out, key=lambda t: -t.score)


# ── Classification explanation ────────────────────────────────────────────────


def explain_classification(s: Sighting, *, gate: float) -> tuple[str, float, list[str]]:
    """Why this sighting is treated as a hog sounder / livestock / person.
    Returns (verdict, confidence, reasons). Only uses evidence the engine has."""
    k = kind_of(s.label)
    reasons = [f"detector label '{s.label}' at {s.confidence:.2f}"]
    conf = s.confidence
    if s.thermal:
        reasons.append("thermal camera saw a warm body at the same spot")
        conf = max(conf, gate)
    if k == "hog":
        if s.group and s.group >= 2:
            reasons.append(f"group of {s.group}: consistent with a sounder (2-20 animals in Texas, B-6149)")
        elif s.group == 1:
            reasons.append("single animal: often a boar, which may not return to the same spot (TAMU)")
        if conf < gate:
            reasons.append(f"below the engage gate {gate:.2f}: watch / thermal check before acting")
        verdict = "hog_sounder" if (s.group or 1) >= 2 else "hog"
    elif k == "livestock":
        reasons.append("livestock: protected, never chased; buffer kept around it")
        verdict = "livestock"
    elif k == "dog":
        reasons.append("dog / predator: kept clear, alert only")
        verdict = "dog"
    elif k == "human":
        reasons.append("person or vehicle: kept clear; intruder rules apply")
        verdict = "human"
    else:
        verdict = "other"
    if s.size_m:
        reasons.append(f"ground size {s.size_m:.2f} m")
    return verdict, round(min(conf, 1.0), 3), reasons
