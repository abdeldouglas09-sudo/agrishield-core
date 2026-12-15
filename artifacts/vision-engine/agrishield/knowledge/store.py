"""Local, offline knowledge store with BM25 retrieval.

Documents are Markdown files with a YAML front-matter block:

    ---
    id: activity
    title: When feral hogs are active
    topics: [activity, night]
    sources:
      - id: b6149
        title: Feral Hogs in Texas, B-6149
        url: https://...
    ---
    ## Section heading
    Text with citations like [b6149].

Each "## " section becomes one chunk. Search is BM25 over the chunk text,
title and topics: pure Python, no model download, no network, so it runs on
the ground-station laptop in the field. The `Retriever` protocol lets an
embedding index (e.g. a local sentence-transformer) replace it later
without touching the advisor.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

import yaml

BUILTIN_DIR = Path(__file__).parent / "kb"

_STOP = set("""a an and are as at be by can for from has have in into is it its of on or that the their them they
this to was were which with will may most more than also not no but if when where while about over under""".split())
_WORD = re.compile(r"[a-z0-9]+")
_CITE = re.compile(r"\[([a-z0-9][a-z0-9-]*)\]")


def tokenize(text: str) -> list[str]:
    out = []
    for w in _WORD.findall(text.lower()):
        if w in _STOP or len(w) < 2:
            continue
        # Light stemming so "hogs"/"hog", "trapping"/"trap" meet.
        for suf in ("ing", "es", "s"):
            if len(w) > 4 and w.endswith(suf):
                w = w[: -len(suf)]
                break
        out.append(w)
    return out


@dataclass
class Source:
    id: str
    title: str
    url: str = ""


@dataclass
class Chunk:
    doc_id: str
    doc_title: str
    heading: str
    text: str
    topics: list[str]
    sources: list[Source]
    path: str = ""

    @property
    def key(self) -> str:
        return f"{self.doc_id}#{self.heading}"

    def cited(self) -> list[Source]:
        """The sources this chunk actually cites ([id] markers), else all of the document's."""
        ids = set(_CITE.findall(self.text))
        hit = [s for s in self.sources if s.id in ids]
        return hit or self.sources

    def to_dict(self) -> dict:
        return {"doc": self.doc_id, "title": self.doc_title, "heading": self.heading, "text": self.text,
                "sources": [s.__dict__ for s in self.cited()]}


@dataclass
class Hit:
    chunk: Chunk
    score: float


class Retriever(Protocol):
    def search(self, query: str, k: int = 4, topics: list[str] | None = None) -> list[Hit]: ...


class KnowledgeError(ValueError):
    pass


def parse_document(text: str, path: str = "") -> list[Chunk]:
    if not text.startswith("---"):
        raise KnowledgeError(f"{path}: missing front matter (--- id/title/sources ---)")
    try:
        _, head, body = text.split("---", 2)
    except ValueError:
        raise KnowledgeError(f"{path}: unterminated front matter") from None
    try:
        meta = yaml.safe_load(head) or {}
    except yaml.YAMLError as exc:
        raise KnowledgeError(f"{path}: front matter is not valid YAML ({exc})") from None
    if not isinstance(meta, dict):
        raise KnowledgeError(f"{path}: front matter must be a mapping")
    for key in ("id", "title", "sources"):
        if not meta.get(key):
            raise KnowledgeError(f"{path}: front matter needs `{key}`")
    sources = []
    for s in meta["sources"]:
        if not isinstance(s, dict) or not s.get("id") or not s.get("title"):
            raise KnowledgeError(f"{path}: every source needs id and title")
        sources.append(Source(str(s["id"]), str(s["title"]), str(s.get("url", ""))))
    topics = [str(t) for t in meta.get("topics", [])]
    chunks: list[Chunk] = []
    for part in re.split(r"^## ", body, flags=re.M):
        part = part.strip()
        if not part:
            continue
        heading, _, rest = part.partition("\n")
        chunks.append(Chunk(str(meta["id"]), str(meta["title"]), heading.strip(), rest.strip(), topics, sources, path))
    if not chunks:
        raise KnowledgeError(f"{path}: no '## ' sections")
    known = {s.id for s in sources}
    for c in chunks:
        unknown = set(_CITE.findall(c.text)) - known
        if unknown:
            raise KnowledgeError(f"{path}: section '{c.heading}' cites unknown source(s) {sorted(unknown)}")
    return chunks


class KnowledgeBase:
    """BM25 over all chunks from the built-in kb/ folder plus any extra folders."""

    K1 = 1.4
    B = 0.75

    def __init__(self, dirs: list[str | Path] | None = None, *, builtin: bool = True):
        self.chunks: list[Chunk] = []
        self.errors: list[str] = []
        folders = ([BUILTIN_DIR] if builtin else []) + [Path(d) for d in (dirs or [])]
        for folder in folders:
            if not folder.is_dir():
                continue
            for p in sorted(folder.glob("*.md")):
                try:
                    self.chunks.extend(parse_document(p.read_text(encoding="utf-8"), str(p)))
                except KnowledgeError as exc:
                    self.errors.append(str(exc))
        self._index()

    def _index(self) -> None:
        self._tf: list[Counter] = []
        self._len: list[int] = []
        df: Counter = Counter()
        for c in self.chunks:
            toks = tokenize(f"{c.heading} {c.heading} {c.text} {' '.join(c.topics)} {c.doc_title}")
            tf = Counter(toks)
            self._tf.append(tf)
            self._len.append(len(toks))
            df.update(tf.keys())
        n = max(len(self.chunks), 1)
        self._idf = {w: math.log(1 + (n - f + 0.5) / (f + 0.5)) for w, f in df.items()}
        self._avg = (sum(self._len) / n) if self.chunks else 1.0

    def sources(self) -> dict[str, Source]:
        return {s.id: s for c in self.chunks for s in c.sources}

    def search(self, query: str, k: int = 4, topics: list[str] | None = None) -> list[Hit]:
        q = tokenize(query)
        want = {t.lower() for t in topics or []}
        hits = []
        for i, c in enumerate(self.chunks):
            tf, L = self._tf[i], self._len[i]
            s = 0.0
            for w in q:
                f = tf.get(w)
                if f:
                    s += self._idf[w] * f * (self.K1 + 1) / (f + self.K1 * (1 - self.B + self.B * L / self._avg))
            if want and want & {t.lower() for t in c.topics}:
                s *= 1.25
            if s > 0:
                hits.append(Hit(c, s))
        hits.sort(key=lambda h: -h.score)
        return hits[:k]

    def stats(self) -> dict:
        return {"documents": len({c.doc_id for c in self.chunks}), "chunks": len(self.chunks),
                "sources": len(self.sources()), "errors": self.errors}


def ingest(src: str | Path, dest_dir: str | Path, *, doc_id: str = "", title: str = "", source_title: str = "",
           url: str = "", topics: list[str] | None = None) -> Path:
    """Copy an article / field note into the farm's knowledge folder.

    A Markdown file that already has front matter is validated and copied.
    Plain text (or Markdown without front matter) needs a source: give
    `source_title` (and `url` if there is one); one file = one citable source.
    """
    src = Path(src)
    text = src.read_text(encoding="utf-8")
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    if text.startswith("---"):
        chunks = parse_document(text, str(src))
        out = dest / f"{chunks[0].doc_id}.md"
    else:
        if not source_title:
            raise KnowledgeError("plain text needs --source-title (where the facts come from) so advice can cite it")
        doc_id = doc_id or re.sub(r"[^a-z0-9]+", "-", src.stem.lower()).strip("-") or "note"
        sid = doc_id[:24]
        body = text if re.search(r"^## ", text, flags=re.M) else f"## {title or src.stem}\n{text}"
        head = yaml.safe_dump({"id": doc_id, "title": title or src.stem, "topics": topics or [],
                               "sources": [{"id": sid, "title": source_title, "url": url}]},
                              allow_unicode=True, sort_keys=False)
        text = f"---\n{head}---\n{body.strip()}\n"
        parse_document(text, str(src))
        out = dest / f"{doc_id}.md"
    out.write_text(text, encoding="utf-8")
    return out
