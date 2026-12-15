"""Feral hog knowledge base: local documents with citations, BM25 retrieval,
and cited behaviour rules that turn a detection's context into advice.

    kb/*.md        built-in starter knowledge, every fact cited to a real source
    kb/rules.yaml  behaviour rules (bounded, advisory only)
    store.py       document parsing, chunking, BM25 search, ingest
    advisor.py     Context -> Advice (alert lines, citations, bounded tuning)

Standalone: nothing here imports the flight code, and the flight code only
receives Advice objects from it.
"""

from .advisor import Advice, Advisor, Context  # noqa: F401
from .store import KnowledgeBase, KnowledgeError, ingest  # noqa: F401
