"""Persistent state: SQLite (WAL) for document versions + lookup cache; text in zstd packs.

Layout (v2, see docs/storage-compression.md):
  * docs rows key URLs by a 64-bit hash of the urlkey (`ukh`); `urlkey` and `host` are pure functions
    of `url` and are recomputed on read, and every hash hit is confirmed against the url.
  * text lives in append-only pack files: one zstd frame per document, compressed with a shared trained
    dictionary, addressed by a 64-bit int ref (pack id, offset, length). Single-doc reads are one pread.
  * refs stored as TEXT are legacy content-addressed blob files (one file per doc), still readable.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import zstandard

from .archives.base import urlkey as make_urlkey

SCHEMA_VERSION = 2
SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
CREATE TABLE IF NOT EXISTS docs (
  id INTEGER PRIMARY KEY,
  ukh INTEGER NOT NULL,
  url TEXT NOT NULL,
  source TEXT NOT NULL,
  capture_ts INTEGER NOT NULL,
  status INTEGER,
  mime TEXT,
  digest,
  title TEXT,
  published_ts INTEGER,
  lang TEXT,
  kind TEXT,
  text_ref,
  md_ref,
  raw_ref,
  text_len INTEGER,
  indexed INTEGER NOT NULL DEFAULT 0,
  created_at INTEGER NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS docs_ukh_ts ON docs(ukh, capture_ts, source);
CREATE INDEX IF NOT EXISTS docs_pending ON docs(indexed) WHERE indexed = 0;
CREATE TABLE IF NOT EXISTS packs (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL UNIQUE,
  dict_id INTEGER,
  created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS ingested_files (
  name TEXT PRIMARY KEY,
  records INTEGER,
  new_versions INTEGER,
  at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS lookups (
  source TEXT NOT NULL,
  urlkey TEXT NOT NULL,
  cutoff_ts INTEGER NOT NULL,
  ok_only INTEGER NOT NULL,
  result TEXT,
  fetched_at INTEGER NOT NULL,
  PRIMARY KEY (source, urlkey, cutoff_ts, ok_only)
);
"""


@dataclass
class DocRow:
    id: int
    url: str
    urlkey: str
    host: str | None
    source: str
    capture_ts: int
    status: int | None
    mime: str | None
    title: str | None
    published_ts: int | None
    lang: str | None
    kind: str | None
    text_key: int | str | None  # pack ref (int) or legacy blob key (str)
    md_key: int | str | None
    text_len: int | None


_DOC_COLS = "id,url,source,capture_ts,status,mime,title,published_ts,lang,kind,text_ref,md_ref,text_len"


def ukh(urlkey: str) -> int:
    """64-bit signed hash of a urlkey (SQLite INTEGER)."""
    return int.from_bytes(hashlib.blake2b(urlkey.encode(), digest_size=8).digest(), "big", signed=True)


def _host(url: str) -> str | None:
    try:
        return urlsplit(url).hostname
    except ValueError:
        return None


def _row(r) -> DocRow:
    i, url, source, cts, status, mime, title, pts, lang, kind, tref, mref, tlen = r
    return DocRow(
        i,
        url,
        make_urlkey(url),
        _host(url),
        source,
        cts,
        status,
        mime,
        title,
        pts,
        lang,
        kind,
        tref,
        mref if mref is not None else tref,
        tlen,
    )


def _dg_in(d: str | None):
    """Text digests ("t:" + sha1 hex) are stored as 20 raw bytes; archive digests stay text."""
    if d and d.startswith("t:") and len(d) == 42:
        try:
            return bytes.fromhex(d[2:])
        except ValueError:
            pass
    return d


def _dg_out(v) -> str | None:
    return "t:" + v.hex() if isinstance(v, bytes) else v


class Blobs:
    """Legacy layout: one zstd file per content hash. Read for old refs; written only as a fallback."""

    def __init__(self, root: Path):
        self.root = root
        self._tl = threading.local()  # zstd (de)compressors are not thread-safe: one per thread

    def _path(self, key: str) -> Path:
        return self.root / key[:2] / key[2:4] / f"{key}.zst"

    def put(self, data: bytes) -> str:
        key = hashlib.sha256(data).hexdigest()[:40]
        p = self._path(key)
        if not p.exists():
            p.parent.mkdir(parents=True, exist_ok=True)
            c = getattr(self._tl, "c", None) or zstandard.ZstdCompressor(level=6)
            self._tl.c = c
            tmp = p.with_suffix(f".{threading.get_ident()}.tmp")
            tmp.write_bytes(c.compress(data))
            tmp.replace(p)
        return key

    def get(self, key: str) -> bytes | None:
        d = getattr(self._tl, "d", None) or zstandard.ZstdDecompressor()
        self._tl.d = d
        try:
            return d.decompress(self._path(key).read_bytes())
        except FileNotFoundError:
            return None


# ref = pack_id << 52 | offset << 24 | length  (11 + 28 + 24 bits; a pack holds at most 256 MiB)
_OFF_BITS, _LEN_BITS = 28, 24
MAX_PACK = 1 << _OFF_BITS
MAX_FRAME = (1 << _LEN_BITS) - 1


def pack_ref(pack: int, off: int, length: int) -> int:
    return (pack << (_OFF_BITS + _LEN_BITS)) | (off << _LEN_BITS) | length


def unpack_ref(ref: int) -> tuple[int, int, int]:
    return ref >> (_OFF_BITS + _LEN_BITS), (ref >> _LEN_BITS) & (MAX_PACK - 1), ref & MAX_FRAME


class Packs:
    """Append-only pack files of per-document zstd frames sharing a trained dictionary.

    Each writing process appends to its own pack (registered in the `packs` table, so concurrent writers
    never share a file) and flushes + fsyncs before the rows that reference it are committed.
    """

    def __init__(self, root: Path, conn, level: int = 19, threads: int = 8):
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        self._conn = conn
        self.level = level
        self._lock = threading.Lock()
        self._w: tuple[int, object, int] | None = None  # (pack id, file, size)
        self._tl = threading.local()
        self._names: dict[int, tuple[str, int | None]] = {}
        self._fds: dict[int, int] = {}
        self._dicts: dict[int, zstandard.ZstdCompressionDict] = {}
        self._pool = None
        self._threads = threads

    # -- dictionaries -------------------------------------------------------------------------
    def _dict(self, dict_id: int | None):
        if dict_id is None:
            return None
        d = self._dicts.get(dict_id)
        if d is None:
            d = self._dicts[dict_id] = zstandard.ZstdCompressionDict((self.root / f"dict-{dict_id}.zdict").read_bytes())
        return d

    def current_dict_id(self) -> int | None:
        r = self._conn().execute("SELECT v FROM meta WHERE k='dict_id'").fetchone()
        return int(r[0]) if r else None

    def train_dict(self, samples: list[bytes], size: int = 112 * 1024) -> int:
        d = zstandard.train_dictionary(size, samples)
        dict_id = (self.current_dict_id() or 0) + 1
        tmp = self.root / f"dict-{dict_id}.zdict.tmp"
        tmp.write_bytes(d.as_bytes())
        tmp.replace(self.root / f"dict-{dict_id}.zdict")
        self._conn().execute("INSERT OR REPLACE INTO meta VALUES ('dict_id', ?)", (str(dict_id),))
        return dict_id

    def _compressor(self, dict_id: int | None) -> zstandard.ZstdCompressor:
        cs = getattr(self._tl, "c", None)
        if cs is None:
            cs = self._tl.c = {}
        c = cs.get(dict_id)
        if c is None:
            c = cs[dict_id] = zstandard.ZstdCompressor(level=self.level, dict_data=self._dict(dict_id))
        return c

    def _decompressor(self, dict_id: int | None) -> zstandard.ZstdDecompressor:
        ds = getattr(self._tl, "d", None)
        if ds is None:
            ds = self._tl.d = {}
        d = ds.get(dict_id)
        if d is None:
            d = ds[dict_id] = zstandard.ZstdDecompressor(dict_data=self._dict(dict_id))
        return d

    # -- writing ------------------------------------------------------------------------------
    def compress_many(self, datas: list[bytes], dict_id: int | None) -> list[bytes]:
        if len(datas) < 64:
            c = self._compressor(dict_id)
            return [c.compress(b) for b in datas]
        if self._pool is None:
            from concurrent.futures import ThreadPoolExecutor

            self._pool = ThreadPoolExecutor(self._threads)  # zstd releases the GIL while compressing
        step = -(-len(datas) // self._threads)
        parts = self._pool.map(
            lambda ch: [self._compressor(dict_id).compress(b) for b in ch],
            [datas[i : i + step] for i in range(0, len(datas), step)],
        )
        return [f for p in parts for f in p]

    def _roll(self, dict_id: int | None):
        if self._w:
            # fsync before close: rows referencing this pack's tail are committed after `append` returns, and
            # `append` only syncs the pack it ends on (a WSL crash once cut 634 committed frames this way).
            self._w[1].flush()
            os.fsync(self._w[1].fileno())
            self._w[1].close()
        name = f"p{time.time_ns()}-{os.getpid()}.pack"
        cur = self._conn().execute(
            "INSERT INTO packs (name, dict_id, created_at) VALUES (?,?,?)", (name, dict_id, int(time.time()))
        )
        self._w = (cur.lastrowid, open(self.root / name, "ab"), 0)
        self._names[cur.lastrowid] = (name, dict_id)

    def append(self, frames: list[bytes], dict_id: int | None) -> list[int | None]:
        """Append compressed frames; returns refs (None for a frame too large for a ref)."""
        refs: list[int | None] = []
        with self._lock:
            for fr in frames:
                if len(fr) > MAX_FRAME:
                    refs.append(None)
                    continue
                if self._w is None or self._names[self._w[0]][1] != dict_id or self._w[2] + len(fr) > MAX_PACK:
                    self._roll(dict_id)
                pid, f, pos = self._w
                f.write(fr)
                refs.append(pack_ref(pid, pos, len(fr)))
                self._w = (pid, f, pos + len(fr))
            if self._w:
                self._w[1].flush()
                os.fsync(self._w[1].fileno())
        return refs

    def put_many(self, datas: list[bytes]) -> list[int | None]:
        dict_id = self.current_dict_id()
        return self.append(self.compress_many(datas, dict_id), dict_id)

    # -- reading ------------------------------------------------------------------------------
    def get(self, ref: int) -> bytes:
        pid, off, length = unpack_ref(ref)
        meta = self._names.get(pid)
        if meta is None:
            r = self._conn().execute("SELECT name, dict_id FROM packs WHERE id=?", (pid,)).fetchone()
            if r is None:
                raise KeyError(f"unknown pack {pid}")
            meta = self._names[pid] = (r[0], r[1])
        fd = self._fds.get(pid)
        if fd is None:
            fd = self._fds[pid] = os.open(self.root / meta[0], os.O_RDONLY)
        return self._decompressor(meta[1]).decompress(os.pread(fd, length, off))


class Store:
    def __init__(self, db_path: Path, blob_root: Path, pack_root: Path | None = None, pack_level: int = 19):
        self.db_path = db_path
        self.blobs = Blobs(blob_root)
        self._local = threading.local()
        c = self._conn()
        cols = {r[1] for r in c.execute("PRAGMA table_info(docs)")}
        if "urlkey" in cols:
            raise RuntimeError(
                f"{db_path} uses an older storage layout that this version cannot read; re-ingest into a new data dir"
            )
        c.executescript(SCHEMA)
        c.execute("INSERT OR IGNORE INTO meta VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
        self.packs = Packs(pack_root or db_path.parent / "packs", self._conn, level=pack_level)

    def _conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "conn", None)
        if c is None:
            c = sqlite3.connect(self.db_path, timeout=60, isolation_level=None)
            c.execute("PRAGMA busy_timeout=60000")
            c.execute("PRAGMA journal_mode=WAL")
            self._local.conn = c
        return c

    # ---- lookup cache ----------------------------------------------------------------------
    def get_lookup(
        self, source: str, urlkey: str, cutoff_ts: int, ok_only: bool, max_age: int
    ) -> tuple[bool, dict | None]:
        row = (
            self._conn()
            .execute(
                "SELECT result, fetched_at FROM lookups WHERE source=? AND urlkey=? AND cutoff_ts=? AND ok_only=?",
                (source, urlkey, cutoff_ts, int(ok_only)),
            )
            .fetchone()
        )
        if not row or time.time() - row[1] > max_age:
            return False, None
        return True, (json.loads(row[0]) if row[0] else None)

    def put_lookup(self, source: str, urlkey: str, cutoff_ts: int, ok_only: bool, result: dict | None) -> None:
        self._conn().execute(
            "INSERT OR REPLACE INTO lookups VALUES (?,?,?,?,?,?)",
            (source, urlkey, cutoff_ts, int(ok_only), json.dumps(result) if result else None, int(time.time())),
        )

    # ---- documents -------------------------------------------------------------------------
    def find_doc(self, urlkey: str, source: str, capture_ts: int) -> DocRow | None:
        rows = (
            self._conn()
            .execute(
                f"SELECT {_DOC_COLS} FROM docs WHERE ukh=? AND capture_ts=? AND source=?",
                (ukh(urlkey), capture_ts, source),
            )
            .fetchall()
        )
        return next((d for d in map(_row, rows) if d.urlkey == urlkey), None)

    def latest_version(self, urlkey: str, cutoff_ts: int) -> DocRow | None:
        rows = (
            self._conn()
            .execute(
                f"SELECT {_DOC_COLS} FROM docs WHERE ukh=? AND capture_ts<=? AND status BETWEEN 200 AND 299 "
                "ORDER BY capture_ts DESC LIMIT 8",
                (ukh(urlkey), cutoff_ts),
            )
            .fetchall()
        )
        return next((d for d in map(_row, rows) if d.urlkey == urlkey), None)

    def get_docs(self, ids: list[int]) -> dict[int, DocRow]:
        if not ids:
            return {}
        q = f"SELECT {_DOC_COLS} FROM docs WHERE id IN ({','.join('?' * len(ids))})"
        return {r[0]: _row(r) for r in self._conn().execute(q, ids).fetchall()}

    def _put(self, datas: list[bytes]) -> list[int | str]:
        refs = self.packs.put_many(datas)
        return [r if r is not None else self.blobs.put(d) for r, d in zip(refs, datas)]

    def _put_frames(self, frames: list[bytes], raws: list[bytes], dict_id: int | None) -> list[int | str]:
        """Append already-compressed frames (bulk migration); oversized ones fall back to blob files."""
        refs = self.packs.append(frames, dict_id)
        return [r if r is not None else self.blobs.put(raw) for r, raw in zip(refs, raws)]

    def insert_doc(
        self,
        *,
        url: str,
        urlkey: str,
        host: str | None,
        source: str,
        capture_ts: int,
        status: int | None,
        mime: str | None,
        digest: str | None,
        title: str | None,
        published_ts: int | None,
        lang: str | None,
        kind: str,
        text: str,
        markdown: str | None,
        raw: bytes | None,
    ) -> int:
        # urlkey and host are recomputed from url on read; callers always derive them from url.
        existing = self.find_doc(urlkey, source, capture_ts)
        if existing:
            return existing.id
        parts = {
            k: v
            for k, v in (
                ("text", text.encode() if text else None),
                ("md", markdown.encode() if markdown and markdown != text else None),
                ("raw", raw or None),
            )
            if v
        }
        refs = dict(zip(parts, self._put(list(parts.values())))) if parts else {}
        text_ref, md_ref, raw_ref = refs.get("text"), refs.get("md"), refs.get("raw")
        c = self._conn()
        cur = c.execute(
            "INSERT INTO docs (ukh,url,source,capture_ts,status,mime,digest,title,published_ts,lang,kind,"
            "text_ref,md_ref,raw_ref,text_len,indexed,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(ukh,capture_ts,source) DO NOTHING",
            (
                ukh(urlkey),
                url,
                source,
                capture_ts,
                status,
                mime,
                _dg_in(digest),
                title,
                published_ts,
                lang,
                kind,
                text_ref,
                md_ref,
                raw_ref,
                len(text),
                0 if text else 1,
                int(time.time()),
            ),
        )
        if cur.lastrowid and cur.rowcount:
            return cur.lastrowid
        return c.execute(
            "SELECT id FROM docs WHERE ukh=? AND capture_ts=? AND source=?", (ukh(urlkey), capture_ts, source)
        ).fetchone()[0]

    def insert_many(self, rows: list[dict]) -> int:
        """Bulk insert for ingestion. Text is compressed (in parallel) and appended to a pack *before* the
        transaction, so the SQLite write lock is held only for the row inserts."""
        texts = [r.pop("text") or "" for r in rows]
        nonempty = [i for i, t in enumerate(texts) if t]
        refs: list = [None] * len(texts)
        for i, ref in zip(nonempty, self._put([texts[i].encode() for i in nonempty])):
            refs[i] = ref
        prepared = []
        for r, text, ref in zip(rows, texts, refs):
            r.pop("markdown", None)
            prepared.append(
                (
                    ukh(r["urlkey"]),
                    r["url"],
                    r["source"],
                    r["capture_ts"],
                    r.get("status", 200),
                    r.get("mime"),
                    _dg_in(r.get("digest")),
                    r.get("title"),
                    r.get("published_ts"),
                    r.get("lang"),
                    r.get("kind", "html"),
                    ref if text else None,
                    len(text),
                    int(time.time()),
                )
            )
        c = self._conn()
        c.execute("BEGIN IMMEDIATE")
        try:
            before = c.total_changes
            c.executemany(
                "INSERT INTO docs (ukh,url,source,capture_ts,status,mime,digest,title,published_ts,lang,"
                "kind,text_ref,md_ref,raw_ref,text_len,indexed,created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,NULL,NULL,?,0,?) ON CONFLICT(ukh,capture_ts,source) DO NOTHING",
                prepared,
            )
            n = c.total_changes - before
            c.execute("COMMIT")
        except Exception:
            c.execute("ROLLBACK")
            raise
        return n

    def latest_digests(self, urlkeys) -> dict[str, tuple[int, str | None]]:
        """Latest stored version (capture_ts, digest) per urlkey."""
        out: dict[str, tuple[int, str | None]] = {}
        keys = list(urlkeys)
        c = self._conn()
        for i in range(0, len(keys), 500):
            chunk = [ukh(k) for k in keys[i : i + 500]]
            q = (
                "SELECT url, capture_ts, digest FROM docs d WHERE ukh IN (%s) AND capture_ts = "
                "(SELECT MAX(capture_ts) FROM docs WHERE ukh = d.ukh)"
            ) % ",".join("?" * len(chunk))
            for url, ts, dg in c.execute(q, chunk):
                out[make_urlkey(url)] = (ts, _dg_out(dg))
        return out

    def file_done(self, name: str) -> bool:
        return self._conn().execute("SELECT 1 FROM ingested_files WHERE name=?", (name,)).fetchone() is not None

    def mark_file(self, name: str, records: int, new_versions: int) -> None:
        c = self._conn()
        c.execute(
            "INSERT OR REPLACE INTO ingested_files VALUES (?,?,?,?)", (name, records, new_versions, int(time.time()))
        )
        c.commit()

    def pending(self, limit: int) -> list[DocRow]:
        rows = (
            self._conn()
            .execute(f"SELECT {_DOC_COLS} FROM docs WHERE indexed=0 ORDER BY id LIMIT ?", (limit,))
            .fetchall()
        )
        return [_row(r) for r in rows]

    def mark_indexed(self, ids: list[int]) -> None:
        c = self._conn()
        c.execute("BEGIN IMMEDIATE")
        c.executemany("UPDATE docs SET indexed=1 WHERE id=?", [(i,) for i in ids])
        c.execute("COMMIT")

    def get_bytes(self, ref: int | str | None) -> bytes | None:
        if ref is None:
            return None
        if isinstance(ref, int):
            return self.packs.get(ref)
        return self.blobs.get(ref)

    def text(self, row: DocRow) -> str:
        b = self.get_bytes(row.text_key)
        return b.decode("utf-8", "replace") if b else ""

    def markdown(self, row: DocRow) -> str:
        b = self.get_bytes(row.md_key)
        return b.decode("utf-8", "replace") if b else self.text(row)

    def stats(self) -> dict:
        # COUNT(*) scans every row (~100 s at 206M docs). Rows are only appended, so max(id) is the doc count up to
        # rare skipped ids; the pending count uses the partial index docs_pending.
        c = self._conn()
        total = c.execute("SELECT MAX(id) FROM docs").fetchone()[0]
        pending = c.execute("SELECT COUNT(*) FROM docs WHERE indexed = 0").fetchone()[0]
        return {"docs_approx": total or 0, "pending_index": pending or 0}

    def coverage(self) -> dict:
        """Capture-time span of the bulk-ingested corpus: the largest source (docs cached on demand from
        live archives would otherwise stretch the span). One full scan; callers cache it."""
        rows = (
            self._conn()
            .execute(
                "SELECT source, MIN(capture_ts), MAX(capture_ts), COUNT(*) FROM docs GROUP BY source ORDER BY 4 DESC"
            )
            .fetchall()
        )
        if not rows:
            return {}
        src, lo, hi, n = rows[0]
        return {"source": src, "from_ts": lo, "to_ts": hi, "docs": n}

    async def run(self, fn, *a, **kw):
        return await asyncio.to_thread(fn, *a, **kw)
