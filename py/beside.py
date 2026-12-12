"""Which documents lie beside a whole text, piece by piece.

A search takes one question. A text being written makes many statements, and the document that bears on the ninth of
them is lost when the text is searched as one question: on the case this was built for (2026-12-12), a comparison of 21
short lines, the missing document came 22nd for the whole text and first or second when its lines were searched one by one.

`mannaminne beside` reads {"pieces": [...], "projects": [...], "may_leave": false} on stdin and prints one JSON object:

  {"asked": 21, "answered": 21, "hits": [{"piece": 0, "docs": [["doc:proj:docs/a.md", 0.61], ...]}, ...]}

Each piece is embedded and its nearest passages found; a document stands once per piece, at its best passage. With
`--within SECONDS` it answers with the pieces it reached. They are taken spread over the text, so what is left out
when time runs short is every other line and never the second half. `answered` says how many were reached.

`may_leave` says that the pieces may be embedded outside the house (a text that is published anyway). They then go to
`MANNAMINNE_SPARE_EMBED_URL` where one is set, many at once, and leave the search's own embedder free.
"""
from __future__ import annotations

import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor

PASSAGES = 60          # nearest passages looked at for a piece
CONNECTIONS = 3


def spread(n: int) -> list[int]:
    """0..n-1 in an order whose every beginning is spread over the whole range."""
    return sorted(range(n), key=lambda i: (i * 0.6180339887498949) % 1.0)


def documents(rows) -> list:
    """(document id, similarity), each document once, at its best passage. A passage's id ends in #number."""
    best = {}
    for pid, sem in rows:
        best.setdefault(pid.rsplit("#", 1)[0], round(float(sem), 3))
    return [[d, s] for d, s in best.items()]


def beside(pieces, projects=None, within=None, embed=None, connect=None, may_leave=False) -> dict:
    import mannaminne as m
    spare = may_leave and m.SPARE_EMBED_URL and not m.EXPLICIT_EMBED_URL

    def elsewhere(texts, left):
        try:
            return m._post_embed(m.SPARE_EMBED_URL, [m._embed_query_text(t) for t in texts], min(10.0, left or 10.0))
        except Exception:                               # nobody there: the ordinary way
            return ordinary(texts, left)

    ordinary = embed or (lambda texts, left: m._embed_batch([m._embed_query_text(t) for t in texts], for_query=True, within=left))
    embed = elsewhere if spare else ordinary
    size = 4 * m.EMBED_BATCH_SIZE if spare else m.EMBED_BATCH_SIZE
    connect = connect or m.load_conn
    deadline = None if within is None else time.monotonic() + within
    scope, params = " AND source_kind='doc'", []
    if projects:
        scope += " AND project = ANY(%s)"
        params.append(list(projects))
    sql = (f"SELECT id, 1-(embedding<=>%s::vector) FROM chunks WHERE embedding IS NOT NULL{scope} "
           f"ORDER BY {m.HALFVEC_ORDER}<=>%s::halfvec({m.EMBED_DIM}) LIMIT {PASSAGES}")
    free = []

    def nearest(i, vec):
        try:
            conn = free.pop()
        except IndexError:
            conn = connect()
        try:
            cur = conn.cursor()
            cur.execute(f"SET LOCAL hnsw.ef_search = {m.HNSW_EF_SEARCH}")
            cur.execute("SET LOCAL hnsw.iterative_scan = relaxed_order")
            return {"piece": i, "docs": documents(m._timed(cur, sql, [vec, *params, vec], deadline))}
        except m._OutOfTime:
            return None
        finally:
            free.append(conn)

    def left():
        return None if deadline is None else max(0.0, deadline - time.monotonic())

    order, waiting, hits = spread(len(pieces)), [], []
    pool, embedder = ThreadPoolExecutor(CONNECTIONS), ThreadPoolExecutor(1)
    try:
        for k in range(0, len(order), size):
            if deadline is not None and left() < 0.3:
                break
            batch = order[k:k + size]
            # waited for and never longer than is left: a busy embedder is tried at several addresses in turn
            vecs = embedder.submit(embed, [pieces[i] for i in batch], left()).result(timeout=left())
            waiting += [pool.submit(nearest, i, m._vec(v)) for i, v in zip(batch, vecs)]
    except Exception as e:                               # no embedder, or no time left for it: what was reached stands
        print(f"(beside: {type(e).__name__} {e})", file=sys.stderr)
    for w in waiting:
        try:
            hits.append(w.result(timeout=None if deadline is None else left() + 0.2))
        except Exception as e:
            print(f"(beside: {type(e).__name__} {e})", file=sys.stderr)
    hits = [h for h in hits if h]
    pool.shutdown(wait=False, cancel_futures=True)
    embedder.shutdown(wait=False, cancel_futures=True)
    return {"asked": len(pieces), "answered": len(hits), "hits": sorted(hits, key=lambda h: h["piece"])}


def main(within=None) -> None:
    ask = json.load(sys.stdin)
    print(json.dumps(beside(ask["pieces"], ask.get("projects"), within, may_leave=bool(ask.get("may_leave"))), ensure_ascii=False), flush=True)
    sys.stderr.flush()
    os._exit(0)                      # a thread still waiting for the embedder would keep the process, and who waits for it
