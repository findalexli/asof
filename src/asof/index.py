"""Versioned full-text index on Tantivy.

Every archived *version* of a page is its own document, stamped with its capture time.
An as-of query is BM25 restricted to capture_ts <= cutoff; the caller then swaps each hit for
the URL's latest version at or before the cutoff (see search.py), so ranking and content both
come from text that existed at the cutoff.

One process owns the IndexWriter (the indexer); API processes open the index read-only and
reload to pick up commits.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from pathlib import Path

import tantivy

from .metrics import INDEXED_DOCS
from .store import DocRow, Store

log = logging.getLogger(__name__)
# No query syntax from users (quotes/?/: break the parser). "_" too: the tokenizer splits on it, and the
# parser would turn "covid_19" into a phrase query, which needs positions.
_QUERY_STRIP = re.compile(r"[^\w\s]|_", re.UNICODE)
_OPERATORS = re.compile(r"\b(AND|OR|NOT|IN)\b")


def build_schema() -> tantivy.Schema:
    # Text fields keep term frequencies only (BM25 needs no positions; user queries never form phrases,
    # see _QUERY_STRIP). Only doc_id is stored: everything else comes from SQLite by doc_id.
    # Measured: 1,446 -> 600 B/doc, identical top-10.
    sb = tantivy.SchemaBuilder()
    sb.add_integer_field("doc_id", stored=True, indexed=True, fast=True)
    sb.add_text_field("host", stored=False, tokenizer_name="raw")
    sb.add_text_field("title", stored=False, tokenizer_name="en_stem", index_option="freq")
    sb.add_text_field("body", stored=False, tokenizer_name="en_stem", index_option="freq")
    sb.add_text_field("url_terms", stored=False, tokenizer_name="default", index_option="freq")
    sb.add_integer_field("capture_ts", stored=False, indexed=True, fast=True)
    sb.add_integer_field("published_ts", stored=False, indexed=True, fast=True)
    sb.add_text_field("lang", stored=False, tokenizer_name="raw")
    return sb.build()


def url_terms(url: str) -> str:
    return re.sub(r"[\W_]+", " ", url)


def host_variants(host: str | None) -> list[str]:
    if not host:
        return []
    host = host.lower()
    parts = host.split(".")
    return [".".join(parts[i:]) for i in range(len(parts) - 1)]  # a.b.example.com -> b.example.com, example.com


class Index:
    def __init__(self, path: Path, writable: bool = False):
        self.path = path
        self.schema = build_schema()
        path.mkdir(parents=True, exist_ok=True)
        try:
            self.index = tantivy.Index(self.schema, path=str(path), reuse=True)
        except ValueError as e:
            raise RuntimeError(f"index at {path} has an older schema; re-ingest into a new data dir: {e}") from e
        self.writer = self.index.writer(heap_size=512_000_000, num_threads=4) if writable else None
        self._last_reload = 0.0
        self._lock = threading.Lock()

    def maybe_reload(self, every: float = 2.0) -> None:
        if time.monotonic() - self._last_reload > every:
            self.index.reload()
            self._last_reload = time.monotonic()

    def num_docs(self) -> int:
        self.maybe_reload(0)
        return self.index.searcher().num_docs

    # ---- writing ---------------------------------------------------------------------------
    def add(self, row: DocRow, text: str, body_chars: int) -> None:
        self.add_fields(
            row.id,
            host_variants(row.host),
            row.title,
            text[:body_chars],
            url_terms(row.url),
            row.capture_ts,
            row.published_ts,
            row.lang,
        )

    def add_fields(
        self,
        doc_id: int,
        hosts: list[str],
        title: str | None,
        body: str,
        url_terms_: str,
        capture_ts: int,
        published_ts: int | None,
        lang: str | None,
    ) -> None:
        """Add a document from precomputed fields (bulk ingest prepares these in worker processes)."""
        assert self.writer is not None
        doc = tantivy.Document()
        doc.add_integer("doc_id", doc_id)
        for h in hosts:
            doc.add_text("host", h)
        doc.add_text("title", title or "")
        doc.add_text("body", body)
        doc.add_text("url_terms", url_terms_)
        doc.add_integer("capture_ts", capture_ts)
        if published_ts:
            doc.add_integer("published_ts", published_ts)
        if lang:
            doc.add_text("lang", lang)
        self.writer.add_document(doc)

    def drain(self, store: Store, body_chars: int, batch: int = 2000) -> int:
        """Index pending docs from the store. Returns number indexed."""
        total = 0
        while True:
            rows = store.pending(batch)
            if not rows:
                break
            for r in rows:
                # Idempotent: a crash between commit and mark_indexed must not leave duplicates.
                self.writer.delete_documents_by_term("doc_id", r.id)
                self.add(r, store.text(r), body_chars)
            self.writer.commit()
            store.mark_indexed([r.id for r in rows])
            INDEXED_DOCS.inc(len(rows))
            total += len(rows)
        return total

    # ---- reading ---------------------------------------------------------------------------
    def search(
        self,
        query: str,
        cutoff_ts: int,
        limit: int = 100,
        domains: list[str] | None = None,
        exclude_domains: list[str] | None = None,
        since_ts: int | None = None,
    ) -> list[tuple[float, int]]:
        """Returns [(score, doc_id)] for versions captured at or before cutoff_ts (and at or after since_ts), best first."""
        self.maybe_reload()
        q_text = _OPERATORS.sub(" ", _QUERY_STRIP.sub(" ", query)).strip()
        if not q_text:
            return []
        try:
            text_q = self.index.parse_query(
                q_text,
                ["title", "body", "url_terms"],
                field_boosts={"title": 2.5, "url_terms": 1.2, "body": 1.0},
                conjunction_by_default=False,
            )
        except ValueError:
            return []
        parts = [
            (tantivy.Occur.Must, text_q),
            (
                tantivy.Occur.Must,
                tantivy.Query.range_query(self.schema, "capture_ts", tantivy.FieldType.Integer, since_ts, cutoff_ts),
            ),
        ]
        if domains:
            parts.append(
                (
                    tantivy.Occur.Must,
                    tantivy.Query.term_set_query(self.schema, "host", [d.lower().lstrip(".") for d in domains]),
                )
            )
        for d in exclude_domains or []:
            parts.append((tantivy.Occur.MustNot, tantivy.Query.term_query(self.schema, "host", d.lower())))
        q = tantivy.Query.boolean_query(parts)
        searcher = self.index.searcher()
        res = searcher.search(q, limit=limit, count=False)
        return [(score, searcher.doc(addr)["doc_id"][0]) for score, addr in res.hits]
