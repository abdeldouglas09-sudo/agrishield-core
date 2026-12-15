"""Turns a confirmed hog detection plus its context into grounded advice.

    context (time, temperature, group size, thermal?, repeat visits, drought)
        │
        ├─▶ behaviour rules (kb/rules.yaml) ─▶ priority, expect_more, bounded tuning
        └─▶ BM25 retrieval over the documents ─▶ supporting passages + citations
                                                  │
                                                  ▼
                                    Advice: alert lines + citations + tuning

The advisor is advisory only. It runs outside the flight loop (app.py calls
it on a worker thread after the drone has already been sent), and the only
flight values it can touch are the whitelisted, bounded "be more careful"
knobs below. It never decides whether to fly: that is the confirmation gate
and the safety rules.
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

import yaml

from .store import BUILTIN_DIR, KnowledgeBase, KnowledgeError

log = logging.getLogger(__name__)

PRIORITY = {"info": 0, "normal": 1, "high": 2}
ALLOWED_THEN = {"priority", "expect_more", "search_radius_scale", "track_confirm_scale", "advice", "cite"}
ALLOWED_WHEN = {"group_min", "group_max", "hour_in", "temp_min_c", "temp_max_c", "thermal_confirmed", "drought",
                "visits_min"}
SCALE_RANGE = (1.0, 2.0)


@dataclass
class Context:
    label: str = "wild boar"
    group_size: int = 1
    hour: int | None = None
    month: int | None = None
    temp_c: float | None = None
    thermal_confirmed: bool = False
    drought: bool = False
    visits_7d: int = 0
    confidence: float = 0.0

    @classmethod
    def now(cls, **kw) -> "Context":
        t = datetime.now()
        kw.setdefault("hour", t.hour)
        kw.setdefault("month", t.month)
        return cls(**kw)

    def query(self) -> str:
        """Retrieval query built from the context (the documents are in English)."""
        words = ["feral hog", "behavior"]
        words.append("sounder group" if self.group_size >= 2 else "solitary boar")
        if self.hour is not None:
            words.append("night nocturnal activity" if self.hour >= 19 or self.hour < 7 else "daytime midday activity")
        if self.temp_c is not None and self.temp_c >= 30:
            words.append("heat temperature water wallow shade")
        if self.drought:
            words.append("drought water concentrate")
        if self.visits_7d >= 3:
            words.append("trapping removal repeated")
        if self.thermal_confirmed:
            words.append("thermal drone detection")
        words.append("deterrence frightening")
        return " ".join(words)


@dataclass
class Rule:
    id: str
    when: dict
    then: dict

    def matches(self, c: Context) -> bool:
        w = self.when
        if "group_min" in w and c.group_size < w["group_min"]:
            return False
        if "group_max" in w and c.group_size > w["group_max"]:
            return False
        if "hour_in" in w:
            if c.hour is None or not any(_in_hours(c.hour, a, b) for a, b in w["hour_in"]):
                return False
        if "temp_min_c" in w and (c.temp_c is None or c.temp_c < w["temp_min_c"]):
            return False
        if "temp_max_c" in w and (c.temp_c is None or c.temp_c > w["temp_max_c"]):
            return False
        if "thermal_confirmed" in w and c.thermal_confirmed != bool(w["thermal_confirmed"]):
            return False
        if "drought" in w and c.drought != bool(w["drought"]):
            return False
        if "visits_min" in w and c.visits_7d < w["visits_min"]:
            return False
        return True


def _in_hours(h: int, a: int, b: int) -> bool:
    return a <= h < b if a <= b else (h >= a or h < b)


def load_rules(path: str | Path, known_sources: set[str]) -> list[Rule]:
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or []
    rules = []
    for i, r in enumerate(data):
        rid = r.get("id") or f"rule-{i}"
        when, then = r.get("when") or {}, r.get("then") or {}
        bad = set(when) - ALLOWED_WHEN
        if bad:
            raise KnowledgeError(f"rule {rid}: unknown condition(s) {sorted(bad)}")
        bad = set(then) - ALLOWED_THEN
        if bad:
            raise KnowledgeError(f"rule {rid}: effect(s) {sorted(bad)} are not allowed (safety: advice cannot "
                                 f"change altitude, geofence, battery or pilot rules)")
        if "priority" in then and then["priority"] not in PRIORITY:
            raise KnowledgeError(f"rule {rid}: priority must be info, normal or high")
        cites = then.get("cite") or []
        if not cites:
            raise KnowledgeError(f"rule {rid}: every rule must cite a source")
        unknown = set(cites) - known_sources
        if unknown:
            raise KnowledgeError(f"rule {rid}: cites unknown source(s) {sorted(unknown)}")
        rules.append(Rule(rid, when, then))
    return rules


@dataclass
class Advice:
    priority: str = "normal"
    expect_more: bool = False
    lines: list[str] = field(default_factory=list)
    rules: list[str] = field(default_factory=list)
    citations: list[dict] = field(default_factory=list)
    passages: list[dict] = field(default_factory=list)
    tuning: dict = field(default_factory=dict)      # track_confirm_scale / search_radius_scale, 1.0-2.0
    query: str = ""

    def to_dict(self) -> dict:
        return asdict(self)

    def message(self, max_lines: int = 3) -> str:
        if not self.lines:
            return ""
        refs = ", ".join(c["id"] for c in self.citations[:4])
        return "\n".join(f"• {x}" for x in self.lines[:max_lines]) + (f"\n📚 {refs}" if refs else "")


class Advisor:
    def __init__(self, kb: KnowledgeBase | None = None, rules_path: str | Path | None = None, top_k: int = 3):
        self.kb = kb or KnowledgeBase()
        self.top_k = top_k
        self.sources = self.kb.sources()
        self.rules = load_rules(rules_path or BUILTIN_DIR / "rules.yaml", set(self.sources))

    def advise(self, ctx: Context) -> Advice:
        adv = Advice(query=ctx.query())
        prio = 0
        scales = {"track_confirm_scale": 1.0, "search_radius_scale": 1.0}
        cite_ids: list[str] = []
        for r in self.rules:
            if not r.matches(ctx):
                continue
            adv.rules.append(r.id)
            then = r.then
            prio = max(prio, PRIORITY.get(then.get("priority", "normal"), 1))
            adv.expect_more = adv.expect_more or bool(then.get("expect_more"))
            for key in scales:
                if key in then:
                    scales[key] = max(scales[key], min(max(float(then[key]), SCALE_RANGE[0]), SCALE_RANGE[1]))
            if then.get("advice"):
                adv.lines.append(str(then["advice"]))
            cite_ids += [c for c in then.get("cite", []) if c not in cite_ids]
        adv.priority = next(k for k, v in PRIORITY.items() if v == prio)
        adv.tuning = {k: v for k, v in scales.items() if v > 1.0}
        for hit in self.kb.search(adv.query, k=self.top_k):
            adv.passages.append({**hit.chunk.to_dict(), "score": round(hit.score, 3)})
            cite_ids += [s.id for s in hit.chunk.cited() if s.id not in cite_ids]
        adv.citations = [{"id": i, "title": self.sources[i].title, "url": self.sources[i].url}
                         for i in cite_ids if i in self.sources]
        return adv
