"""Knowledge base command line.

    python -m agrishield.knowledge stats
    python -m agrishield.knowledge query "do hogs move at midday in summer"
    python -m agrishield.knowledge advise --group 5 --hour 22 --temp 31
    python -m agrishield.knowledge ingest notes.txt --source-title "Field notes, North pasture, Dec 2026"
    python -m agrishield.knowledge ingest article.md            (Markdown with front matter)

Ingested files go to data/knowledge/ (or --dest) and are loaded next start.
"""

from __future__ import annotations

import argparse
import json
import sys

from .advisor import Advisor, Context
from .store import KnowledgeBase, KnowledgeError, ingest


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m agrishield.knowledge")
    ap.add_argument("--dir", action="append", default=["data/knowledge"], help="extra knowledge folder(s)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("stats")
    q = sub.add_parser("query")
    q.add_argument("text")
    q.add_argument("-k", type=int, default=4)
    a = sub.add_parser("advise")
    a.add_argument("--group", type=int, default=1)
    a.add_argument("--hour", type=int)
    a.add_argument("--temp", type=float)
    a.add_argument("--thermal", action="store_true")
    a.add_argument("--drought", action="store_true")
    a.add_argument("--visits", type=int, default=0)
    i = sub.add_parser("ingest")
    i.add_argument("file")
    i.add_argument("--dest", default="data/knowledge")
    i.add_argument("--id", default="")
    i.add_argument("--title", default="")
    i.add_argument("--source-title", default="")
    i.add_argument("--url", default="")
    i.add_argument("--topics", default="", help="comma separated")
    args = ap.parse_args(argv)
    try:
        if args.cmd == "ingest":
            out = ingest(args.file, args.dest, doc_id=args.id, title=args.title, source_title=args.source_title,
                         url=args.url, topics=[t.strip() for t in args.topics.split(",") if t.strip()])
            print(f"added {out}")
            return 0
        kb = KnowledgeBase(args.dir)
        if args.cmd == "stats":
            print(json.dumps(kb.stats(), indent=2, ensure_ascii=False))
        elif args.cmd == "query":
            for h in kb.search(args.text, k=args.k):
                c = h.chunk
                print(f"[{h.score:.2f}] {c.doc_title} / {c.heading}\n  {c.text[:300]}...\n  "
                      f"sources: {', '.join(s.title for s in c.cited())}\n")
        else:
            adv = Advisor(kb).advise(Context.now(group_size=args.group, temp_c=args.temp,
                                                 thermal_confirmed=args.thermal, drought=args.drought,
                                                 visits_7d=args.visits, **({"hour": args.hour} if args.hour is not None else {})))
            print(json.dumps({k: v for k, v in adv.to_dict().items() if k != "passages"}, indent=2, ensure_ascii=False))
    except KnowledgeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
