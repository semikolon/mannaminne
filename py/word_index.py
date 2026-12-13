"""The word half of a search, from a ranked index on this machine (SQLite FTS5).

Why it exists (2026-12-12): Postgres ranks a word by opening every row that holds it, and the word
lists and texts sit compressed beside the table. One common word read about 20,000 pages, a question
ran up to twelve such queries, and only the first 5,000 matches of a word were looked at. So a
first-time question took 5 to 12 seconds and still was not exhaustive. Here the rank is computed from
the index itself: every match is ranked, a rare word weighs more than a common one (BM25), and a
whole question is one query.

What it holds: every chunk outside mail, 871,634 rows when it was first built. Mail keeps
the Postgres path, so a search that covers mail never comes here.

It is a copy, so it can be wrong in one way only, by being behind. `sync` compares every row's key
with Postgres and repairs the difference, so a missed run heals at the next one and deleting the file
only costs a rebuild (about a minute). An ingest marks the copy as behind before it writes and clears
the mark when the copy is repaired; a mark older than BEHIND_MAX sends searches back to Postgres and
says so on stderr.
"""
from __future__ import annotations

import fcntl
import os
import sqlite3
import time
from pathlib import Path

PATH = Path(os.environ.get("MANNAMINNE_WORD_INDEX")
            or os.path.expanduser("~/.local/share/mannaminne/words.db"))
#: Kinds that are not copied here. A search covering any of them uses Postgres for its words.
NOT_HERE = ("email",)
BEHIND_MAX = 3 * 3600.0
TITLE_WEIGHT = 1.0
#: Raised when the table's form changes, so a copy of the older form is rebuilt instead of read wrongly.
#: 2: word positions are kept (detail=full). Without them SQLite's bm25 is 0 for every row, so nothing is ranked.
FORM = "2"
_KEY = "md5(concat_ws('|', content_hash, updated, created, project, title))"


def _mark(path: Path) -> Path:
    return path.with_suffix(".behind")


def mark_behind(path: Path | None = None) -> None:
    """Called before an ingest writes: from now on Postgres may hold something this copy does not."""
    path = path or PATH
    if path.exists() and not _mark(path).exists():
        _mark(path).write_text(str(time.time()))


def why_not(path: Path | None = None, now: float | None = None) -> str | None:
    """Why this copy must not answer, or None when it may."""
    path = path or PATH
    if os.environ.get("MANNAMINNE_WORD_INDEX_OFF") == "1":
        return "switched off"
    if not path.exists():
        return "not built (run: mannaminne sync-words)"
    try:
        db = _open(path)
        try:
            if _form(db) != FORM:
                return "of an older form (run: mannaminne sync-words)"
        finally:
            db.close()
    except sqlite3.Error as e:
        return f"unreadable ({e})"
    try:
        since = float(_mark(path).read_text())
    except FileNotFoundError:
        return None
    except Exception:
        since = 0.0
    behind = (now or time.time()) - since
    return f"behind for {behind / 3600:.1f} hours" if behind > BEHIND_MAX else None


def covers(scope, exclude) -> bool:
    """True when every kind the search covers is in this copy."""
    if scope:
        return not set(scope) & set(NOT_HERE)
    return set(NOT_HERE) <= set(exclude or ())


def _open(path: Path, write: bool = False) -> sqlite3.Connection:
    if write:
        db = sqlite3.connect(path, timeout=60)
        db.executescript("PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL; PRAGMA cache_size=-100000;")
        return db
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    db.execute("PRAGMA cache_size=-50000")
    return db


def _schema(db: sqlite3.Connection) -> None:
    db.executescript("""
        CREATE TABLE IF NOT EXISTS c(n INTEGER PRIMARY KEY, id TEXT UNIQUE, kind TEXT, project TEXT,
                                     title TEXT, created TEXT, updated TEXT, key TEXT);
        CREATE VIRTUAL TABLE IF NOT EXISTS w USING fts5(title, text, content='', contentless_delete=1,
                                     detail='full', tokenize="unicode61 remove_diacritics 0");
        CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
    """)


def _form(db: sqlite3.Connection) -> str | None:
    try:
        row = db.execute("SELECT v FROM meta WHERE k='form'").fetchone()
        return row[0] if row else None
    except sqlite3.Error:
        return None


def sync(conn, path: Path | None = None, batch: int = 2000) -> dict:
    """Make the copy equal to Postgres. `conn` is a psycopg connection; nothing is written to it."""
    path = path or PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_suffix(".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        started = time.time()
        db = _open(path, write=True)
        if _form(db) != FORM:   # another form, or a new file: start from nothing
            db.close()
            for old in (path, Path(f"{path}-wal"), Path(f"{path}-shm")):
                old.unlink(missing_ok=True)
            db = _open(path, write=True)
        try:
            _schema(db)
            db.execute("INSERT OR REPLACE INTO meta VALUES('form',?)", (FORM,))
            first = db.execute("SELECT count(*) FROM c").fetchone()[0] == 0
            db.execute("CREATE TEMP TABLE r(id TEXT PRIMARY KEY, key TEXT) WITHOUT ROWID")
            with conn.cursor(name="words_keys") as cur:
                cur.itersize = 20000
                cur.execute(f"SELECT id, {_KEY} FROM chunks WHERE source_kind <> ALL(%s)", [list(NOT_HERE)])
                while rows := cur.fetchmany(20000):
                    db.executemany("INSERT OR REPLACE INTO r VALUES(?,?)", rows)
            held = db.execute("SELECT count(*) FROM r").fetchone()[0]
            if not held and not first:
                raise RuntimeError("Postgres returned no rows; the copy is left as it was")
            gone = [n for (n,) in db.execute(
                "SELECT c.n FROM c LEFT JOIN r ON r.id=c.id WHERE r.id IS NULL OR r.key<>c.key")]
            db.executemany("DELETE FROM w WHERE rowid=?", ((n,) for n in gone))
            db.executemany("DELETE FROM c WHERE n=?", ((n,) for n in gone))
            new = [i for (i,) in db.execute("SELECT r.id FROM r LEFT JOIN c ON c.id=r.id WHERE c.id IS NULL")]
            top = db.execute("SELECT coalesce(max(n),0) FROM c").fetchone()[0]
            with conn.cursor() as cur:
                for start in range(0, len(new), batch):
                    cur.execute(f"SELECT id,source_kind,project,title,created,updated,{_KEY},text FROM chunks "
                                "WHERE source_kind <> ALL(%s) AND id = ANY(%s)",
                                [list(NOT_HERE), new[start:start + batch]])
                    for r in cur.fetchall():
                        top += 1
                        db.execute("INSERT INTO c VALUES(?,?,?,?,?,?,?,?)", (top, *r[:7]))
                        db.execute("INSERT INTO w(rowid,title,text) VALUES(?,?,?)", (top, r[3] or "", r[7] or ""))
            if first:
                db.execute("INSERT INTO w(w) VALUES('optimize')")
            db.execute("INSERT OR REPLACE INTO meta VALUES('synced_at',?)", (str(started),))
            db.commit()
            conn.rollback()   # reading is all this did; end the read transaction
            _mark(path).unlink(missing_ok=True)
            return {"rows": held, "removed_or_changed": len(gone), "added": len(new),
                    "seconds": round(time.time() - started, 1)}
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()


def _filter(scope, projects, exclude):
    where, params = [], []
    for column, values, op in (("kind", scope, "IN"), ("kind", exclude, "NOT IN"), ("project", projects, "IN")):
        if values:
            where.append(f" AND c.{column} {op} ({','.join('?' * len(values))})")
            params += list(values)
    return "".join(where), params


#: How many of the best matches one shared pass looks at before it deals them out to several searches.
ONE_PASS = 3000


def _expr(terms, every, prefix_from) -> str:
    return (" AND " if every else " OR ").join(
        f'"{t}"*' if prefix_from and len(t) >= prefix_from else f'"{t}"' for t in terms)


def _hold_to(db: sqlite3.Connection, deadline: float | None) -> None:
    """Past `deadline` (time.monotonic) the query under way ends with an sqlite3.OperationalError, *interrupted*."""
    if deadline is not None:
        db.set_progress_handler(lambda: time.monotonic() > deadline, 20000)


def search(terms: list[str], every: bool, limit: int, scope=None, projects=None, exclude=None,
           prefix_from: int = 0, path: Path | None = None, deadline: float | None = None) -> list[tuple]:
    """(id, kind, project, title, created, updated) of the best matches, best first, every match ranked.

    `every`: a chunk must hold all the terms; otherwise any of them. `prefix_from`: a term at least this
    long also matches words it begins (Swedish builds words by joining them); 0 means whole words only."""
    if not terms:
        return []
    where, params = _filter(scope, projects, exclude)
    db = _open(path or PATH)
    _hold_to(db, deadline)
    try:
        return db.execute(
            f"SELECT c.id,c.kind,c.project,c.title,c.created,c.updated FROM w JOIN c ON c.n=w.rowid "
            f"WHERE w MATCH ?{where} ORDER BY bm25(w,?,1.0) LIMIT ?",
            [_expr(terms, every, prefix_from), *params, TITLE_WEIGHT, limit]).fetchall()
    finally:
        db.close()


def search_many(terms: list[str], every: bool, limit: int, sets: list[tuple], prefix_from: int = 0,
                path: Path | None = None, deadline: float | None = None) -> list[list[tuple]]:
    """`search` for several (scope, projects, exclude) at once: the words are ranked one time and the best ONE_PASS
    matches dealt out. A narrow search that gets too few of them that way is asked on its own.

    The pass reads the word table alone and looks up the rows it kept afterwards. Joining every match to its row first,
    as `search` must when the scope is narrow, is what took the time: 0.42 s against 0.19 for a question of his with
    200,000 matches, and SQLite's own `ORDER BY rank` took 0.32 (30 questions, the same order in all, 2026-12-13)."""
    def alone(one):
        return search(terms, every, limit, *one, prefix_from=prefix_from, path=path, deadline=deadline)
    if not terms:
        return [[] for _ in sets]
    if len(sets) == 1 and (sets[0][0] or sets[0][1]):
        return [alone(sets[0])]
    db = _open(path or PATH)
    _hold_to(db, deadline)
    try:
        top = [n for (n,) in db.execute("SELECT rowid FROM w WHERE w MATCH ? ORDER BY bm25(w,?,1.0) LIMIT ?",
                                        [_expr(terms, every, prefix_from), TITLE_WEIGHT, ONE_PASS])]
        rows = {r[0]: r[1:] for r in db.execute(
            f"SELECT n,id,kind,project,title,created,updated FROM c WHERE n IN ({','.join('?' * len(top))})", top)}
    finally:
        db.close()
    best = [rows[n] for n in top if n in rows]
    out = []
    for scope, projects, exclude in sets:
        kept = [r for r in best if (not scope or r[1] in scope) and (not exclude or r[1] not in exclude)
                and (not projects or r[2] in projects)][:limit]
        out.append(kept if len(kept) == limit or len(top) < ONE_PASS else alone((scope, projects, exclude)))
    return out
