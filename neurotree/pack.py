"""The index a question needs, laid out once per index run so a question only reads it: the arrays attend.load()
derives from nodes, scores, events and edges (table `pack`), and the embedding matrix in one piece. Names, paths and
summaries stay in `nodes` and are looked up for the few nodes an answer mentions.

attend.load() stays the one definition of what the arrays hold: the pack is its result, written down."""
from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

import numpy as np

VERSION = 1  # bump when attend.load() changes what the arrays hold: an older pack is then ignored
SCHEMA = "CREATE TABLE IF NOT EXISTS pack(name TEXT PRIMARY KEY, dtype TEXT NOT NULL, v BLOB NOT NULL)"
ARRAYS = ("level", "parent", "project", "unit", "fact_ts", "noise", "structure", "ev_item", "ev_ts", "ev_w", "ev_att",
          "first_ts")


def write(store, rowids=(), vecs=None) -> None:
    """Packs the finished database behind `store` (nodes, scores, events and edges are all written); vecs holds the
    embedding (float16) of each node in `rowids`."""
    from . import attend
    store.commit()
    ix = attend.load(store.path, vectors=False)
    kinds = sorted(set(ix.kind))
    code = {k: c for c, k in enumerate(kinds)}
    imp = list(ix.imports.items())
    arrays = {name: getattr(ix, name) for name in ARRAYS}
    arrays["rowid"] = np.fromiter(ix.rowid, dtype=np.int64, count=len(ix.rowid))
    arrays["kind"] = np.fromiter((code[k] for k in ix.kind), dtype=np.int8, count=len(ix.kind))
    arrays["imp_from"] = np.array([f for f, _ in imp], dtype=np.int32)
    arrays["imp_len"] = np.array([len(to) for _, to in imp], dtype=np.int32)
    arrays["imp_to"] = np.array([t for _, to in imp for t in to], dtype=np.int32)
    if vecs is not None and len(vecs) == len(ix.rowid):
        order = np.argsort(rowids)
        arrays["vecs"] = vecs if (order[1:] > order[:-1]).all() else vecs[order]
    ix.db.close()
    groups = list({id(g): g for g in ix.copy_of.values()}.values())
    head = {"version": VERSION, "kinds": kinds, "roots": ix.project_roots, "copies": groups}
    db = store.db
    db.execute(SCHEMA)
    db.execute("DELETE FROM pack")
    db.execute("INSERT INTO pack VALUES('head', 'json', ?)", (json.dumps(head).encode(),))
    db.executemany("INSERT INTO pack VALUES(?,?,?)", ((n, a.dtype.str, a.tobytes()) for n, a in arrays.items()))


class _Column:
    """One text column of `nodes`, read per node on first use; reads like the list or dict it stands for."""

    def __init__(self, db, rowids, sql: str):
        self.db, self.rowids, self.sql, self.seen = db, rowids, f"SELECT {sql} FROM nodes WHERE rowid=?", {}

    def __getitem__(self, i):
        i = int(i)
        if i not in self.seen:
            self.seen[i] = self.db.execute(self.sql, (int(self.rowids[i]),)).fetchone()[0]
        return self.seen[i]

    def get(self, i, default=None):
        return self[i] or default

    def __len__(self):
        return len(self.rowids)


class _RowIds:
    """rowid -> node index (rowids ascend, so a binary search)."""

    def __init__(self, rowids):
        self.rowids = rowids

    def get(self, r, default=None):
        i = int(np.searchsorted(self.rowids, r))
        return i if i < len(self.rowids) and self.rowids[i] == r else default

    def __contains__(self, r):
        return self.get(r) is not None

    def __getitem__(self, r):
        i = self.get(r)
        if i is None:
            raise KeyError(r)
        return i


class _Imports:
    """node index -> its import neighbours, in the order attend.load() has them."""

    def __init__(self, src, length, dst):
        self.at = {f: i for i, f in enumerate(src.tolist())}
        self.end, self.length, self.dst = np.cumsum(length), length, dst

    def get(self, f, default=None):
        i = self.at.get(f)
        return default if i is None else self.dst[self.end[i] - self.length[i]:self.end[i]].tolist()


def vectors_of(db: sqlite3.Connection, n: int):
    """The embedding matrix, one row per node in rowid order, or None."""
    try:
        row = db.execute("SELECT dtype, v FROM pack WHERE name='vecs'").fetchone()
    except sqlite3.OperationalError:
        return None
    return np.frombuffer(row[1], dtype=np.dtype(row[0])).reshape(n, -1).astype(np.float32) if row else None


def read(db: sqlite3.Connection, db_path, vectors: bool):
    """-> an attend.Index backed by the pack, or None when this database has none (built by an older version)."""
    from .attend import Index
    try:
        row = db.execute("SELECT v FROM pack WHERE name='head'").fetchone()
    except sqlite3.OperationalError:
        return None
    head = json.loads(row[0]) if row else {}
    if head.get("version") != VERSION:
        return None
    a = {name: np.frombuffer(v, dtype=np.dtype(dtype)) for name, dtype, v in
         db.execute("SELECT name, dtype, v FROM pack WHERE name NOT IN ('head', 'vecs')")}
    n = len(a["rowid"])
    if db.execute("SELECT max(rowid) FROM nodes").fetchone()[0] != a["rowid"][-1]:
        return None
    names = np.array(head["kinds"], dtype=object)
    return Index(db=db, path=str(db_path), built_at=os.path.getmtime(db_path), ids=_Column(db, a["rowid"], "id"),
                 label=_Column(db, a["rowid"], "label"), paths=_Column(db, a["rowid"], "path"),
                 summary=_Column(db, a["rowid"], "json_extract(meta, '$.summary')"), kind=names[a["kind"]],
                 rowid=_RowIds(a["rowid"]), by_id=None, imports=_Imports(a["imp_from"], a["imp_len"], a["imp_to"]),
                 file_sessions=None, session_files=None, project_roots=[tuple(r) for r in head["roots"]],
                 copy_of={i: g for g in head["copies"] for i in g},
                 vecs=vectors_of(db, n) if vectors else None, **{name: a[name] for name in ARRAYS})
