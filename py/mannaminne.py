#!/usr/bin/env python3
"""mannaminne v2 — full-corpus search over the personal life-corpus, backed by
Postgres + pgvector.

Sources (fully chunked, no truncation): CC session transcripts (noise-filtered),
project/infra docs, Facebook Messenger, AI-chat archives (ChatGPT + Claude),
Simplenote notes. Postgres FTS (tsvector + trigram) is the guaranteed
keyword layer; pgvector (Qwen3-Embedding-4B, Z4-first with Darwin fallback) is
the semantic layer.

Subcommands:
  ingest   discover + chunk + upsert all sources (incremental, hash-based)
  embed    fill NULL embeddings via the Darwin embedder (concurrent)
  search   hybrid keyword + semantic query
  stats    per-source counts + embedding coverage

Aliases (argv0): `ccsearch` scopes to CC sources (session+doc); `minne` /
`mannaminne` search everything. Conn read from ~/.config/mannaminne/db.env.
Design: ~/dotfiles/docs/personal_archives_semantic_search_2026_06_10.md § v2.
"""
from __future__ import annotations
import os, sys, json, glob, hashlib, argparse, concurrent.futures, time, urllib.request, urllib.error, subprocess
import math, re, email, shutil, html as _htmllib
from email import policy as _emailpolicy
import email.utils as _emailutils
from pathlib import Path

HOME = os.path.expanduser("~")

def _env_int(name: str, default: int, min_value: int = 1) -> int:
    try:
        return max(min_value, int(os.environ.get(name, str(default))))
    except ValueError:
        return default

def _env_float(name: str, default: float, min_value: float = 0.1) -> float:
    try:
        return max(min_value, float(os.environ.get(name, str(default))))
    except ValueError:
        return default

EXPLICIT_EMBED_URL = os.environ.get("MANNAMINNE_EMBED_URL")
Z4_EMBED_URL = os.environ.get("MANNAMINNE_Z4_EMBED_URL", "http://127.0.0.1:8081/v1/embeddings")
DARWIN_EMBED_URL = os.environ.get("MANNAMINNE_DARWIN_EMBED_URL", "http://192.168.4.1:8080/v1/embeddings")
#: A typed search goes to the Mac's embed-gateway first: it asks Darwin and, when Darwin has not answered in
#: 300 ms, a hosted copy of the same model too (his word 2026-11-30; ~/.local/bin/embed-gateway). Only the
#: query text: embedding the index never uses it. Empty turns it off.
QUERY_EMBED_URL = os.environ.get("MANNAMINNE_QUERY_EMBED_URL", "http://127.0.0.1:8090/query/v1/embeddings")
#: Work that does not have to wait in the search's line, for texts whose sender says they may leave the house
#: (`beside` with "may_leave": true). Empty turns it off, and such texts then go the ordinary way.
SPARE_EMBED_URL = os.environ.get("MANNAMINNE_SPARE_EMBED_URL", "")
EMBED_URL = EXPLICIT_EMBED_URL or Z4_EMBED_URL
EMBED_MODEL = os.environ.get("MANNAMINNE_EMBED_MODEL", "qwen3-embedding-4b")
EMBED_DIM = _env_int("MANNAMINNE_EMBED_DIM", 1024)  # 8B native=4096; MRL-truncatable to 1024
EMBED_TIMEOUT = _env_float("MANNAMINNE_EMBED_TIMEOUT", 45.0)
EMBED_PROBE_TIMEOUT = _env_float("MANNAMINNE_EMBED_PROBE_TIMEOUT", 5.0)
# Interactive QUERY embed fast-fails the usually-dead Z4 accelerator: "it works
# within ~1s or it won't." (Batch embed keeps the longer 5s probe for throughput.)
QUERY_PROBE_TIMEOUT = _env_float("MANNAMINNE_QUERY_PROBE_TIMEOUT", 1.0)
EMBED_BATCH_SIZE = _env_int("MANNAMINNE_EMBED_BATCH_SIZE", 4)
EMBED_WORKERS = _env_int("MANNAMINNE_EMBED_WORKERS", 2)
EMBED_SELECT_LIMIT = _env_int("MANNAMINNE_EMBED_SELECT_LIMIT", 500)
EMBED_MAX_CHARS = _env_int("MANNAMINNE_EMBED_MAX_CHARS", 750)
# Embedding real session/doc text on the Darwin GTX 1650 runs at ~2 chunks/sec
# (a 4B model, no tensor cores). The Z4 RTX A4000 is ~5-15x faster but is only
# intermittently available. Two knobs keep nightly runs polite + resumable:
#   - EMBED_MAX_SECONDS: stop after a time budget (loop commits per select-batch,
#     so progress persists and the next run resumes). 0 = unlimited (manual runs).
#   - Z4_COOLDOWN_SECS: after the Z4 tunnel fails, skip re-probing it this long.
EMBED_MAX_SECONDS = _env_float("MANNAMINNE_EMBED_MAX_SECONDS", 0.0, min_value=0.0)
Z4_COOLDOWN_SECS = _env_int("MANNAMINNE_Z4_COOLDOWN_SECS", 1800)
Z4_COOLDOWN_FILE = os.path.join(HOME, ".cache/mannaminne/z4-cooldown")
CHUNK_SIZE = _env_int("MANNAMINNE_CHUNK_SIZE", 750)          # chars (~250 tokens for prose)
CHUNK_OVERLAP = _env_int("MANNAMINNE_CHUNK_OVERLAP", 80)     # keeps boundary needles visible
MAX_CHUNKS = _env_int("MANNAMINNE_MAX_CHUNKS", 400)          # per non-doc source object
MAX_DOC_CHUNKS = _env_int("MANNAMINNE_MAX_DOC_CHUNKS", 1200)
#: A session is cut whole (2026-12-11): at MAX_CHUNKS a session's rows held only its first ~270,000
#: characters, so 85 of 884 indexed sessions could not be searched past that point. The largest on the
#: live disk then was 1.2 M characters, about 1,800 pieces; this bound only stops a runaway.
MAX_SESSION_CHUNKS = _env_int("MANNAMINNE_MAX_SESSION_CHUNKS", 20000)
SEARCH_KEYWORD_LIMIT = _env_int("MANNAMINNE_SEARCH_KEYWORD_LIMIT", 80)
SEARCH_SEMANTIC_LIMIT = _env_int("MANNAMINNE_SEARCH_SEMANTIC_LIMIT", 80)
SEARCH_EXACT_MAX_TERMS = _env_int("MANNAMINNE_SEARCH_EXACT_MAX_TERMS", 5)
SEARCH_SOFT_TERM_LIMIT = _env_int("MANNAMINNE_SEARCH_SOFT_TERM_LIMIT", 12)
SEARCH_SOFT_PER_TERM_LIMIT = _env_int("MANNAMINNE_SEARCH_SOFT_PER_TERM_LIMIT", 12)
HNSW_EF_SEARCH = _env_int("MANNAMINNE_HNSW_EF_SEARCH", 100)
RRF_K = _env_int("MANNAMINNE_RRF_K", 60)
# Recency signal: on the PROJECT RECORD (docs/sessions/commits/code) a newer hit
# on the same topic usually SUPERSEDES an older one (the brf-auto flip-flop trap:
# a June "reading is the gap" doc sitting two lines from the July "routing
# dominates" refutation). A small additive recency term edges newer above older
# when relevance is near-tied, WITHOUT overriding a strong relevance gap. Applied
# ONLY to the project-record kinds — the life-corpus (2014 emails, old notes)
# must stay findable, so recency is deliberately NOT applied there. Layer-3
# tunable per *Architecture vs parameters* (observe misses, tune without code).
RECENCY_WEIGHT = _env_float("MANNAMINNE_RECENCY_WEIGHT", 0.05, min_value=0.0)
RECENCY_WINDOW_DAYS = _env_float("MANNAMINNE_RECENCY_WINDOW_DAYS", 730.0, min_value=1.0)
_PROJECT_RECORD_KINDS = {"doc", "session", "git_commit", "code", "said"}
QUERY_INSTRUCTION = os.environ.get(
    "MANNAMINNE_QUERY_INSTRUCTION",
    "Given a personal archive search query, retrieve relevant passages, notes, docs, sessions, tasks, or messages that answer it.",
)
_EMBED_URL_CACHE = None

# --- DB ---------------------------------------------------------------------

def load_conn(within=None):
    """`within`: seconds to wait for the server (the driver takes 2 for the least). Connection from ~/.config/mannaminne/db.env, with the environment taking
    precedence for each key. The override exists so a run can be pointed at a
    scratch database (MANNAMINNE_PG_DB=mannaminne_probe …) without editing the
    live config — which is how the per-file incremental ingest was verified
    end-to-end before it was trusted with the real index (2026-09-05)."""
    env = {}
    p = Path(HOME) / ".config/mannaminne/db.env"
    for line in p.read_text().splitlines():
        if "=" in line and not line.startswith("#"):
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip()
    for k in ("MANNAMINNE_PG_HOST", "MANNAMINNE_PG_PORT", "MANNAMINNE_PG_DB",
              "MANNAMINNE_PG_USER", "MANNAMINNE_PG_PASSWORD"):
        if os.environ.get(k):
            env[k] = os.environ[k]
    import psycopg
    return psycopg.connect(
        host=env["MANNAMINNE_PG_HOST"], port=env["MANNAMINNE_PG_PORT"],
        dbname=env["MANNAMINNE_PG_DB"], user=env["MANNAMINNE_PG_USER"],
        password=env["MANNAMINNE_PG_PASSWORD"], connect_timeout=10 if within is None else max(2, math.ceil(within)),
    )

# --- helpers ----------------------------------------------------------------

def fix_mojibake(s: str) -> str:
    """Reverse FB's double-encoded UTF-8 (latin1→utf8 reinterpret)."""
    try:
        if all(ord(c) < 256 for c in s):
            return s.encode("latin1").decode("utf8")
    except (UnicodeDecodeError, UnicodeEncodeError):
        pass
    return s

def chunk(text: str, size: int = CHUNK_SIZE, overlap: int = CHUNK_OVERLAP,
          max_chunks: int = MAX_CHUNKS):
    text = text.strip()
    if not text:
        return
    n = len(text)
    step = max(1, size - overlap)
    i = idx = 0
    while i < n and idx < max_chunks:
        yield idx, text[i:i + size]
        i += step
        idx += 1

#: What a prompt holds that he did not type: the app's marker for the message he answers or attaches
#: (`<!-- reply 2 -->`, `<!-- attach -->`), and an attached file's path.
_SAID_MARKER = re.compile(r"<!--\s*(?:reply|attach)\b[^>]*-->")
_SAID_ATTACHMENT = re.compile(r'@"[^"]+"')
SAID_MIN_PARAGRAPH = 200

def _his_words(text: str) -> str:
    """His message without what he did not type (2026-12-11): the lines it quotes from the message he
    answers (lines starting with `>`, outside code fences, where `>` can be a shell prompt he pasted),
    the app's reply and attach markers, and attached file paths. In one 18-day session 37 of the 131 KB
    of what he sent was quoted from Claude. The title of a `said` row is taken from this text too, so a
    hit never shows Claude's words as his."""
    out, fence = [], False
    for line in text.splitlines():
        line = _SAID_ATTACHMENT.sub("", _SAID_MARKER.sub("", line))
        st = line.lstrip()
        if st.startswith("```"):
            fence = not fence
        if not fence and st.startswith(">"):
            continue
        out.append(line)
    return re.sub(r"\n\s*\n(\s*\n)+", "\n\n", "\n".join(out)).strip()

def chunk_said(text: str, size: int = CHUNK_SIZE, overlap: int = CHUNK_OVERLAP,
               max_chunks: int = MAX_CHUNKS):
    """His prompt cut at his own paragraphs (2026-10-25). Fixed 750-character windows cut a prompt
    mid-word and mixed its topics, so a one-line request inside a long message barely moved the
    window's vector: a search for his walkthrough requests found about half of them in its top 20.
    What he did not type is dropped first (_his_words). Paragraphs shorter than SAID_MIN_PARAGRAPH
    join the next one; a paragraph longer than `size` falls back to the window chunker."""
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", _his_words(text)) if p.strip()]
    pieces, buf = [], ""
    for p in paragraphs:
        if buf and len(buf) + len(p) + 2 > size:
            pieces.append(buf)
            buf = ""
        buf = f"{buf}\n\n{p}" if buf else p
        if len(buf) >= SAID_MIN_PARAGRAPH:
            pieces.append(buf)
            buf = ""
    if buf:
        if pieces and len(pieces[-1]) + len(buf) + 2 <= size:
            pieces[-1] = f"{pieces[-1]}\n\n{buf}"
        else:
            pieces.append(buf)
    idx = 0
    for piece in pieces:
        windows = [piece] if len(piece) <= size else [c for _, c in chunk(piece, size, overlap)]
        for w in windows:
            if idx >= max_chunks:
                return
            yield idx, w
            idx += 1

def _single_chunk(text: str):
    """Chunker that yields the whole text as ONE chunk (idx 0). Used for git
    commit messages — per code-retrieval research a commit message is a single
    semantic unit and must NOT be split into char windows. FTS stores the full
    text; the embed step head-truncates the vector (EMBED_MAX_CHARS), which is
    fine because the subject + head of the body carries the signal."""
    text = text.strip()
    if text:
        yield 0, text

_MD_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*$")

def chunk_markdown(text: str, size: int = CHUNK_SIZE, overlap: int = CHUNK_OVERLAP,
                   max_chunks: int = MAX_DOC_CHUNKS):
    """Heading-aware markdown chunks. Each section chunk carries its heading path
    so semantic search can hit a subsection even when the chunk starts mid-body."""
    text = text.strip()
    if not text:
        return

    headings: list[str] = []
    section_lines: list[str] = []
    emitted = 0

    def emit_section(path: list[str], lines: list[str]):
        body = "\n".join(lines).strip()
        if not body:
            return
        prefix = " > ".join(path)
        prefix_block = f"Heading: {prefix}\n\n" if prefix else ""
        body_size = max(200, size - len(prefix_block))
        for _, ch in chunk(body, size=body_size, overlap=overlap, max_chunks=max_chunks):
            yield f"{prefix_block}{ch}" if prefix_block else ch

    for line in text.splitlines():
        m = _MD_HEADING.match(line)
        if m:
            for ch in emit_section(headings, section_lines):
                if emitted >= max_chunks:
                    return
                yield emitted, ch
                emitted += 1
            level = len(m.group(1))
            title = m.group(2).strip().strip("#").strip()
            headings = headings[:level - 1] + [title]
            section_lines = [line]
        else:
            section_lines.append(line)
    for ch in emit_section(headings, section_lines):
        if emitted >= max_chunks:
            return
        yield emitted, ch
        emitted += 1

def h(s: str) -> str:
    return hashlib.sha1(s.encode("utf-8", "replace")).hexdigest()[:16]

# --- source discovery (yields chunk rows) -----------------------------------
# Each row: (id, source_kind, source_id, chunk_idx, project, title, text, created, updated, content_hash)

def _rows(source_kind, source_id, project, title, full, created, chunker=chunk, updated=None):
    title = (title or "").replace("\x00", "")          # Postgres text rejects NUL (0x00)
    upd = updated or created                            # floor: last-known-update >= created
    for idx, ch in chunker(full):
        ch = ch.replace("\x00", "")
        yield (f"{source_id}#{idx}", source_kind, source_id, idx, project,
               title, ch, created, upd, h(ch))


_DOC_DATE_RE = re.compile(r"(20\d{2})[-_](\d{2})[-_](\d{2})")

def _doc_dates(path):
    """(created, updated) as YYYY-MM-DD strings. created = the date embedded in
    the filename (`_2026_01_18` / `-2026-07-06`) if present, else the file mtime;
    updated = the file mtime. So a doc first written in Jan but edited last week
    reads created=Jan, updated=last-week — the distinction the search needs."""
    try:
        mtime = time.strftime("%Y-%m-%d", time.gmtime(os.path.getmtime(path)))
    except Exception:
        mtime = ""
    m = _DOC_DATE_RE.search(os.path.basename(path))
    created = f"{m.group(1)}-{m.group(2)}-{m.group(3)}" if m else mtime
    return created, mtime

def _messenger_threads():
    """(folder to read, source id). Two downloads: October 2023 (JSON) and October 2026
    (Meta gave HTML only; messenger-archive/convert_html_export.py writes it in the same
    JSON shape, one folder per kind of thread). A thread in both is read from the newer,
    which holds every 2023 message (checked thread by thread), and keeps its 2023 source
    id so its rows are replaced rather than doubled. Threads are matched by the number at
    the end of the folder name, which stays when a person renames."""
    old_base = os.environ.get("MANNAMINNE_MESSENGER_DIR") or os.path.join(
        HOME, "Projects/messenger-archive/your_activity_across_facebook/messages/inbox")
    new_base = os.environ.get("MANNAMINNE_MESSENGER_NEWER_DIR") or os.path.join(
        HOME, "Projects/messenger-archive/export_2026-11/messages")

    def num(d):
        return os.path.basename(d).rsplit("_", 1)[-1]

    old = {num(d): d for d in sorted(glob.glob(os.path.join(old_base, "*"))) if os.path.isdir(d)}
    out, seen = [], set()
    for d in sorted(glob.glob(os.path.join(new_base, "*", "*"))):
        if os.path.isdir(d):
            n = num(d)
            seen.add(n)
            out.append((d, os.path.basename(old[n]) if n in old else os.path.basename(d)))
    out += [(d, os.path.basename(d)) for n, d in old.items() if n not in seen]
    files = glob.glob(os.path.join(old_base, "*", "message_*.json")) + \
        glob.glob(os.path.join(new_base, "*", "*", "message_*.json"))
    return out, files


def discover_messenger():
    threads, files = _messenger_threads()
    _skip_if_unchanged("messenger", files)
    for d, tid in threads:
        title, parts, newest = "", [], 0
        for f in sorted(glob.glob(os.path.join(d, "message_*.json"))):
            try:
                j = json.load(open(f))
            except Exception:
                continue
            if not title:
                title = fix_mojibake(j.get("title") or "") or ", ".join(
                    fix_mojibake(p.get("name", "")) for p in j.get("participants", []))
            for m in j.get("messages", []):
                newest = max(newest, m.get("timestamp_ms", 0) or 0)
                c = m.get("content")
                if c:
                    parts.append(f"{fix_mojibake(m.get('sender_name',''))}: {fix_mojibake(c)}")
        full = (title + "\n" + "\n".join(parts)).strip()
        if not full:
            continue
        created = time.strftime("%Y-%m-%d", time.gmtime(newest / 1000)) if newest else ""
        yield from _rows("messenger", f"msg:{tid}", "messenger", title or tid[:60], full, created)


_FB_KIND = {"posts": "posts", "comments": "comments", "group_comments": "group comments",
            "group_posts": "group posts"}


def discover_facebook():
    """His own writing on Facebook, 2007 on: posts, comments on others' posts, and posts
    and comments in groups, from the download of October 2026 (converted from HTML into
    activity/<kind>.json by messenger-archive/convert_html_export.py). One source per kind
    and day, each item as what it was ("commented on X's post.") and its text. Added
    2026-11-02 at his word: "Vad som helst som kan berika mannaminne för personligt bruk
    borde integreras."

    Most of his posts only quote the article they share. own_words.json, written beside the
    folder by messenger-archive/own_words.py, lists the posts that hold words of his own: those
    go, whole, into sources of their own under the project facebook-own, and so do his comments,
    so `--facebook -P facebook-own` searches what he wrote himself."""
    base = os.environ.get("MANNAMINNE_FACEBOOK_ACTIVITY_DIR") or os.path.join(
        HOME, "Projects/messenger-archive/export_2026-11/activity")
    files = sorted(glob.glob(os.path.join(base, "*.json")))
    own_file = os.path.join(os.path.dirname(base), "own_words.json")
    own = json.load(open(own_file)) if os.path.exists(own_file) else {}
    _skip_if_unchanged("facebook", files + ([own_file] if own else []))
    for f in files:
        kind = Path(f).stem
        try:
            items = json.load(open(f))
        except Exception:
            continue
        days = {}
        for it in items:
            ts = it.get("timestamp") or 0
            day = time.strftime("%Y-%m-%d", time.localtime(ts)) if ts else ""
            text = fix_mojibake(it.get("text") or "").strip()
            his = bool(own) and ("comments" in kind or hashlib.sha1(
                f"{kind}|{ts}|{text[:200]}".encode()).hexdigest()[:16] in own)     # own_words.item_key
            days.setdefault((day, his), []).append(it)
        for (day, his), its in sorted(days.items()):
            its.sort(key=lambda x: x.get("timestamp") or 0)
            body = "\n\n".join(f"{fix_mojibake(x.get('title') or '')}\n{fix_mojibake(x.get('text') or '')}".strip()
                               for x in its)
            apart = his and "comments" not in kind
            label = _FB_KIND.get(kind, kind.replace("_", " ")) + (" in his own words" if apart else "")
            title = f"Facebook {label}, {day or 'undated'}"
            yield from _rows("facebook", f"facebook:{'own_' if apart else ''}{kind}:{day or 'undated'}",
                             "facebook-own" if his else "facebook", title, f"{title}\n\n{body}", day)

def discover_aichat():
    base = Path(HOME) / "Projects/ai-chat-archives"
    _skip_if_unchanged("aichat", glob.glob(str(base / "chatgpt_*/conversations/*.json"))
                       + glob.glob(str(base / "claude_*/conversations/*.json")))
    for f in glob.glob(str(base / "chatgpt_*/conversations/*.json")):
        try:
            j = json.load(open(f))
        except Exception:
            continue
        title = j.get("title") or ""
        msgs = []
        for node in (j.get("mapping") or {}).values():
            msg = (node or {}).get("message") or {}
            ct = (msg.get("create_time") or 0)
            for part in ((msg.get("content") or {}).get("parts") or []):
                if isinstance(part, str) and part.strip():
                    msgs.append((ct, part))
        msgs.sort(key=lambda x: x[0] or 0)
        full = (title + "\n" + "\n".join(p for _, p in msgs)).strip()
        if not full:
            continue
        sid = j.get("conversation_id") or Path(f).stem
        yield from _rows("aichat", f"aichat:cg:{sid}", "chatgpt", title or sid[:60], full, "")
    for f in glob.glob(str(base / "claude_*/conversations/*.json")):
        try:
            j = json.load(open(f))
        except Exception:
            continue
        name = j.get("name") or ""
        created = (j.get("created_at") or "")[:10]
        parts = [f"{m.get('sender','')}: {m.get('text','')}"
                 for m in (j.get("chat_messages") or []) if (m.get("text") or "").strip()]
        full = (name + "\n" + "\n".join(parts)).strip()
        if not full:
            continue
        uuid = j.get("uuid") or Path(f).stem
        yield from _rows("aichat", f"aichat:cl:{uuid}", "claude", name or uuid[:60], full, created)

#: The Facebook group "Collaborative Argumentation Analysis" (2011 to 2013, the first
#: public home of what became Deliberus), from the archive the Deliberus repository
#: keeps in data/fb_group_archive/<scrape-date>_archive.json, one file per scrape.
#: Every file is read in date order and the newest copy of a post wins, so the full
#: re-read of 2026-10-23 (comments uncapped, two 2012 page saves folded in) replaces
#: the March scrape's copies, which held about ten comments a post. One source per
#: post, its comments under it. Facebook showed only a relative age per post ("13y") and nothing on a
#: comment, so a post's `created` is the LATEST date it can have (the scrape date
#: minus that many years) and the header gives the year-wide range. A post the scraper
#: re-visited since 2026-10-22 carries `date`, read off the post's own header, and that
#: is used whole. The archive's first-run and partial files are
#: skipped: the first run held 198 duplicate comments and 20 from another page.
_FBGROUP_AGE_RE = re.compile(r"^(\d+)\s*y$")


def _fbgroup_files():
    base = os.environ.get("MANNAMINNE_FBGROUP_DIR") or os.path.join(
        HOME, "Projects/deliberus/data/fb_group_archive")
    return sorted(f for f in glob.glob(os.path.join(base, "*_archive.json"))
                  if "first-run" not in os.path.basename(f)
                  and "partial" not in os.path.basename(f))


def _fbgroup_dates(age, scrape_date):
    """(created, phrase). `created` is the latest date the post can have; the phrase
    says the range a reader may take it to lie in."""
    m = _FBGROUP_AGE_RE.match((age or "").strip())
    if not m or not scrape_date:
        return "", "date not captured"
    n = int(m.group(1))
    y, mo, d = scrape_date.split("-")
    latest = f"{int(y) - n}-{mo}-{d}"
    earliest = f"{int(y) - n - 1}-{mo}-{d}"
    return latest, f'between {earliest} and {latest} (Facebook showed "{age.strip()}" on {scrape_date})'


def discover_fbgroup():
    files = _fbgroup_files()
    _skip_if_unchanged("fbgroup", files)
    posts = {}
    for f in files:                      # ascending by name, i.e. by scrape date: the newest file wins
        try:
            j = json.load(open(f))
        except Exception:
            continue
        group = j.get("group") or "Facebook group"
        scrape = j.get("scrape_date") or ""
        for p in j.get("posts") or []:
            pid = p.get("post_id")
            if pid:
                posts[pid] = (group, scrape, p)
    for pid, (group, scrape, p) in posts.items():
        poster = (p.get("poster_name") or "").strip()
        content = (p.get("content") or "").strip()
        # A re-harvested post (2026-10-22 on) carries the date read off its own header, and
        # every post its own scraped_at, so a carried-forward post keeps the window measured
        # on the day it was read rather than the file's date.
        read_on = (p.get("scraped_at") or "")[:10] or scrape
        if p.get("date"):
            created, when = p["date"], f"on {p['date']} (the post's own header, read {read_on})"
        else:
            created, when = _fbgroup_dates(p.get("timestamp"), read_on)
        head = f"Facebook group {group}, post by {poster or 'an unnamed member'}, {when}. {p.get('post_url') or ''}".strip()
        body = content or "(link or photo post; the text was not captured)"
        lines = [f"{(c.get('author') or '').strip()}: {(c.get('content') or '').strip()}"
                 for c in (p.get("comments") or []) if (c.get("content") or "").strip()]
        full = head + "\n\n" + body + ("\n\nComments:\n" + "\n".join(lines) if lines else "")
        first = content.split("\n")[0][:70] if content else "(link or photo post)"
        title = f"{poster}: {first}" if poster else first
        yield from _rows("fbgroup", f"fbgroup:{pid}", "deliberus", title, full, created)


#: Chats kept outside Messenger and mail: Adium's logs (ICQ, Google Talk, MSN, Facebook
#: chat, IRC, 2010 and 2011) and Skype's own databases (October 2012 to 2018), copied off
#: the archive drive into CHAT_ARCHIVE so the nightly run never depends on it being
#: mounted (provenance in its README). Added 2026-10-25 at his request ("Index this all
#: intelligently in mannaminne!!"). One source per conversation per day, dated that day:
#: the Messenger kind keeps a whole thread as one source carrying only its newest date,
#: so a chat of 2010 there reads as 2019. The Skype databases overlap at their seam, so a
#: message is kept once by (conversation, time, author, text).
CHAT_ARCHIVE = os.environ.get("MANNAMINNE_CHAT_ARCHIVE",
                              os.path.join(HOME, "Projects/chat-archives"))
_ADIUM_PROJECT = {"facebook": "facebook-chat", "gtalk": "gtalk", "icq": "icq", "msn": "msn",
                  "irc": "irc", "bonjour": "bonjour", "jabber": "jabber"}
_SKYPE_SAID = (61, 60)                                   # a message, an emote
_SKYPE_EVENTS = {30: "[call started]", 39: "[call ended]", 68: "[file sent]"}
_XML_TAG = re.compile(r"<[^>]+>")
_ISO_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")


_ADIUM_MESSAGE = re.compile(r"<message\b([^>]*)>(.*?)</message>", re.S)
_XML_ATTR = re.compile(r'(\w+)="([^"]*)"')
_ADIUM_ACCOUNT = re.compile(r'<chat\b[^>]*\baccount="([^"]*)"')


def _adium_messages(path):
    """(account, [(time ISO, sender, alias, text)]) for one Adium .xml log. Read message by
    message rather than as one XML document, because 28 of the 772 logs are not one: a log
    Adium appended a second log into, a log cut off mid-write, and logs with a chat pasted
    as plain text after the end. The pasted text is kept, dated by the log's first message."""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            raw = fh.read()
    except OSError:
        return "", []
    out = []
    for m in _ADIUM_MESSAGE.finditer(raw):
        attrs = dict(_XML_ATTR.findall(m.group(1)))
        text = " ".join(_htmllib.unescape(_XML_TAG.sub(" ", m.group(2))).split())
        if text:
            out.append((attrs.get("time", ""), attrs.get("sender", ""),
                        _htmllib.unescape(attrs.get("alias", "")), text))
    tail = raw.rsplit("</chat>", 1)[1].strip() if "</chat>" in raw else ""
    if tail and out and not tail.startswith("<"):
        out.append((out[0][0], "", "(pasted after the log)", " / ".join(
            line.strip() for line in tail.splitlines() if line.strip())))
    account = _ADIUM_ACCOUNT.search(raw)
    return (account.group(1) if account else ""), out


def _adium_days(logs_root):
    """{(service_dir, contact, day): [(time, alias, own, sender, text)]}, and per
    (service_dir, contact) how often each of the other side's display names occurs."""
    days, names = {}, {}
    for f in sorted(glob.glob(os.path.join(logs_root, "*", "*", "*", "*.xml"))):
        service_dir, contact = os.path.relpath(f, logs_root).split(os.sep)[:2]
        account, msgs = _adium_messages(f)
        for t, sender, alias, text in msgs:
            day = t[:10]
            if not _ISO_DAY.fullmatch(day):
                continue
            days.setdefault((service_dir, contact, day), []).append(
                (t, alias, sender == account, sender, text))
            if sender != account and alias:
                seen = names.setdefault((service_dir, contact), {})
                seen[alias] = seen.get(alias, 0) + 1
    return days, names


def _skype_days(db_paths):
    """{(identity, day): [(epoch, 'HH:MM name', text)]} and each conversation's display name,
    read read-only from Skype's main.db files, each message once across the files."""
    import sqlite3, datetime as _dt
    from zoneinfo import ZoneInfo
    tz, seen, days, names = ZoneInfo("Europe/Stockholm"), set(), {}, {}
    for db in db_paths:
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro&immutable=1", uri=True)
            rows = con.execute(
                "SELECT c.identity, c.displayname, m.author, m.from_dispname, m.timestamp, "
                "m.type, m.body_xml FROM Messages m LEFT JOIN Conversations c "
                "ON c.id = m.convo_id ORDER BY m.timestamp").fetchall()
            con.close()
        except Exception as e:
            print(f"  chat: skipped {db}: {e}", file=sys.stderr)
            continue
        for ident, disp, author, from_disp, ts, mtype, body in rows:
            if not ident or not ts:
                continue
            if mtype in _SKYPE_SAID:
                text = " ".join(_htmllib.unescape(_XML_TAG.sub(" ", body or "")).split())
            else:
                text = _SKYPE_EVENTS.get(mtype, "")
            key = (ident, int(ts), author or "", text)
            if not text or key in seen:
                continue
            seen.add(key)
            d = _dt.datetime.fromtimestamp(ts, tz)
            days.setdefault((ident, d.strftime("%Y-%m-%d")), []).append(
                (ts, f"{d.strftime('%H:%M')} {from_disp or author}", text))
            if disp:
                names[ident] = disp
    return days, names


def discover_chat():
    """One source per conversation per day from Adium's logs and Skype's databases."""
    logs = os.path.join(CHAT_ARCHIVE, "adium", "Logs")
    dbs = sorted(glob.glob(os.path.join(CHAT_ARCHIVE, "skype", "*.db")))
    xml_files = glob.glob(os.path.join(logs, "*", "*", "*", "*.xml"))
    if not xml_files and not dbs:
        return
    _skip_if_unchanged("chat", xml_files + dbs)
    days, names = _adium_days(logs)
    for (service_dir, contact, day), msgs in sorted(days.items()):
        service = service_dir.split(".")[0]
        kind = "facebook" if "chat.facebook.com" in service_dir else service.lower()
        counts = names.get((service_dir, contact), {})
        who = max(counts, key=counts.get) if counts else contact
        if kind == "irc" and contact.startswith("#"):
            who = f"IRC {contact}"
        msgs.sort(key=lambda m: m[0])
        title = f"Adium {service} · {who} · {day}"
        # A message Adium saved without a display name is named by its side of the chat.
        full = title + "\n" + "\n".join(
            f"{t[11:16]} {alias or (sender if own else who)}: {text}"
            for t, alias, own, sender, text in msgs)
        yield from _rows("chat", f"chat:adium:{service_dir}:{contact}:{day}",
                         _ADIUM_PROJECT.get(kind, kind), title, full, day)
    sdays, snames = _skype_days(dbs)
    for (ident, day), msgs in sorted(sdays.items()):
        msgs.sort(key=lambda m: m[0])
        title = f"Skype · {snames.get(ident) or ident} · {day}"
        full = title + "\n" + "\n".join(f"{name}: {text}" for _, name, text in msgs)
        yield from _rows("chat", f"chat:skype:{ident}:{day}", "skype", title, full, day)


#: Beeper's local index: every network it bridges (Messenger, WhatsApp, Signal, Instagram, Discord),
#: since he started using it. Added 2026-11-08 at his word ("I thought that it was already integrated
#: and synced"): the June plan named Beeper as the Messenger gap-fill and it was never built. It is
#: what holds encrypted one-to-one Messenger chats (Meta's download stops where a chat turned
#: encrypted) and every network that is not Messenger.
BEEPER_INDEX = os.path.join(HOME, "Library/Application Support/BeeperTexts/index.db")
_BEEPER_NETWORK = {"facebookgo": "messenger", "whatsapp": "whatsapp", "signal": "signal",
                   "instagramgo": "instagram", "discordgo": "discord", "telegram": "telegram",
                   "linkedin": "linkedin", "twitter": "x", "imessage": "imessage", "sms": "sms",
                   "gmessages": "sms", "slackgo": "slack", "googlechat": "google-chat"}
_BEEPER_SKIP = ("hungryserv",)    # Beeper's own Matrix server: its community rooms, no contact of his


def _beeper_copy(src, into):
    """The index is live SQLite in WAL mode: copy the log first, then the database (as beeper-read
    does), so a checkpoint between the copies cannot lay an empty log over an old database."""
    dst = os.path.join(into, "index.db")
    if os.path.exists(src + "-wal"):
        shutil.copy2(src + "-wal", dst + "-wal")
    shutil.copy2(src, dst)
    return dst


def _messenger_said_days():
    """{(day, text)} of every message in the Facebook downloads, so a Beeper Messenger message the
    download already holds is not indexed twice. Matched on day and words, not on chat names,
    which Beeper leaves empty for one-to-one chats and people change."""
    from zoneinfo import ZoneInfo
    import datetime as _dt
    tz, said = ZoneInfo("Europe/Stockholm"), set()
    threads, _ = _messenger_threads()
    for d, _tid in threads:
        for f in glob.glob(os.path.join(d, "message_*.json")):
            try:
                with open(f) as fh:
                    j = json.load(fh)
            except Exception:
                continue
            for m in j.get("messages", []):
                c, ts = m.get("content"), m.get("timestamp_ms")
                if c and ts:
                    day = _dt.datetime.fromtimestamp(ts / 1000, tz).strftime("%Y-%m-%d")
                    said.add((day, " ".join(fix_mojibake(c).split())))
    return said


def _beeper_days(con, known=frozenset()):
    """{(room, day): [(ts, 'HH:MM name', text)]}, each room's title and network. Text lives in the
    full-text table's c0, joined on rowid; mx_room_messages.text_content is empty (beeper-read)."""
    from zoneinfo import ZoneInfo
    import datetime as _dt
    tz = ZoneInfo("Europe/Stockholm")
    rooms = {}
    for tid, acct, raw in con.execute("SELECT threadID, accountID, thread FROM threads"):
        if not acct or acct.startswith("$") or acct.split(".")[0] in _BEEPER_SKIP:
            continue
        try:
            t = json.loads(raw)
        except (TypeError, ValueError):
            t = {}
        rooms[tid] = {"network": _BEEPER_NETWORK.get(acct.split(".")[0], acct.split(".")[0]),
                      "title": (t.get("title") or "").strip(), "type": t.get("type")}
    names = {}
    for room, pid, full, is_self in con.execute(
            "SELECT room_id, id, full_name, is_self FROM participants"):
        if full and not is_self:
            names[(room, pid)] = full.strip()
    days, others = {}, {}
    for room, ts, mine, sender, text in con.execute(
            "SELECT m.roomID, m.timestamp, m.isSentByMe, m.senderContactID, f.c0 "
            "FROM mx_room_messages m JOIN mx_room_messages_fts_content f ON f.rowid = m.rowid "
            "WHERE m.isDeleted = 0 AND m.type = 'TEXT' ORDER BY m.timestamp"):
        if room not in rooms or not text or not ts:
            continue
        text = " ".join(str(text).split())
        d = _dt.datetime.fromtimestamp(ts / 1000, tz)
        day = d.strftime("%Y-%m-%d")
        if rooms[room]["network"] == "messenger" and (day, text) in known:
            continue
        who = "Fredrik Bränström" if mine else names.get((room, sender), "") or "?"
        if not mine and who != "?":
            others.setdefault(room, {})
            others[room][who] = others[room].get(who, 0) + 1
        days.setdefault((room, day), []).append((ts, f"{d.strftime('%H:%M')} {who}", text))
    for room, r in rooms.items():
        if not r["title"]:
            people = sorted(others.get(room, {}), key=lambda n: -others[room][n])
            r["title"] = ", ".join(people[:4]) or room
    return days, rooms


def discover_beeper():
    """One source per conversation per day from Beeper's local index, read from a copy."""
    src = os.environ.get("MANNAMINNE_BEEPER_INDEX", BEEPER_INDEX)
    if not os.path.exists(src):
        return
    _skip_if_unchanged("beeper", [p for p in (src, src + "-wal") if os.path.exists(p)])
    import sqlite3, tempfile
    known = _messenger_said_days()
    tmp = tempfile.mkdtemp(prefix="mannaminne-beeper-")
    try:
        con = sqlite3.connect(_beeper_copy(src, tmp))
        try:
            days, rooms = _beeper_days(con, known)
        finally:
            con.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    for (room, day), msgs in sorted(days.items()):
        r = rooms[room]
        title = f"{r['network'].capitalize()} · {r['title']} · {day}"
        full = title + "\n" + "\n".join(f"{who}: {text}" for _, who, text in msgs)
        yield from _rows("beeper", f"beeper:{room}:{day}", r["network"], title, full, day)


#: Ruby, the voice assistant in the TTS daemon, logs every exchange here: what Fredrik said and
#: what she answered, from 2026-01-16. Added 2026-10-23 at his request ("It should. It could also
#: index her replies."), because nothing else in the index holds what he said aloud.
RUBY_LOG = os.path.join(HOME, ".claude/logs/ruby_conversations.jsonl")
_VOICE_TAG = re.compile(r"\[[a-z][a-z ]{0,20}\]\s*")   # [calm], [warm]: how to speak, not words
_SIZE_NOTE = "Generated response ("                     # the backfill kept a size note, not the reply


def discover_ruby():
    """One source per conversation thread (lines without a thread are grouped per day), with
    both voices: `Fredrik: ...` then `Ruby: ...`. Dated from its first exchange to its last."""
    path = os.environ.get("MANNAMINNE_RUBY_LOG", RUBY_LOG)
    if not os.path.exists(path):
        return
    _skip_if_unchanged("ruby", [path])
    threads = {}
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                o = json.loads(line)
            except Exception:
                continue
            day = (o.get("timestamp") or "")[:10]
            key = o.get("thread_id") or day
            if not key:
                continue
            said = (o.get("user_text") or "").strip()
            reply = _VOICE_TAG.sub("", o.get("assistant_text") or "").strip()
            if reply.startswith(_SIZE_NOTE):
                reply = ""
            t = threads.setdefault(key, {"first": day, "last": day, "lines": []})
            t["last"] = day or t["last"]
            if said:
                t["lines"].append(f"Fredrik: {said}")
            if reply:
                t["lines"].append(f"Ruby: {reply}")
    for key, t in threads.items():
        if not t["lines"]:
            continue
        first = t["lines"][0].split(": ", 1)[-1]
        yield from _rows("ruby", f"ruby:{key}", "ruby", first[:80], "\n".join(t["lines"]),
                         t["first"], updated=t["last"])


#: The `.txt` files in the Simplenote support export carry no timestamps at all,
#: so every note chunk ingested before 2026-08-13 had an EMPTY date — invisible to
#: date filters and unrankable by recency, across a decade of Fredrik's own
#: thinking. The dates DO exist, in the JSON the export ships alongside the text
#: (`source/notes.json`: `creationDate` + `lastModified` per note). This maps one
#: to the other.
#:
#: Matching is by CONTENT, not by filename: the export's filename convention is
#: the note's first line, which collides and mangles (91 of 524 do not round-trip),
#: while content is exact. The one systematic difference is that the `.txt` writer
#: appends a `Tags: …` footer the JSON `content` field does not carry — strip it
#: and 519 of 521 files match exactly, the other 2 being genuine duplicate-content
#: notes (resolved to the oldest, so the choice is stable across runs).
_NOTE_TAGS_FOOTER = re.compile(r"\s*Tags:\s*[^\n]*\s*$")


def _note_norm(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").replace("\r\n", "\n")).strip()


def _simplenote_dates(export_dir):
    """{normalized-content: (created, updated)} as YYYY-MM-DD, from the JSON export.

    Returns {} when the JSON is missing or unreadable, which degrades to the old
    dateless behaviour rather than skipping the source — a missing sidecar should
    cost the dates, never the notes."""
    js = Path(export_dir) / "source" / "notes.json"
    try:
        data = json.loads(js.read_text(encoding="utf-8"))
    except Exception:
        return {}
    out = {}
    for n in data.get("activeNotes") or []:          # trashedNotes stay out, deliberately
        key = _note_norm(n.get("content"))
        if not key:
            continue
        created = (n.get("creationDate") or "")[:10]
        updated = (n.get("lastModified") or "")[:10] or created
        prev = out.get(key)
        # Duplicate content → keep the OLDEST creation, so the pick is deterministic.
        if prev is None or (created and created < prev[0]):
            out[key] = (created, updated)
    return out


def discover_notes():
    # Materialized, non-iCloud local copy (was ~/Documents/Simplenote Support Notes,
    # which is iCloud Drive + goes dataless when iCloud storage is full → a scheduled
    # ingest could read empty files and PRUNE the notes from the DB). Canonical archive.
    d = Path(HOME) / ".claude/archives/simplenote-notes"
    files = glob.glob(str(d / "*.txt"))
    # notes.json joins the fingerprint: a re-export that only changes dates still re-ingests.
    _skip_if_unchanged("note", files + [str(d / "source" / "notes.json")])
    dates = _simplenote_dates(d)
    for f in files:
        try:
            content = open(f, encoding="utf-8", errors="replace").read()
        except Exception:
            continue
        if not content.strip():
            continue
        name = Path(f).stem
        created, updated = dates.get(_note_norm(_NOTE_TAGS_FOOTER.sub("", content)), ("", ""))
        # source_id stays `note:<stem>`: the chunk ids are unchanged, so filling in
        # the dates costs no re-embedding (_upsert only clears the vector when the
        # TEXT hash changes).
        yield from _rows("note", f"note:{name}", "simplenote", name, content,
                         created, updated=updated or created)

#: Paths whose CONTENT is never worth indexing even though they match a doc glob:
#: third-party READMEs, terminal history, and the abandoned iCloud copy of the
#: Simplenote notes (those are indexed from ~/.claude/archives/simplenote-notes/
#: by `discover_notes` — indexing both would duplicate all 523).
_DOC_EXCLUDE = (
    "/archive/", "/vendor/", "/node_modules/", "/.",
    "/Simplenote Support Notes/",  # already covered by discover_notes
    "/warp_history_export/",  # terminal history
    "/Arduino/libraries/",  # third-party
    "/.config/mackup/",  # iCloud: a 2014 backup of vim/Brackets plugins
    "/grading/", "/grading_exp/",  # sheets of passages copied out of other notes for a judge: they crowd out the notes
)


def _is_dataless(path):
    """True when the file is an iCloud placeholder: it reports a size but has no
    blocks on disk (`st_blocks == 0`), or reports zero size for a file that is
    supposed to have content.

    Load-bearing: `~/Documents` IS iCloud Drive, and its files go dataless.

    ⚠️ CORRECTED 2026-08-16 — the reason is LATENCY, not empty reads. This
    docstring previously said a read of a dataless file "gets empty strings",
    inherited from the 2026-07-15 note, whose own wording was conditional
    ("could hang on download or read empty") — a precaution, never an observation.
    Measured instead: reading a dataless file **materializes it and returns the
    CORRECT bytes**. `git hash-object` on a placeholder produced exactly the
    committed blob hash, with st_blocks going 0 → 8. So a read is safe for
    correctness.

    What it is NOT safe for is a BULK SCHEDULED job: that read took **3.0 s of
    wall time for a 4 KB file**, because it is a network download. At the sizes
    this indexer walks that is ~36 min for the Simplenote notes alone and ~10 h
    for every .md under $HOME — a nightly job that never finishes, holding the
    source open the whole time. Hence: skip, and let a targeted tool (git, an
    editor, a deliberate read-sweep) be what pulls a file down.

    (Unverified, and the reason the guard also protects the prune: what a read
    returns when the download CANNOT complete — offline, iCloud full, account
    issue — was not tested. Skipping covers that case either way.)"""
    try:
        st = os.stat(path)
    except OSError:
        return True
    return st.st_size > 0 and getattr(st, "st_blocks", 1) == 0


def _walk_docs(base, suffixes):
    """Yield files under `base` with one of `suffixes`, PRUNING excluded dirs.

    Not `glob("**/*.md")`: that descends into every excluded subtree before
    filtering, and over ~/Documents (Arduino libraries, IRC logs, Craft/Obsidian
    trees) it did not finish in 120 s — twice per run, since the fingerprint pass
    globs too. Pruning at the directory level keeps the scan to the parts that can
    actually contribute."""
    base = str(base)
    if not os.path.isdir(base):
        return
    for root, dirs, files in os.walk(base):
        dirs[:] = [d for d in dirs
                   if not d.startswith(".")
                   and f"/{d}/" not in _DOC_EXCLUDE
                   and not any(x.strip("/") == d for x in _DOC_EXCLUDE)]
        for fn in files:
            if fn.endswith(suffixes):
                full = os.path.join(root, fn)
                # A link points at a note indexed where it lives (dotfiles' mannaminne notes link into
                # mannaminne/private since 2026-11-20); reading it here too would index it twice.
                if not any(x in full for x in _DOC_EXCLUDE) and not os.path.islink(full):
                    yield full


def _pdf_text(path, limit=600_000):
    """The text of a PDF: its text layer, read with poppler's `pdftotext` (in ~/.Brewfile), or for
    a scan with under 40 characters a page, Apple Vision OCR (ocrmac, as for screenshots) on each
    page rendered at 200 dpi with `pdftoppm`. Swedish is preferred, then English. Pages are joined
    with a blank line, so chunk_markdown splits on them like paragraphs. On 2026-11-09, 324 of 333
    PDFs in ~/Documents had a text layer; the other 11 (37 pages) are read by OCR."""
    poppler = lambda name: shutil.which(name) or f"/opt/homebrew/bin/{name}"
    out = subprocess.run([poppler("pdftotext"), "-layout", "-enc", "UTF-8", path, "-"],
                         capture_output=True, timeout=120).stdout.decode("utf-8", errors="replace")
    pages = out.count("\f") or 1
    if len(out.strip()) < 40 * pages:
        out = _pdf_ocr(path, poppler("pdftoppm")) or out
    out = re.sub(r"[ \t]{3,}", "  ", out.replace("\f", "\n\n"))
    return out[:limit]


def _pdf_ocr(path, pdftoppm, max_pages=60):
    import tempfile
    try:
        from ocrmac import ocrmac
    except Exception:
        return ""
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run([pdftoppm, "-r", "200", "-png", "-l", str(max_pages), path, f"{tmp}/p"],
                       capture_output=True, timeout=300)
        pages = []
        for img in sorted(Path(tmp).glob("p*.png")):
            try:
                res = ocrmac.OCR(str(img), framework="vision",
                                 language_preference=["sv-SE", "en-US"]).recognize()
            except Exception:
                continue
            pages.append("\n".join(t for t, _c, _b in res))
    return "\n\n".join(pages)


def discover_docs():
    # (root, suffixes, project-label-mode)
    walks = [
        (Path(HOME) / "dotfiles", (".md",), "dotfiles"),
        # Personal writing outside any repo: kollektiv-applications, the Obsidian
        # vault, the Craft journal, KK-Utflytt, creative-projects, IRC logs.
        # PDFs since 2026-11-09: letters, statements, decisions and receipts (334 files;
        # scans without a text layer are read by OCR, see _pdf_text).
        (Path(HOME) / "Documents", (".md", ".txt", ".pdf"), "documents"),
        # iCloud Drive proper (the 2014 mackup backup under it is excluded).
        (Path(HOME) / "Library/Mobile Documents/com~apple~CloudDocs", (".md",), "icloud"),
    ]
    files = [(base, mode, f) for base, sfx, mode in walks for f in _walk_docs(base, sfx)]
    # ~/Projects stays GLOB-scoped, not walked: a full walk would pull in every
    # vendored README from every clone. Two patterns only — each repo's docs/ dir
    # (as before) plus its ROOT-level .md, the class that left fyr's
    # high-level-graph-view.md and voice_architecture_session.md unfindable.
    projects = Path(HOME) / "Projects"
    # Plus each repo's private/ notes folder (gitignored there; renamed from .private on 2026-11-20 so every
    # search sees it, his ask: "I'd like a unified system").
    for pat in ("*/docs/**/*.md", "*/*.md", "*/private/**/*.md"):
        for f in glob.glob(str(projects / pat), recursive=True):
            if not any(x in f for x in _DOC_EXCLUDE):
                files.append((projects, "repo", f))
    # The life repo keeps its documents in area folders (hem/, boende/, myndigheter/
    # and so on), not in docs/, so it is walked whole (2026-11-04,
    # ~/dotfiles/docs/where_things_live_2026-11-04.md). Labelled like any repo.
    # His spoken notes from the phone's Action Button (2026-11-18), which Fyr keeps in ~/.fyr/captures. The
    # folder is hidden, so the walker's dot-pruning and the "/." exclusion would skip it; added by name.
    voice = Path(HOME) / ".fyr" / "captures"
    if voice.is_dir():
        files.extend((voice, "voice", str(f)) for f in sorted(voice.glob("*.md")))
    seen = {f for _, _, f in files}
    for f in _walk_docs(projects / "tillvaro", (".md",)):
        if f not in seen and not any(x in f for x in _DOC_EXCLUDE):
            files.append((projects, "repo", f))
    # Archived projects are links onto FERMI: unplugged, their notes are not seen, so the kind is
    # partial and only a note read this run loses the pieces it no longer has.
    if projects.is_dir() and any(p.is_symlink() and not _volume_available(os.path.realpath(p))
                                 for p in projects.iterdir()):
        _PARTIAL_KINDS.add("doc")
        print("  doc: linked projects on an unplugged disk; pruning only within the notes read",
              file=sys.stderr, flush=True)
    _skip_if_unchanged("doc", [f for _, _, f in files])
    stored = _stored_sources("doc")
    for base, mode, f in files:
        if True:
            if mode != "voice" and any(x in f for x in _DOC_EXCLUDE):
                continue
            # project/rel are computed BEFORE the file is read so the per-file skip
            # can avoid the read, the chunking and the upsert, not just the last of them.
            if mode == "dotfiles":
                project = "dotfiles"
            elif mode == "icloud":
                project = "icloud"
            elif mode == "voice":
                project = "voice"
            elif mode == "documents":
                # First path segment is the folder (kollektiv-applications,
                # KK-Utflytt, Obsidian Vault); a loose file at the root gets a
                # stable label rather than its own filename as a "project".
                parts = Path(f).relative_to(base).parts
                project = parts[0] if len(parts) > 1 else "documents"
            else:
                project = Path(f).relative_to(base).parts[0]
            rel = os.path.relpath(f, base)
            if _is_dataless(f):
                # Reading an iCloud placeholder downloads it, so it is not read here. Its chunks from
                # when it was on disk are kept: until 2026-11-08 a note offloaded after indexing was
                # pruned from the index at the next run.
                _CARRIED_SOURCES.setdefault("doc", set()).add(f"doc:{project}:{rel}")
                continue
            # A file counts as done only if its chunks are really stored: on 2026-11-08, 34 notes in
            # ~/Documents had a fingerprint from an earlier run and no chunks at all, so every night
            # skipped them as unchanged (how the chunks went missing was not found).
            if _unchanged("doc", f, source_id=f"doc:{project}:{rel}") and f"doc:{project}:{rel}" in stored:
                continue
            try:
                if f.lower().endswith(".pdf"):
                    content = _pdf_text(f)
                else:
                    if os.path.getsize(f) > 600_000:
                        continue
                    content = open(f, encoding="utf-8", errors="replace").read()
            except Exception:
                continue
            if not content.strip():
                continue
            _READ_SOURCES.setdefault("doc", set()).add(f"doc:{project}:{rel}")
            cr, up = _doc_dates(f)
            yield from _rows("doc", f"doc:{project}:{rel}", project, Path(f).stem, content, cr,
                             chunker=chunk_markdown, updated=up)

    # Global agent instructions are high-value retrieval context but live outside
    # the normal docs roots. Index the canonical file only; ~/.codex/AGENTS.md is
    # a symlink to the same shared guidance on this machine.
    global_claude = Path(HOME) / ".claude/CLAUDE.md"
    if global_claude.exists():
        try:
            content = global_claude.read_text(encoding="utf-8", errors="replace")
        except Exception:
            content = ""
        if content.strip():
            _READ_SOURCES.setdefault("doc", set()).add("doc:global-claude:CLAUDE.md")
            cr, up = _doc_dates(str(global_claude))
            yield from _rows("doc", "doc:global-claude:CLAUDE.md", "global-claude",
                             "CLAUDE.md", content, cr, chunker=chunk_markdown, updated=up)

_NOISE = ("<system-reminder>", "This session is being continued", "Caveat:",
          "# CLAUDE.md", "Codebase and user instructions are shown below",
          "<command-name>", "<local-command-stdout>", "DO NOT respond to these")

class SourceUnavailable(Exception):
    """A source's storage location is temporarily inaccessible (e.g. an external
    volume is unmounted). Raised so cmd_ingest SKIPS the kind without running the
    orphan-prune that would otherwise wipe its chunks from the index."""


_FINGERPRINT_FILE = os.path.join(HOME, ".cache/mannaminne/source_fingerprints.json")
_PENDING_FINGERPRINTS = {}


#: Kinds that ran only PARTIALLY this pass — some of their chunks were deliberately
#: not re-emitted (an unchanged 4.7 GB archive skipped in favour of its live half),
#: or a half of the source failed. The orphan-prune deletes chunks of a completed
#: kind that this run did not produce, so a partial kind MUST be excluded from it:
#: otherwise "I did not re-read the archive" reads as "the archive is gone" and
#: 658k chunks are deleted. Same hazard class as the iCloud dataless guard.
_PARTIAL_KINDS = set()


class SourceUnchanged(Exception):
    """Raised at the top of a discoverer when its on-disk inputs are byte-for-byte
    unchanged since the last successful ingest (same set of path + mtime + size).
    cmd_ingest catches it, SKIPS the source entirely (no re-read / re-chunk /
    re-upsert) and excludes it from the orphan-prune so its chunks are kept.
    Fingerprint errs toward re-ingesting: a superset of inputs is used, so we
    only skip when NOTHING changed — never wrongly skip a changed source."""


def _fingerprint_paths(paths):
    entries = []
    for p in paths:
        try:
            st = os.stat(p)
        except OSError:
            continue
        entries.append((str(p), st.st_mtime_ns, st.st_size))
    entries.sort()
    return h(repr(entries))


def _load_fingerprints():
    try:
        with open(_FINGERPRINT_FILE) as fh:
            return json.load(fh)
    except Exception:
        return {}


def _save_fingerprint(kind, fp):
    try:
        os.makedirs(os.path.dirname(_FINGERPRINT_FILE), exist_ok=True)
        store = _load_fingerprints()
        store[kind] = fp
        tmp = f"{_FINGERPRINT_FILE}.tmp"
        with open(tmp, "w") as fh:
            json.dump(store, fh)
        os.replace(tmp, _FINGERPRINT_FILE)
    except Exception:
        pass


def _skip_if_unchanged(kind, paths):
    """Top-of-discoverer guard: raise SourceUnchanged if the source's input files
    are unchanged since the last successful ingest. Otherwise stash the new
    fingerprint as PENDING — cmd_ingest persists it only AFTER the kind ingests
    to completion (so a mid-run failure re-ingests next time, never falsely skips)."""
    paths = list(paths)
    fp = _fingerprint_paths(paths)
    if kind in _READER_VERSION:
        fp = f"{fp}:r{_READER_VERSION[kind]}"
    if paths and _load_fingerprints().get(kind) == fp:
        raise SourceUnchanged(kind)
    _PENDING_FINGERPRINTS[kind] = fp


#: Per-FILE incremental ingest (2026-09-05). ``_skip_if_unchanged`` above is
#: per-KIND: one changed document re-chunked and re-upserted all 97k doc chunks,
#: and the same for sessions, code, commits and screenshots — ~295 000 chunks
#: every night for ~1 500 genuinely new ones, which is why the nightly run took
#: five to six and a half hours and ran into the working day (measured
#: 2026-09-05, ``docs/nightly_ingest_cost_2026-09-05.md``). These helpers make
#: the skip per file. The SAFETY half is the carry-forward: cmd_ingest's orphan
#: prune deletes chunks of a completed kind that were NOT emitted this run, so a
#: skipped file's chunks must be marked seen or skipping would DELETE them. Every
#: skip therefore registers its source_id (or, for git_commit, its repo) here,
#: and the prune adds those chunks to _seen from the database. If that carry
#: fails for any reason the kind is dropped from the prune entirely — the index
#: is never at risk from a failure in the optimisation.
_FILE_FP_DIR = os.path.join(os.path.dirname(_FINGERPRINT_FILE), "file-fingerprints")
#: A kind's reader version, part of its fingerprints: raised when the reader takes something
#: different from a file that has not changed, so every file of the kind is read once more
#: (2026-12-11, `session` and `said`: messages sent while the assistant worked, his reply messages,
#: quotes and Fyr's own prompts; without it the per-file skip would never revisit those files).
#: session 4 and said 3 (2026-12-31): a program's run started from inside the desktop app (_by_a_program)
_READER_VERSION = {"session": 4, "said": 3}   # session 3: cut whole (MAX_SESSION_CHUNKS)
_PENDING_FILE_FPS: dict = {}
#: Sources a partial run read whole (2026-12-11): their rows not emitted this run are pruned even
#: though the kind as a whole is not, so a session read again with fewer messages of his does not
#: keep its old pieces while the archive disk is away.
_READ_SOURCES: dict = {}
_CARRIED_SOURCES: dict = {}
_CARRIED_PROJECTS: dict = {}


def _path_fp(path):
    """``mtime_ns:size`` for a file, or None when it cannot be stat'd (missing,
    unreadable). None never compares equal, so an unstattable file re-ingests."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return f"{st.st_mtime_ns}:{st.st_size}"


def _load_file_fps(kind):
    try:
        with open(os.path.join(_FILE_FP_DIR, f"{kind}.json")) as fh:
            return json.load(fh)
    except Exception:
        return {}


def _save_file_fps(kind):
    """Persist the pending per-file map — called by cmd_ingest only after the kind
    ingests to completion, so a mid-run failure re-ingests rather than falsely skips.
    A partial run (a disk away) keeps the old fingerprints of the files it could not
    see; a file marked None (read but not used, _keep_unread) is dropped, so it is
    read again next run."""
    fps = _PENDING_FILE_FPS.get(kind)
    if not fps:
        return
    if kind in _PARTIAL_KINDS:
        fps = {**_load_file_fps(kind), **fps}
    fps = {k: v for k, v in fps.items() if v is not None}
    try:
        os.makedirs(_FILE_FP_DIR, exist_ok=True)
        path = os.path.join(_FILE_FP_DIR, f"{kind}.json")
        tmp = f"{path}.tmp"
        with open(tmp, "w") as fh:
            json.dump(fps, fh)
        os.replace(tmp, path)
    except Exception:
        pass


def _unchanged(kind, path, source_id=None, project=None, _fps_cache={}):
    """True when ``path`` is byte-identical (same mtime + size) to the last run that
    completed this kind — the caller then skips reading and re-chunking it.

    Records the current fingerprint for EVERY path it is asked about, changed or
    not: the saved map replaces the previous one, so a file that has disappeared
    is simply absent and its chunks prune normally. On True it registers the
    source_id (or project) as carried, which is what keeps the prune from
    deleting the very chunks we chose not to re-emit."""
    if kind not in _fps_cache:
        _fps_cache[kind] = _load_file_fps(kind)
    fp = _path_fp(path)
    if fp is not None and kind in _READER_VERSION:
        fp = f"{fp}:r{_READER_VERSION[kind]}"
    pending = _PENDING_FILE_FPS.setdefault(kind, {})
    if fp is not None:
        pending[str(path)] = fp
    if fp is None or _fps_cache[kind].get(str(path)) != fp:
        return False
    if source_id:
        _CARRIED_SOURCES.setdefault(kind, set()).add(source_id)
    if project:
        _CARRIED_PROJECTS.setdefault(kind, set()).add(project)
    return True


def _stored_sources(kind):
    """Every source id of `kind` that has chunks in the index, one query. On any failure the set
    holds everything, so the per-file skip behaves as before rather than re-reading the corpus."""
    class _All(set):
        def __contains__(self, _):
            return True
    try:
        conn = load_conn()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT DISTINCT source_id FROM chunks WHERE source_kind = %s", [kind])
                return {r[0] for r in cur.fetchall()}
        finally:
            conn.close()
    except Exception as e:
        print(f"  {kind}: could not list stored sources ({e}); per-file skip unchecked", file=sys.stderr)
        return _All()


def _volume_available(path: str) -> bool:
    """For /Volumes/<vol>/... paths the volume must be mounted; all other paths
    are always 'available'."""
    parts = Path(path).parts
    if len(parts) >= 3 and parts[1] == "Volumes":
        return os.path.ismount(os.path.join("/Volumes", parts[2]))
    return True


def _session_paths():
    """CC transcript roots, live first. Live = ~/.claude/projects (recent);
    FERMI archive = older sessions moved off the small internal SSD by
    nightly-sweep. Both are scanned so archived sessions stay indexed; source_id
    is keyed on the session UUID, so a session present in both dedups at upsert.
    Override with MANNAMINNE_SESSION_PATHS (os.pathsep-separated, live first)."""
    default = os.pathsep.join([
        os.path.join(HOME, ".claude/projects"),
        "/Volumes/FERMI/MacMini-archives additions/claude-sessions-archive",
    ])
    return [p for p in os.environ.get("MANNAMINNE_SESSION_PATHS", default).split(os.pathsep)
            if p.strip()]


def _readable_session_roots(kind):
    """(the transcript roots that can be read now, whether one is away). A root on an unplugged
    disk is left out and `kind` is marked partial, so its rows are kept, not pruned (only a
    session read whole loses the pieces it no longer has, _READ_SOURCES), while the
    sessions on the disks that are here are still read: until 2026-12-11 an unplugged archive
    disk stopped every session and every prompt of his from being indexed. With every root away
    the kind is skipped."""
    roots = _session_paths()
    here = [p for p in roots if _volume_available(p)]
    if not here:
        raise SourceUnavailable(f"session source volume unmounted: {', '.join(roots)}")
    away = len(here) < len(roots)
    if away:
        _PARTIAL_KINDS.add(kind)
        print(f"  {kind}: {len(roots) - len(here)} transcript root(s) on an unplugged disk; read the "
              "rest, pruning only within the sessions read", file=sys.stderr, flush=True)
    return here, away


def discover_sessions():
    """CC transcripts, noise-filtered: keep human + assistant natural-language
    text; drop tool calls, injected CLAUDE.md, system reminders, huge boilerplate.
    Scans live + FERMI-archive roots (see _session_paths). A root on an unplugged
    disk is left out and nothing is pruned (_readable_session_roots); with every root
    away, raises SourceUnavailable. While a disk is away the claude-code-log caches and
    Cursor exports are not read either: a cache could stand in for a transcript that
    is only on the absent disk, under the same source id."""
    paths, away = _readable_session_roots("session")
    cache_files = [] if away else [
        f for base in paths for f in glob.glob(os.path.join(base, "*/cache/*.json"))
        if _UUID_STEM.match(Path(f).stem)]
    try:
        cursor_files = [] if away else _cursor_export_paths()
    except SourceUnavailable:
        _PARTIAL_KINDS.add("session")
        cursor_files = []
    _skip_if_unchanged("session", [f for base in paths
                                   for f in glob.glob(os.path.join(base, "*/*.jsonl"))]
                       + cache_files + cursor_files)
    seen_sids = set()
    for base in paths:
        for f in sorted(glob.glob(os.path.join(base, "*/*.jsonl"))):
            if "subagent" in f:
                continue
            sid = Path(f).stem
            if sid in seen_sids:   # same session in live + archive → index once (live wins)
                continue
            if _unchanged("session", f, source_id=f"session:{sid}"):
                seen_sids.add(sid)
                continue
            try:
                fh = open(f, encoding="utf-8", errors="replace")
            except Exception:
                continue
            with fh:
                lines = list(_json_lines(fh))
            if _is_programs_run(lines):
                # Claimed and given no rows, so what an earlier reader kept of it is pruned.
                seen_sids.add(sid)
                _READ_SOURCES.setdefault("session", set()).add(f"session:{sid}")
                continue
            parts, created = _session_parts(lines)
            if not parts:
                # Claimed only when it holds messages: a live file with nothing but a title line
                # (the desktop app renaming a moved session) must not hide the archive's copy.
                continue
            seen_sids.add(sid)
            _READ_SOURCES.setdefault("session", set()).add(f"session:{sid}")
            proj = Path(f).parent.name.rsplit("-", 1)[-1]
            yield from _rows("session", f"session:{sid}", proj, parts[0][:80], "\n".join(parts), created, chunker=_session_chunks)
    # Sessions from before 2026-01-09 whose .jsonl is gone survive as claude-code-log's per-session
    # cache (`<project>/cache/<id>.json`: its own timestamp → entries map, entries shaped like
    # transcript lines), in the live folder and its identical FERMI copy. Same source id as a
    # transcript, so a session in both is read once, from the transcript.
    for f in sorted(cache_files):
        sid = Path(f).stem
        if sid in seen_sids:
            continue
        if _unchanged("session", f, source_id=f"session:{sid}"):
            seen_sids.add(sid)
            continue
        try:
            d = json.load(open(f, encoding="utf-8", errors="replace"))
        except Exception:
            continue
        entries = [e for v in (d.values() if isinstance(d, dict) else [d])
                   for e in (v if isinstance(v, list) else [v]) if isinstance(e, dict)]
        entries.sort(key=lambda e: e.get("timestamp") or "")
        parts, created = _session_parts(entries)
        if not parts:
            continue
        seen_sids.add(sid)
        proj = Path(f).parent.parent.name.rsplit("-", 1)[-1]
        yield from _rows("session", f"session:{sid}", proj, parts[0][:80], "\n".join(parts), created, chunker=_session_chunks)
    # Cursor's agent chats (2025), exported as markdown, gathered in the FERMI cursor archive:
    # sessions of the same kind as Claude Code's (his ruling 2026-11-30: "It's closer to CC
    # sessions than normal older chat-sessions"). A chat is keyed on its text, so a second copy
    # of the same export is read once.
    seen_text = set()
    for f in cursor_files:
        try:
            text = open(f, encoding="utf-8", errors="replace").read()
        except Exception:
            continue
        key = hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()[:16]
        if key in seen_text:
            continue
        seen_text.add(key)
        if _unchanged("session", f, source_id=f"session:cursor:{key}"):
            continue
        title, created, full = _cursor_export_text(text)
        if not full:
            continue
        proj = Path(f).parent.name
        yield from _rows("session", f"session:cursor:{key}", proj, title or Path(f).stem, full, created, chunker=_session_chunks)


def _session_chunks(text):
    return chunk(text, max_chunks=MAX_SESSION_CHUNKS)


_UUID_STEM = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def _json_lines(fh):
    """Each parseable JSON line of a transcript; a torn or foreign line is skipped."""
    for line in fh:
        try:
            yield json.loads(line)
        except Exception:
            continue


def _session_parts(entries):
    """(texts as "user: …"/"assistant: …", first date) from transcript entries: human and
    assistant natural language only, no tool calls, compaction summaries or boilerplate."""
    parts, created = [], ""
    for o in entries:
        try:
            if o.get("type") == "attachment":
                # A message he sent while the assistant worked (2026-12-11); other attachments
                # are the app's context.
                o = _unqueue(o)
                if o.get("type") != "user" or (o.get("origin") or {}).get("kind") != "human":
                    continue
            if o.get("isCompactSummary"):
                continue
            typ = o.get("type")
            if typ not in ("user", "assistant"):
                continue
            if not created:
                created = (o.get("timestamp") or "")[:10]
            cont = (o.get("message") or {}).get("content")
        except AttributeError:
            continue
        texts = []
        if isinstance(cont, str):
            texts = [cont]
        elif isinstance(cont, list):
            texts = [b.get("text", "") for b in cont if isinstance(b, dict) and b.get("type") == "text"]
        for t in texts:
            if not t or len(t) > 12000:        # skip giant boilerplate dumps
                continue
            if any(mark in t for mark in _NOISE):
                continue
            parts.append(f"{typ}: {t}")
    return parts, created


_CURSOR_ARCHIVE = "/Volumes/FERMI/MacMini-archives additions/cursor-sessions-archive"


def _cursor_export_paths():
    """Cursor chat exports (`cursor_*.md`), one copy of each, gathered on 2026-11-30 from the
    projects' `transcripts/` folders (whose git history keeps the originals) and the old
    MacBook's Dropbox copy into `<archive>/exports/<project>/`. Override with
    MANNAMINNE_CURSOR_GLOBS (os.pathsep-separated). An unmounted volume raises
    SourceUnavailable, so the index is not pruned while FERMI is unplugged."""
    default = os.path.join(_CURSOR_ARCHIVE, "exports/*/cursor_*.md")
    out = []
    for pat in os.environ.get("MANNAMINNE_CURSOR_GLOBS", default).split(os.pathsep):
        if not pat.strip():
            continue
        if not _volume_available(pat):
            raise SourceUnavailable(f"cursor export volume unmounted: {pat}")
        out.extend(sorted(glob.glob(pat)))
    return out


_CURSOR_EXPORTED = re.compile(r"_Exported on (\d{1,2})/(\d{1,2})/(\d{4})")


def _cursor_export_text(text):
    """(title, YYYY-MM-DD, "user: …\\nassistant: …") from a Cursor markdown export, whose turns
    are headed **User** and **Cursor** between --- rules."""
    title = ""
    m = re.search(r"^# (.+)$", text, re.M)
    if m:
        title = m.group(1).strip()
    created = ""
    d = _CURSOR_EXPORTED.search(text)
    if d:
        created = f"{d.group(3)}-{int(d.group(1)):02d}-{int(d.group(2)):02d}"
    parts = []
    for block in re.split(r"^\*\*(User|Cursor)\*\*\s*$", text, flags=re.M)[1:]:
        parts.append(block)
    turns = []
    for who, body in zip(parts[0::2], parts[1::2]):
        body = re.sub(r"\n-{3,}\s*$", "", body.strip()).strip()
        if body:
            turns.append(f"{'user' if who == 'User' else 'assistant'}: {body}")
    return title, created, "\n".join(turns)

#: Lines a user turn can carry that are not Fredrik speaking: a side session's
#: hand-back, a skill's body loaded into the turn, a hook's verification report.
_NOT_HIS = ("Another Claude session sent a message", "Base directory for this skill",
            "# Specification Verification", "<side-sessions-event>", "[Request interrupted")

# Who typed a user line (2026-12-11, the rules of ccdistill's `_typed_text`). Claude Code marks
# what he typed with `origin: {"kind": "human"}` and other kinds on notifications and other
# sessions' messages (seen from late November 2026); `turnOrigin` names timers and the app's own
# prompts (`host_synthetic`, e.g. "Try again"); `isMeta` marks skill bodies, pings and image notes;
# an `entrypoint` starting `sdk` marks a program's session (an agent another app starts, `claude -p`). A line
# that carries none of these is judged by how it begins.
_NOT_HUMAN_TURN = {"scheduled", "task_notification", "peer", "host_synthetic"}
_NOT_HIS_LEAD = _NOT_HIS + (
    "[keepwarm ping]", "[self-scheduled", "[own follow-up", "[continue", "[Image: ",
    "<cross-session-message", "<agent-message", "<task-notification", "<scheduled-task",
    "<system-reminder>", "<local-command", "Caveat: The messages below were generated",
    "(Re-invocation of", "This session is being continued")
_APP_BLOCK_LEAD = ("<system-reminder>", "[Image: ")   # blocks the app adds inside a typed message
_SYSREM_SPAN = re.compile(r"<system-reminder>.*?(?:</system-reminder>|\Z)", re.S)
_LOCAL_SPAN = re.compile(r"<local-command-(stdout|stderr|caveat)>.*?(?:</local-command-\1>|\Z)", re.S)
_BASH_OUT = re.compile(r"<bash-(stdout|stderr)>.*?(?:</bash-\1>|\Z)", re.S)
_BASH_IN = re.compile(r"<bash-input>(.*?)</bash-input>", re.S)
_CMD_NAME = re.compile(r"<command-name>\s*(.*?)\s*</command-name>", re.S)
_CMD_ARGS = re.compile(r"<command-args>(.*?)</command-args>", re.S)
_BARE_COMMAND = re.compile(r"^/[\w:.-]+$")      # a slash command with no words of his after it


def _unqueue(o):
    """A message he sent while the assistant worked is stored as an attachment of type
    `queued_command`, not as a user line: 121 of the 344 messages he typed in one 18-day session of
    December 2026, in neither `session` nor `said` until 2026-12-11. Returned as the user line it
    stands for, its origin kept (an old record without one is his when its mode is `prompt`, a
    notification otherwise); any other line unchanged."""
    if o.get("type") != "attachment":
        return o
    a = o.get("attachment") or {}
    if a.get("type") != "queued_command" or not a.get("prompt"):
        return o
    org = a.get("origin")
    if not isinstance(org, dict):
        org = {"kind": "human" if a.get("commandMode") == "prompt" else a.get("commandMode") or "queued"}
    return {"type": "user", "message": {"role": "user", "content": a["prompt"]}, "origin": org,
            "isMeta": a.get("isMeta"), **{k: o.get(k) for k in ("timestamp", "uuid", "isSidechain")}}


def _unwrap_typed(s):
    """A typed text without the app's wrappers: its reminders and command output gone, a slash
    command as `/name args`, a shell command typed into the app as `! command`."""
    s = _LOCAL_SPAN.sub("", _SYSREM_SPAN.sub("", s))
    if "<command-name>" in s:
        name, args = _CMD_NAME.search(s), _CMD_ARGS.search(s)
        s = ((name.group(1) if name else "") + " " + (args.group(1).strip() if args else "")).strip()
    if "<bash-input>" in s:
        s = _BASH_IN.sub(lambda mt: "! " + mt.group(1).strip(), _BASH_OUT.sub("", s))
    return s.strip()


def _by_a_program(o):
    """A prompt a program sent. `claude -p` started by a session inside the desktop app inherits the app's
    `entrypoint`, so the mark above misses it; its prompt says `promptSource: sdk` and names no origin, where
    everything typed in the app says `origin: human`. In the 20 days to 31 December 2026, 2,723 such prompts
    stood among his typed words beside 2,209 he typed, most of them copies of notes put to a judge."""
    return (o.get("type") == "user" and o.get("promptSource") == "sdk" and not isinstance(o.get("origin"), dict)
            and o.get("turnOrigin") in (None, "sdk"))


def _is_programs_run(lines):
    """Whether a transcript is a program's run and no session of his: its first prompt is a program's."""
    for o in lines:
        if o.get("type") == "user" and not o.get("isMeta"):
            return _by_a_program(o)
    return False


def _typed_by_him(o):
    """The texts he typed in one transcript line, quotes still in; [] for a line he did not type
    (a tool's result, a skill's body, a timer's prompt, a notification, another session's message,
    a program's prompt). Until 2026-12-11 `said` dropped every message that began with `<`, which
    took every reply of his that opens with the app's `<!-- reply N -->` marker (97 of the 344 he
    typed in one session), and a reminder the app put in the same text took his words with it."""
    o = _unqueue(o)
    if o.get("type") != "user" or o.get("isSidechain") or o.get("isCompactSummary"):
        return []
    if str(o.get("entrypoint") or "").startswith("sdk"):
        return []
    org = o.get("origin")
    known = isinstance(org, dict)
    if known and org.get("kind") != "human":
        return []
    if not known and (o.get("isMeta") or o.get("turnOrigin") in _NOT_HUMAN_TURN):
        return []
    if _by_a_program(o):
        return []
    msg = o.get("message") or {}
    if msg.get("role", "user") != "user":
        return []
    cont = msg.get("content")
    if isinstance(cont, str):
        texts = [cont]
    elif isinstance(cont, list):
        if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in cont):
            return []
        texts = [b.get("text") or "" for b in cont if isinstance(b, dict) and b.get("type") == "text"]
    else:
        return []
    out = []
    for t in texts:
        s = t.strip()
        if not s or s.startswith(_APP_BLOCK_LEAD) or (not known and s.startswith(_NOT_HIS_LEAD)):
            continue
        s = _unwrap_typed(s)
        if not s or _BARE_COMMAND.match(s):
            continue
        # Lines from before the origin marks: what still opens with a tag, or carries injected
        # instructions or a hand-back, is the harness's.
        if not known and (s.startswith("<") or any(mk in s for mk in _NOISE)
                          or any(mk in s for mk in _NOT_HIS)):
            continue
        out.append(s)
    return out


# --- Fyr's chat -------------------------------------------------------------
# Claude Code's folder for sessions started in ~/.fyr holds the chat of Fyr, his assistant, run by
# its sidecar through the Agent SDK, whose Claude Code (2.1.74) marks no line with who started it.
# Told apart from Fyr's code (2026-12-11), three kinds of prompt arrive there:
# - what Fyr writes itself: the heartbeat (sidecar/src/heartbeat-change.ts), its keepwarm line, the
#   March heartbeat "Review my current tasks" (src-tauri/src/heartbeat.rs) and the line that taught
#   it his name (session.ts): _FYR_OWN;
# - what a Claude Code session typed into the chat window through the app's test port, to try a
#   change (a question to see what the chat knows of him, a trial that replayed his March questions):
#   the window gets it as it gets his typing, and only the sending session's own transcript shows
#   it, as a tool call carrying the words: _session_sent;
# - what he typed, with what Fyr adds for the model taken off (session.ts send, later.ts withKept).
_FYR_FOLDER = re.sub(r"[/.]", "-", os.path.join(HOME, ".fyr"))
_FYR_OWN = re.compile(r"^(?:\[keepwarm ping\]|It is \w+, \d{1,2} \w+ \d{4}, \d{2}:\d{2} where he is\."
                      r"|Heartbeat[.:]|Review my current tasks\. Check for:|Remember: My name is )")
_FYR_ADDED = (re.compile(r"\A\[Since your last turn, without you: .*?\]\n\n", re.S),
              re.compile(r"\n\n\[Kept for later, \d+ in all\..*\Z", re.S),
              re.compile(r"\n\n\[Bifogade bilder — läs med Read-verktyget:\].*\Z", re.S))
#: A session's tool call that typed a message is written before the message reaches Fyr: 2 to 218
#: seconds before, for the 57 such messages of November and December 2026 (a trial's loop typed
#: one question after another for five minutes). A call after the message is a session quoting him
#: (a report of his read back 71 seconds after he sent it), and one ten minutes before was code that
#: defines a button's label ("Visa ändå", which he pressed); neither counts.
_SENT_BEFORE, _SENT_AFTER = 300, 0
_SENT_RULES = 2        # raised when _session_sent changes, so every message is judged again


def _fyr_his(text):
    """His message in Fyr's chat without what Fyr adds to it for the model; None for a prompt
    Fyr wrote itself."""
    if _FYR_OWN.match(text):
        return None
    for rx in _FYR_ADDED:
        text = rx.sub("", text)
    return text.strip() or None


def _epoch(stamp):
    import datetime as _dt
    try:
        return _dt.datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def _strings(x):
    """Every string inside a tool call's input."""
    if isinstance(x, str):
        yield x
    elif isinstance(x, dict):
        for v in x.values():
            yield from _strings(v)
    elif isinstance(x, list):
        for v in x:
            yield from _strings(v)


def _sent_key(text):
    """The words a session's tool call carries when it typed `text`: the first line, cut before a
    quote or a backslash (JSON escapes those) and at 60 characters."""
    first = re.split(r'["\\]', text.strip().split("\n", 1)[0], maxsplit=1)[0].strip()
    return first[:60]


def _session_sent(cands, roots, skip_folder):
    """Which of `cands` ({id: (text, epoch seconds)}) a Claude Code session typed: those whose words
    stand in a tool call of another transcript made in the _SENT_BEFORE seconds before the message
    reached Fyr. A short message (under 12 characters, "Hej") counts only when
    the call carries it as a whole quoted string. Only transcripts written since the earliest such
    window are searched. rg lists the files, then each file's matching lines are read one at a
    time: on 2026-12-11 a first version of this search that kept rg's whole output in memory grew
    to 19.6 GB, filled the disk with swap and restarted the Mac. Raises when a search fails, so the
    caller keeps the old rows rather than guessing."""
    keys = {}
    for cid, (text, when) in cands.items():
        k = _sent_key(text)
        if len(k) >= 2:
            keys.setdefault(k, []).append((cid, when))
    if not keys:
        return set()
    lo = min(when for owners in keys.values() for _, when in owners) - _SENT_BEFORE
    files = []
    for root in roots:
        for dirpath, dirnames, filenames in os.walk(root):
            if os.path.basename(dirpath) == skip_folder:
                dirnames[:] = []
                continue
            for fn in filenames:
                if fn.endswith(".jsonl"):
                    p = os.path.join(dirpath, fn)
                    try:
                        if os.stat(p).st_mtime >= lo:
                            files.append(p)
                    except OSError:
                        pass
    import tempfile
    escaped = {k: json.dumps(k)[1:-1] for k in keys}       # the same words, non-ASCII escaped
    patterns = set()
    for k in keys:
        for w in {k, escaped[k]}:
            # A short key is searched only as a quoted string ('Hej', \"Hej\" inside JSON), or
            # every transcript would match it.
            patterns |= {w} if len(k) >= 12 else {f"'{w}'", f'\\"{w}\\"', f"`{w}`"}
    sent = set()
    with tempfile.TemporaryDirectory() as d:
        pats = os.path.join(d, "keys.txt")
        Path(pats).write_text("\n".join(patterns) + "\n", encoding="utf-8")
        matched = []
        for i in range(0, len(files), 400):
            r = subprocess.run(["rg", "-F", "-l", "-f", pats, "--", *files[i:i + 400]],
                               capture_output=True, text=True)
            if r.returncode not in (0, 1):
                raise RuntimeError(f"rg failed ({r.returncode}): {r.stderr.strip()[:300]}")
            matched += [ln for ln in r.stdout.splitlines() if ln]
        for path in matched:
            with subprocess.Popen(["rg", "-F", "--no-filename", "-f", pats, "--", path],
                                  stdout=subprocess.PIPE, encoding="utf-8", errors="replace") as p:
                lines = list(_sent_lines(p.stdout, keys, escaped))
            if p.returncode not in (0, 1):
                raise RuntimeError(f"rg failed reading {path}")
            for when, val_keys in lines:
                for k in val_keys:
                    for cid, sent_at in keys[k]:
                        if sent_at - _SENT_BEFORE <= when <= sent_at + _SENT_AFTER:
                            sent.add(cid)
    return sent


def _sent_lines(stream, keys, escaped):
    """(time, keys its tool calls carry) for each assistant line of a transcript stream that
    carries one, read one line at a time."""
    for line in stream or ():
        if '"tool_use"' not in line:
            continue
        try:
            o = json.loads(line)
        except Exception:
            continue
        when = _epoch(o.get("timestamp")) if o.get("type") == "assistant" else None
        if when is None:
            continue
        found = set()
        for blk in (o.get("message") or {}).get("content") or []:
            if not (isinstance(blk, dict) and blk.get("type") == "tool_use"):
                continue
            for val in _strings(blk.get("input")):
                for k in keys:
                    if k not in val and escaped[k] not in val:
                        continue
                    if len(k) < 12 and not re.search(r"([\"'`])" + re.escape(k) + r"\1", val):
                        continue
                    found.add(k)
        if found:
            yield when, found


def _fyr_verdicts_path():
    return os.path.join(os.path.dirname(_FINGERPRINT_FILE), "fyr-chat-senders.json")


def _load_fyr_verdicts():
    """{session/line id: True when a session typed it} for the Fyr chat messages judged so far. A
    message does not change once written, so each is judged once."""
    try:
        with open(_fyr_verdicts_path()) as fh:
            d = json.load(fh)
        return d["verdicts"] if d.get("rules") == _SENT_RULES else {}
    except Exception:
        return {}


def _save_fyr_verdicts(verdicts):
    path = _fyr_verdicts_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(f"{path}.tmp", "w") as fh:
            json.dump({"rules": _SENT_RULES, "verdicts": verdicts}, fh)
        os.replace(f"{path}.tmp", path)
    except Exception:
        pass


def _keep_unread(kind, path, source_id):
    """A file read but not used this run: its rows are kept, and it is read again next run."""
    _PENDING_FILE_FPS.setdefault(kind, {})[str(path)] = None
    _CARRIED_SOURCES.setdefault(kind, set()).add(source_id)
    _READ_SOURCES.get(kind, set()).discard(source_id)


#: Claude Code's own record of what he typed: one line per prompt with its text, project,
#: time and, from late 2025, its session. The transcripts before about January 2026 are gone
#: (Claude Code deleted them, `incident_cc_transcript_cleanup_2026-09-08.md`), but this file
#: reaches back to 2025-09-29, so it fills `said` where no transcript survives (2026-10-18).
PROMPT_HISTORY = os.environ.get("MANNAMINNE_PROMPT_HISTORY",
                                os.path.join(HOME, ".claude/history.jsonl"))
_PASTED = re.compile(r"\[(Pasted text|Image) #\d+[^\]]*\]")


def _said_from_history(seen_sids, path=None):
    """`said` rows for sessions whose transcript no longer exists, from the prompt history.
    A session that still has a transcript is skipped, since the transcript holds everything.
    Lines without a session (the oldest) are grouped per project and day. Pasted text is left
    out: it is what he pasted, not what he wrote. A slash command is kept only with the words he
    typed after it, and terminal output pasted into the prompt (it carries escape codes) is left
    out, as the transcripts are read (_typed_by_him)."""
    # Read at call time, so a test (or another machine) can point it elsewhere.
    path = path or os.environ.get("MANNAMINNE_PROMPT_HISTORY", PROMPT_HISTORY)
    try:
        fh = open(path, encoding="utf-8", errors="replace")
    except OSError:
        return
    groups = {}
    with fh:
        for line in fh:
            try:
                o = json.loads(line)
            except Exception:
                continue
            t = _PASTED.sub("", o.get("display") or "").strip()
            if (not t or t.startswith("<") or _BARE_COMMAND.match(t) or "\x1b" in t
                    or any(m in t for m in _NOISE) or any(m in t for m in _NOT_HIS)):
                continue
            ts = o.get("timestamp") or 0
            day = time.strftime("%Y-%m-%d", time.localtime(ts / 1000)) if ts else ""
            # The project name the transcripts get: the folder path with "/" as "-", last part.
            proj = (o.get("project") or "").replace("/", "-").rsplit("-", 1)[-1] or "unknown"
            sid = o.get("sessionId") or f"h-{proj}-{day}"
            if sid in seen_sids:
                continue
            groups.setdefault(sid, (proj, []))[1].append((day, t))
    for sid, (proj, items) in groups.items():
        yield from _said_rows(f"said:{sid}", proj, items)


def discover_said():
    """What Fredrik himself typed into Claude Code, one row per user message
    (built 2026-10-18, so a session can look up what he said about a thing before
    predicting what he would say). The `session` kind holds the same words mixed
    with the assistant's; this kind holds his alone, so a search can be scoped to
    his voice. Same roots as discover_sessions. source_id is one per session file, so the per-file skip's carry
    keeps every message of an unchanged file; chunk_idx runs over the messages.
    Who typed a line is judged by _typed_by_him (messages sent while the assistant
    worked included, 2026-12-11), what he quoted is left out by _his_words, and
    Fyr's chat keeps only his messages (_fyr_said_rows)."""
    paths, away = _readable_session_roots("said")
    seen_sids, fyr = set(), []
    for base in paths:
        for f in sorted(glob.glob(os.path.join(base, "*/*.jsonl"))):
            if "subagent" in f:
                continue
            sid = Path(f).stem
            if sid in seen_sids:
                continue
            source_id = f"said:{sid}"
            if _unchanged("said", f, source_id=source_id):
                seen_sids.add(sid)
                continue
            msgs, talk = _said_messages(f)
            if not talk:
                # A live file with no turns (the app renaming a moved session) leaves the session
                # to the archive's copy, as discover_sessions does.
                continue
            seen_sids.add(sid)
            _READ_SOURCES.setdefault("said", set()).add(source_id)
            proj = Path(f).parent.name.rsplit("-", 1)[-1]
            if Path(f).parent.name == _FYR_FOLDER:
                fyr.append((f, sid, proj, msgs))
            else:
                yield from _said_rows(source_id, proj, msgs)
    yield from _fyr_said_rows(fyr, paths, away)
    # The prompt history fills in sessions whose transcript is gone; with a disk away it cannot
    # tell those from sessions that are only on that disk, whose rows it would overwrite.
    if not away:
        yield from _said_from_history(seen_sids)


def _said_messages(path):
    """([(day, text, line id, epoch seconds)] for each text he typed in a transcript, in order;
    whether the file holds any turn at all)."""
    out, talk = [], False
    try:
        fh = open(path, encoding="utf-8", errors="replace")
    except Exception:
        return out, talk
    with fh:
        for n, line in enumerate(fh):
            try:
                o = json.loads(line)
            except Exception:
                continue
            if not isinstance(o, dict):
                continue
            talk = talk or o.get("type") in ("user", "assistant", "attachment")
            texts = _typed_by_him(o)
            stamp = o.get("timestamp") or ""
            for i, t in enumerate(texts):
                out.append((stamp[:10], t, f"{o.get('uuid') or n}.{i}", _epoch(stamp)))
    return out, talk


def _said_rows(source_id, proj, msgs):
    """`said` rows for one session's messages, chunk_idx running over all of them."""
    k = 0
    for created, t, *_ in msgs:
        words = _his_words(t)
        if not words or len(words) > 12000:        # mostly pasted material
            continue
        title = words[:80].replace("\x00", "")
        for _, ch in chunk_said(words):
            ch = ch.replace("\x00", "")
            yield (f"{source_id}#{k}", "said", source_id, k, proj, title, ch, created, created, h(ch))
            k += 1


def _fyr_said_rows(files, roots, away=False):
    """`said` rows for Fyr's chat sessions: his messages only. Fyr's own prompts are left out by
    their shape, and a message a Claude Code session typed into the window by _session_sent,
    judged once per message (_load_fyr_verdicts). When that search fails the sessions keep their
    old rows and are read again next run. With a disk away (`away`) the session that typed a
    message can be on it, so the verdicts are used for this run's rows but not kept, and the
    files are read again next run."""
    verdicts = _load_fyr_verdicts()
    pending = {}
    for _, sid, _, msgs in files:
        for _, t, lid, when in msgs:
            words = _fyr_his(t)
            cid = f"{sid}/{lid}"
            if words is not None and cid not in verdicts and when is not None:
                pending[cid] = (_his_words(words), when)
    failed = False
    if pending:
        try:
            sent = _session_sent(pending, roots, _FYR_FOLDER)
            verdicts.update({cid: cid in sent for cid in pending})
            if not away:
                _save_fyr_verdicts(verdicts)
        except Exception as e:
            failed = True
            print(f"  said: could not tell Fyr chat messages a session typed from his ({e}); "
                  "those sessions keep their rows and are read again next run", file=sys.stderr, flush=True)
    for f, sid, proj, msgs in files:
        source_id = f"said:{sid}"
        if failed and any(f"{sid}/{lid}" in pending for _, _, lid, _ in msgs):
            _keep_unread("said", f, source_id)
            continue
        if away and any(f"{sid}/{lid}" in pending for _, _, lid, _ in msgs):
            _PENDING_FILE_FPS.setdefault("said", {})[str(f)] = None
        his = [(day, words, lid, when) for day, t, lid, when in msgs
               if (words := _fyr_his(t)) is not None and not verdicts.get(f"{sid}/{lid}", False)]
        yield from _said_rows(source_id, proj, his)


# --- email (mbox: Gmail Takeout + curated subsets) --------------------------
# Streaming parser — never loads the whole file (the Gmail Takeout is 4.7 GB).
# Dedups by Message-ID across all mboxes; reports unique-new per file.

MBOX_SOURCES = [
    ("takeout2014",
     "/Volumes/FERMI/MacMini-archives additions/demeter_2017_drive/"
     "emails_documents_2014/All mail Including Spam and Trash-2.mbox"),
    ("deliberus",
     os.path.join(HOME, "Projects/deliberus/archive/demeter_2017_dropbox/"
                        "excavated_emails/deliberus_relevant.mbox")),
]

def _strip_html(s: str) -> str:
    s = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", s)
    s = re.sub(r"(?s)<[^>]+>", " ", s)
    s = _htmllib.unescape(s)
    s = re.sub(r"[ \t]+", " ", s)
    s = re.sub(r"\n\s*\n+", "\n\n", s)
    return s.strip()

_ENVELOPE = re.compile(rb"^From \S+ (Mon|Tue|Wed|Thu|Fri|Sat|Sun) [A-Z][a-z][a-z] +\d")

def _iter_mbox(path):
    """Yield raw message bytes one at a time. Splits on a `From <id> <Weekday>
    <Mon> <DD> …` envelope line (Gmail Takeout / Apple Mail format) — these are
    NOT reliably blank-preceded, so match the envelope shape directly. The strict
    regex avoids false splits on body lines that merely start with 'From '.
    Memory-safe for multi-GB mboxes (streams one message at a time)."""
    buf = bytearray()
    with open(path, "rb") as fh:
        for line in fh:
            if _ENVELOPE.match(line):
                if buf:
                    yield bytes(buf)
                    buf = bytearray()
            buf += line
    if buf:
        yield bytes(buf)

def _email_body(msg) -> str:
    try:
        part = msg.get_body(preferencelist=("plain", "html"))
        if part is not None:
            content = part.get_content()
            return _strip_html(content) if part.get_content_subtype() == "html" else content
    except Exception:
        pass
    out = []                                   # fallback: walk parts
    try:
        for p in msg.walk():
            ct = p.get_content_type()
            try:
                if ct == "text/plain":
                    out.append(p.get_content())
                elif ct == "text/html":
                    out.append(_strip_html(p.get_content()))
            except Exception:
                pass
    except Exception:
        pass
    return "\n".join(out)

#: Live Gmail, the other half of the email source.
#:
#: Corrected 2026-10-17: the 2014 Takeout below is the ApoEx WORK account, not the
#: personal Gmail, so the floor that starts the live half at 2014-09-04 left the
#: personal mailbox before that date out of both halves. `gmail_sweep.py
#: index-missing` closed it for swept mail and `gmail_backfill.py` for the rest
#: (2026-10-18, 43,006 messages), so the floor no longer hides anything.
#:
#: The mbox archives stop at **Sept 2014** (a Takeout taken then), so everything
#: since was unsearchable — a twelve-year hole in the middle of the corpus, and
#: the single largest gap in it. The design doc named the two ways to close it
#: (a fresh Takeout, or the live API) and neither was built.
#:
#: This uses the live API through `gws`, which already holds Fredrik's OAuth in
#: the macOS keyring, so no credential is extracted, copied or handled here — the
#: token never enters this process. The cost is one subprocess per message, which
#: is why the fetch is pooled; it is still bounded by the network, not the CPU.
#:
#: Dedup is free: a message is keyed by `email:{h(Message-ID)}`, the SAME id the
#: mbox path emits, so a message present in both archives and Gmail simply upserts
#: onto itself rather than appearing twice.
GMAIL_LIVE = os.environ.get("MANNAMINNE_GMAIL_LIVE", "1") != "0"
#: Spam is noise; trash is not (Fredrik on the IRC logs: all older history is
#: valuable, and a deleted mail was still something that happened).
GMAIL_QUERY = os.environ.get("MANNAMINNE_GMAIL_QUERY", "-in:spam")
#: The mbox coverage ends 2014-09-05; start one day earlier so the boundary day
#: is fetched from both and deduped rather than falling between them.
GMAIL_SINCE_FLOOR = "2014/09/04"
GMAIL_WORKERS = int(os.environ.get("MANNAMINNE_GMAIL_WORKERS", "16"))
_GMAIL_STATE = os.path.join(HOME, ".cache/mannaminne/gmail_state.json")


def _gmail_state():
    try:
        with open(_GMAIL_STATE) as fh:
            return json.load(fh)
    except Exception:
        return {"watermark_ms": 0, "retry_ids": []}


def _save_gmail_state(state):
    os.makedirs(os.path.dirname(_GMAIL_STATE), exist_ok=True)
    tmp = _GMAIL_STATE + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(state, fh)
    os.replace(tmp, _GMAIL_STATE)


#: `gws` is a mise SHIM, so it exists only on an interactive PATH. Under launchd
#: the nightly ingest got a minimal PATH and every live-Gmail sync died with
#: `[Errno 2] No such file or directory: 'gws'` — logged, exit 0, archives
#: preserved, and therefore invisible: no new mail was indexed between the
#: 2026-08-13 backfill and 2026-08-19, while the job reported success. A
#: load-bearing external tool must not depend on an ambient PATH.
_GWS_FALLBACKS = (
    os.path.expanduser("~/.local/share/mise/shims/gws"),
    os.path.expanduser("~/.local/bin/gws"),
    "/opt/homebrew/bin/gws",
)

def _gws_bin() -> str:
    explicit = os.environ.get("MANNAMINNE_GWS_BIN")
    if explicit:
        return explicit
    found = shutil.which("gws")
    if found:
        return found
    for cand in _GWS_FALLBACKS:
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return "gws"          # let the caller fail with the familiar ENOENT

def _gws_json(args, timeout=60):
    """Run a `gws` command and parse its JSON. gws prints a keyring banner before
    the payload on some paths, so parse from the first brace rather than the first
    byte."""
    out = subprocess.run([_gws_bin(), *args], capture_output=True, text=True, timeout=timeout)
    if out.returncode != 0:
        raise RuntimeError((out.stderr or out.stdout or "gws failed").strip()[:200])
    s = out.stdout
    i = s.find("{")
    if i < 0:
        raise RuntimeError("gws returned no JSON")
    return json.loads(s[i:])


def _gmail_list_ids(query):
    """All message ids matching `query`, oldest-first is not guaranteed by the API
    so the caller must not rely on order."""
    ids, token = [], None
    while True:
        params = {"userId": "me", "q": query, "maxResults": 500}
        if token:
            params["pageToken"] = token
        page = _gws_json(["gmail", "users", "messages", "list", "--params", json.dumps(params)])
        ids.extend(m["id"] for m in page.get("messages") or [])
        token = page.get("nextPageToken")
        if not token:
            return ids


def _gmail_fetch_raw(mid):
    """(rfc822-bytes, internalDate-ms) for one message, or None when it cannot be
    read. `format=raw` hands back the original message, so the SAME parser the
    mbox path uses applies unchanged."""
    d = _gws_json(["gmail", "users", "messages", "get", "--params",
                   json.dumps({"userId": "me", "id": mid, "format": "raw"})])
    raw = d.get("raw")
    if not raw:
        return None
    import base64
    return base64.urlsafe_b64decode(raw.encode()), int(d.get("internalDate") or 0)


def _gmail_live_messages():
    """Yield (rfc822-bytes, internalDate-ms), newest work first is irrelevant —
    what matters is that the watermark only advances past messages that actually
    parsed, so an interrupted run resumes instead of skipping a hole."""
    state = _gmail_state()
    since_ms = int(state.get("watermark_ms") or 0)
    if since_ms:
        # Two days of overlap absorbs clock skew and same-second boundaries; the
        # duplicates cost nothing because the Message-ID id upserts onto itself.
        day = time.strftime("%Y/%m/%d", time.gmtime(since_ms / 1000 - 2 * 86400))
    else:
        day = GMAIL_SINCE_FLOOR
    query = f"after:{day} {GMAIL_QUERY}".strip()
    listed = _gmail_list_ids(query)
    # OLDEST-first. The API returns newest-first, but the watermark is a high-water
    # mark: walking oldest-first makes the completed set a contiguous prefix, so a
    # run killed at hour three resumes where it stopped instead of re-fetching
    # everything or, worse, skipping the middle. Out-of-order completion inside the
    # pool can overshoot by at most `workers` messages, which the two-day query
    # overlap absorbs.
    ids = list(dict.fromkeys(list(state.get("retry_ids") or []) + listed[::-1]))
    if not ids:
        print("  email/gmail-live: nothing new", flush=True)
        return
    print(f"  email/gmail-live: {len(ids)} message(s) to fetch (query: {query})", flush=True)
    failed, highest, done = [], since_ms, 0

    def _checkpoint():
        _save_gmail_state({"watermark_ms": highest, "retry_ids": failed[:5000]})

    with concurrent.futures.ThreadPoolExecutor(max_workers=GMAIL_WORKERS) as pool:
        futures = {pool.submit(_gmail_fetch_raw, i): i for i in ids}
        for fut in concurrent.futures.as_completed(futures):
            mid = futures[fut]
            try:
                got = fut.result()
            except KeyboardInterrupt:
                raise
            except BaseException:               # one bad message never ends the run
                failed.append(mid)
                continue
            if not got:
                failed.append(mid)
                continue
            raw, internal = got
            done += 1
            if internal > highest:
                highest = internal
            if done % 1000 == 0:                   # survive a kill mid-backfill
                _checkpoint()
                print(f"  email/gmail-live: {done}/{len(ids)} fetched", flush=True)
            yield raw, internal
    # Only advance past what actually came back, and carry the failures forward so
    # the next run retries them by id rather than leaving a silent hole.
    _checkpoint()
    print(f"  email/gmail-live: {done} fetched, {len(failed)} failed (retried next run)", flush=True)


def _email_rows(raw, seen, fallback_epoch_ms=0):
    """Parse one RFC822 message and yield its chunk rows. Shared by the mbox and
    live-Gmail paths so the two can never drift apart in how a message is keyed,
    titled or chunked."""
    if raw.startswith(b"From "):                   # strip mbox envelope separator
        nl = raw.find(b"\n")
        raw = raw[nl + 1:] if nl != -1 else raw
    try:
        msg = email.message_from_bytes(raw, policy=_emailpolicy.default)
    except Exception:
        return
    def hdr(*names):
        """One header as text, never raising.

        `policy=default` parses structured headers lazily, so `str()` on an
        address header is where a MALFORMED one finally blows up — e.g. a raw
        CR/LF inside a From:/To: value raises "address parts cannot contain CR or
        LF". A single such message out of 123 338 aborted the whole 2026-08-13
        Gmail backfill at 21%: the generator died, and every remaining message
        went unfetched. One unparseable header must cost that ONE header, never
        the run. Falls back to the raw undecoded value, then to empty."""
        for n in names:
            try:
                v = msg.get(n)
            except Exception:
                continue
            if v is None:
                continue
            try:
                return str(v).strip()
            except Exception:
                try:                            # raw source, bypassing the parser
                    return str(msg.get_raw(n) if hasattr(msg, "get_raw") else v.encode()).strip()
                except Exception:
                    continue
        return ""

    mid = hdr("Message-ID", "Message-Id").strip("<>")
    subj = hdr("Subject")
    frm = hdr("From")
    to = hdr("To")
    datehdr = hdr("Date")
    body = _email_body(msg) or ""
    if not subj and not body:
        return
    key = mid or h(f"{datehdr}|{frm}|{subj}|{len(body)}")
    if key in seen:
        return
    seen.add(key)
    created = ""
    try:
        dt = _emailutils.parsedate_to_datetime(datehdr)
        if dt:
            created = dt.strftime("%Y-%m-%d")
    except Exception:
        pass
    if not created and fallback_epoch_ms:          # a malformed Date: header
        created = time.strftime("%Y-%m-%d", time.gmtime(fallback_epoch_ms / 1000))
    title = subj or (frm[:60] if frm else "(no subject)")
    full = f"{subj}\nFrom: {frm}\nTo: {to}\nDate: {datehdr}\n\n{body}"
    yield from _rows("email", f"email:{h(key)}", "gmail", title, full, created)


def discover_email():
    # Mail is never pruned. A message missing this run was deleted from Gmail,
    # sits in an archive that was not re-read, or sits on a drive that is not
    # plugged in; none of these means it should leave the index, and the
    # archive is what makes deleting from Gmail safe. Before 2026-10-17 email
    # was marked partial only on the two paths below, so an unmounted FERMI or
    # a changed archive file let the prune delete every message it had not
    # just read.
    _PARTIAL_KINDS.add("email")
    mbox_paths = [path for _label, path in MBOX_SOURCES]
    mbox_stale = True
    if GMAIL_LIVE:
        # The archives never change, so their fingerprint would skip the WHOLE
        # source and the live half with it. Skip only the 4.7 GB re-parse, and
        # mark the kind PARTIAL so the orphan-prune cannot mistake the un-emitted
        # archive chunks for deleted ones.
        try:
            _skip_if_unchanged("email", mbox_paths)
        except SourceUnchanged:
            mbox_stale = False
            _PARTIAL_KINDS.add("email")
    else:
        _skip_if_unchanged("email", mbox_paths)
    seen = set()
    if mbox_stale:
        for label, path in MBOX_SOURCES:
            if not os.path.exists(path):
                print(f"  (email/{label}: missing at {path})", flush=True)
                continue
            nmsg = nuniq = 0
            for raw in _iter_mbox(path):
                nmsg += 1
                before = len(seen)
                yield from _email_rows(raw, seen)
                nuniq += len(seen) - before
            print(f"  email/{label}: {nmsg} msgs → {nuniq} unique-new", flush=True)
    else:
        print("  email/mbox: unchanged — archives kept, live Gmail only", flush=True)
    if GMAIL_LIVE:
        try:
            for raw, internal in _gmail_live_messages():
                yield from _email_rows(raw, seen, internal)
        except Exception as e:
            # A live-API failure must never look like "these emails are gone".
            _PARTIAL_KINDS.add("email")
            print(f"  email/gmail-live: FAILED ({e}) — archives preserved", flush=True)

# --- Things 3 (the 7k-task goldmine — local SQLite, read-only) ---------------
# Things3 stores everything in TMTask (type 0=task, 1=project, 2=heading) under a
# per-install Group Container. We index non-trashed TASKS (open + completed — the
# completed ones are historical needles), with area/project title as context.
# creationDate is a Unix epoch (verified: 2013–2025 range), not Core Data.

def discover_things3():
    import sqlite3
    base = Path(HOME) / "Library/Group Containers/JLMPQHK86H.com.culturedcode.ThingsMac"
    dbs = sorted(glob.glob(str(base / "ThingsData-*/Things Database.thingsdatabase/main.sqlite")))
    if not dbs:
        print("  (things3: no DB found)", flush=True)
        return
    _skip_if_unchanged("things3", dbs)
    db = dbs[-1]
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    cur = con.cursor()
    cur.execute("""
        SELECT t.uuid AS uuid, t.title AS title, t.notes AS notes, t.status AS status,
               t.creationDate AS created, a.title AS area_title, p.title AS project_title
        FROM TMTask t
        LEFT JOIN TMArea a ON t.area = a.uuid
        LEFT JOIN TMTask p ON t.project = p.uuid
        WHERE t.trashed = 0 AND t.type = 0
    """)
    n = 0
    for r in cur.fetchall():
        title = (r["title"] or "").strip()
        notes = (r["notes"] or "").strip()
        if not title and not notes:
            continue
        ctx = (r["project_title"] or r["area_title"] or "").strip()
        status = "done" if r["status"] == 3 else "open"
        created = ""
        if r["created"]:
            try:
                created = time.strftime("%Y-%m-%d", time.gmtime(float(r["created"])))
            except Exception:
                pass
        head = f"[{ctx}] {title} ({status})" if ctx else f"{title} ({status})"
        full = f"{head}\n{notes}" if notes else head
        yield from _rows("things3", f"things3:{r['uuid']}", "things3", title or ctx or "task", full, created)
        n += 1
    con.close()
    print(f"  things3: {n} tasks", flush=True)

# --- Fyr (the aggregator brain — FalkorDB task graph on Darwin, read-only) ----
# Fyr aggregates personal + project todos as :Task nodes in a per-user FalkorDB
# graph (fyr-<uuid>) on darwin.home:6380. One read captures both the TickTick
# life-todos Fyr already mirrors AND the project TODO.md tasks. We index
# name + summary (+ source/status as context). Tasks carry no embeddings in Fyr
# (structural only); semantic comes from mannaminne's own embed once it resumes.

def discover_fyr():
    try:
        from falkordb import FalkorDB
    except ImportError:
        print("  (fyr: falkordb client not installed — pip install falkordb)", flush=True)
        return
    host = os.environ.get("MANNAMINNE_FALKOR_HOST", "darwin.home")
    try:
        client = FalkorDB(host=host, port=6380, password="falkordb")
        graphs = [g for g in client.list_graphs() if str(g).startswith("fyr-")]
    except Exception as e:
        print(f"  (fyr: FalkorDB unreachable at {host}:6380: {type(e).__name__})", flush=True)
        return
    if not graphs:
        print("  (fyr: no fyr-* graph found)", flush=True)
        return
    n = 0
    for gname in graphs:
        g = client.select_graph(gname)
        try:
            res = g.query("MATCH (t:Task) RETURN t.uuid, t.name, t.summary, "
                          "t.status, t.external_source, t.created_at")
        except Exception:
            continue
        for rec in res.result_set:
            uuid, name, summary, status, ext, created = (list(rec) + [None] * 6)[:6]
            name = (name or "").strip()
            summary = (summary or "").strip()
            if not name and not summary:
                continue
            head = f"{name} [{ext or 'fyr'}/{status or '?'}]"
            full = f"{head}\n{summary}" if summary else head
            created_s = ""
            if created:
                try:
                    v = float(created)
                    if v > 1e11:                 # Fyr stores created_at in epoch MS
                        v /= 1000.0
                    created_s = time.strftime("%Y-%m-%d", time.gmtime(v))
                except Exception:
                    created_s = str(created)[:10]
            yield from _rows("fyr", f"fyr:{uuid}", "fyr", name or "task", full, created_s)
            n += 1
    print(f"  fyr: {n} tasks", flush=True)

# --- Screenshots + Photos (Apple Vision OCR via ocrmac, + osxphotos labels) ---
# Two image troves, both indexed as source_kind 'screenshot':
#  (1) Mac screenshots archived on FERMI (~5k PNGs)
#  (2) iPhone screenshots + label-rich photos in the Photos library (originals
#      local on FERMI). osxphotos gives file paths + Apple's scene/object labels;
#      ocrmac (Apple Vision) extracts the text (Apple's own OCR isn't exposed for
#      this non-active library). OCR is cached to disk so re-runs skip the work.
#  OCR only screenshots (text-bearing); index labels for ALL photos.

_OCR_CACHE = Path(HOME) / ".cache/mannaminne/ocr_cache.json"
_FERMI_SS = "/Volumes/FERMI/MacMini-archives additions/Screenshots"
_FERMI_PHOTOLIB = "/Volumes/FERMI/Photos Library.photoslibrary"
# iPhone screenshot originals live in iCLOUD, not on FERMI (p.path is None), so
# OCR can't run on them from the library. osxphotos exports the full-res
# originals to VOLTA; this map lets discover_screenshots resolve a screenshot's
# original from that export (by uuid) and OCR it — same photo:{uuid} row, so no
# duplication and the nightly ingest maintains it (no clobber back to labels).
_VOLTA_SS = os.environ.get("MANNAMINNE_VOLTA_SCREENSHOTS", "/Volumes/VOLTA/screenshot-originals")
_VOLTA_ORIG_CACHE = None

def _volta_originals():
    """{uuid: fullpath} for screenshots exported to VOLTA (read from osxphotos'
    own export db). Cached per process; empty if the export/volume is absent."""
    global _VOLTA_ORIG_CACHE
    if _VOLTA_ORIG_CACHE is not None:
        return _VOLTA_ORIG_CACHE
    out = {}
    dbp = os.path.join(_VOLTA_SS, ".osxphotos_export.db")
    try:
        import sqlite3
        con = sqlite3.connect(f"file:{dbp}?mode=ro", uri=True)
        for uuid, fp in con.execute("SELECT uuid, filepath FROM export_data WHERE error IS NULL"):
            full = os.path.join(_VOLTA_SS, fp)
            if os.path.exists(full):
                out[uuid] = full
        con.close()
    except Exception:
        pass
    _VOLTA_ORIG_CACHE = out
    return out

def _ocr_text(path, cache):
    if not path:
        return ""
    if path in cache:
        return cache[path]
    txt = ""
    try:
        from ocrmac import ocrmac
        res = ocrmac.OCR(path, framework="vision").recognize()
        txt = " ".join(t for t, _c, _b in res).strip()
    except Exception:
        txt = ""
    cache[path] = txt
    return txt

#: The link inbox (added 2026-11-08): links he saves instead of keeping tabs open, written by
#: `lankar` (`~/.local/bin/lankar`, design `~/dotfiles/docs/tabs_and_links_system_2026-11-08.md`).
#: `links.jsonl` holds one line per save; `text/<id>.txt` the page's readable text, when it could be
#: fetched. One source per link, dated from its first save.
LINKS_DIR = os.path.join(HOME, "Projects/lankar")


def discover_links():
    base = Path(os.environ.get("MANNAMINNE_LINKS_DIR", LINKS_DIR))
    path = base / "links.jsonl"
    if not path.exists():
        return
    texts = sorted((base / "text").glob("*.txt")) if (base / "text").exists() else []
    marks_path = base / "marks.jsonl"
    _skip_if_unchanged("link", [str(path)] + ([str(marks_path)] if marks_path.exists() else [])
                       + [str(t) for t in texts])
    # His verdicts (lankar `mark`, ruled 2026-11-10): a hidden or gone link leaves search. Not emitting it
    # is enough: the orphan prune deletes its chunks once this kind completes. A mark covers the saves made up
    # to its time; the same page saved again later is searchable again (his word 2026-11-10).
    from datetime import datetime
    marked = {}
    if marks_path.exists():
        for line in marks_path.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                m = json.loads(line)
            except Exception:
                continue
            if m.get("mark") == "shown":
                marked.pop(m.get("id"), None)
            elif m.get("mark") in ("hidden", "gone"):
                try:
                    marked[m.get("id")] = datetime.fromisoformat(m.get("at")).timestamp()
                except Exception:
                    marked[m.get("id")] = float("inf")
    links = {}
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                r = json.loads(line)
            except Exception:
                continue
            lid = r.get("id")
            if not lid or not r.get("url"):
                continue
            if lid in marked:
                try:
                    saved = datetime.fromisoformat(r.get("saved_at")).timestamp()
                except Exception:
                    saved = 0.0
                if saved <= marked[lid]:
                    continue
            cur = links.setdefault(lid, {"url": r["url"], "title": "", "first": r.get("saved_at", ""),
                                         "last": r.get("saved_at", ""), "contexts": [], "browsers": []})
            cur["title"] = r.get("title") or cur["title"]
            cur["last"] = r.get("saved_at") or cur["last"]
            for key, val in (("contexts", r.get("context")), ("browsers", r.get("browser"))):
                if val and val not in cur[key]:
                    cur[key].append(val)
    for lid, c in links.items():
        tf = base / "text" / f"{lid}.txt"
        body = tf.read_text(encoding="utf-8", errors="replace") if tf.exists() else ""
        head = [c["title"] or c["url"], c["url"],
                f"Saved {c['first'][:10]} from {', '.join(c['browsers']) or 'unknown'}"
                + (f" ({'; '.join(c['contexts'])})" if c["contexts"] else "")]
        yield from _rows("link", f"link:{lid}", "lankar", (c["title"] or c["url"])[:120],
                         "\n".join(head) + ("\n\n" + body if body else ""),
                         c["first"][:10], updated=c["last"][:10])


def discover_screenshots():
    import json as _json
    # An unmounted FERMI or VOLTA would make this walk emit fewer rows, or rows
    # without their OCR text, and the orphan prune would then delete what the
    # index holds. The drive being away is not the data being gone: skip the kind.
    for base in (_FERMI_SS, _FERMI_PHOTOLIB, _VOLTA_SS):
        if not _volume_available(base):
            raise SourceUnavailable(f"screenshot source volume unmounted: {base}")
    if not _volta_originals():
        raise SourceUnavailable(f"no readable export db at {_VOLTA_SS}")
    cache = {}
    if _OCR_CACHE.exists():
        try:
            cache = _json.loads(_OCR_CACHE.read_text())
        except Exception:
            cache = {}
    _OCR_CACHE.parent.mkdir(parents=True, exist_ok=True)
    limit = int(os.environ.get("MANNAMINNE_SS_LIMIT", "0"))   # >0 = smoke-test cap
    n = 0

    def _flush():
        try:
            _OCR_CACHE.write_text(_json.dumps(cache))
        except Exception:
            pass

    # (1) Mac screenshots on FERMI
    for f in sorted(glob.glob(os.path.join(_FERMI_SS, "*.png")) +
                    glob.glob(os.path.join(_FERMI_SS, "*.jpg"))):
        if limit and n >= limit:
            break
        n += 1
        name = os.path.basename(f)
        # Skipped before the OCR lookup: an unchanged screenshot needs neither the
        # cache read nor the upsert. This is the single biggest kind (132k chunks).
        if _unchanged("screenshot", f, source_id=f"ss:mac:{name}"):
            continue
        txt = _ocr_text(f, cache)
        if n % 200 == 0:
            _flush()
        if not txt:
            continue
        created = time.strftime("%Y-%m-%d", time.gmtime(os.path.getmtime(f)))
        yield from _rows("screenshot", f"ss:mac:{name}", "mac-screenshot", name,
                         f"{name}\n{txt}", created)

    # (2) iPhone / Photos library — OCR screenshots, label everything
    seen_uuids = set()
    if not (limit and n >= limit):
        try:
            import osxphotos
            db = osxphotos.PhotosDB(_FERMI_PHOTOLIB)
        except Exception as e:
            print(f"  (photos: osxphotos unavailable: {type(e).__name__})", flush=True)
            db = None
        if db:
            for p in db.photos():
                if limit and n >= limit:
                    break
                n += 1
                seen_uuids.add(p.uuid)
                labels = ", ".join((p.labels or [])[:10])
                src = p.path or (_volta_originals().get(p.uuid) if p.screenshot else None)
                txt = _ocr_text(src, cache) if (src and p.screenshot) else ""
                if not txt and not labels:
                    continue
                lbl = "iphone-screenshot" if p.screenshot else "photo"
                head = p.original_filename or (p.uuid[:10] if p.uuid else "photo")
                created = p.date.strftime("%Y-%m-%d") if p.date else ""
                body = f"{head} [{labels}]" + (f"\n{txt}" if txt else "")
                yield from _rows("screenshot", f"photo:{p.uuid}", lbl, head, body, created)
                if n % 200 == 0:
                    _flush()

    # (3) Screenshots that have left the library but whose original is on VOLTA.
    # Deleting screenshots from Photos to free iCloud must not delete their text:
    # without this the walk above emits no row for them and the orphan prune drops
    # it. The row is built exactly as in (2), from the Photos record osxphotos saved
    # at export time, so its id, body and hash are unchanged and nothing re-embeds.
    if not (limit and n >= limit):
        vo = _volta_originals()
        try:
            import sqlite3
            con = sqlite3.connect(
                f"file:{os.path.join(_VOLTA_SS, '.osxphotos_export.db')}?mode=ro", uri=True)
            records = con.execute("SELECT uuid, photoinfo FROM photoinfo").fetchall()
            con.close()
        except Exception:
            records = []
            _PARTIAL_KINDS.add("screenshot")  # cannot tell which left the library: prune nothing
        for uuid, raw in records:
            if uuid in seen_uuids or uuid not in vo:
                continue
            try:
                pi = _json.loads(raw)
            except Exception:
                continue
            if not pi.get("screenshot"):
                continue
            n += 1
            labels = ", ".join((pi.get("labels") or [])[:10])
            txt = _ocr_text(vo[uuid], cache)
            if not txt and not labels:
                continue
            head = pi.get("original_filename") or uuid[:10]
            created = (pi.get("date") or "")[:10]
            body = f"{head} [{labels}]" + (f"\n{txt}" if txt else "")
            yield from _rows("screenshot", f"photo:{uuid}", "iphone-screenshot", head, body, created)
    _flush()
    print(f"  screenshots/photos: {n} images processed (OCR cached at {_OCR_CACHE})", flush=True)

# --- git commit history (the 2,924-commit-per-repo record — read-only) --------
# The "was this tried / decided / refuted before?" prior-art layer. Commit
# subject+body holds change-rationale that docs often miss; it's the append-only
# NL-over-prose corpus where semantic search unambiguously beats agentic grep
# (2026 field research). One chunk per commit (never split — research §1). LOCAL
# repos only (skip symlinks + /Volumes) so an unmounted FERMI archive can never
# trigger the orphan-prune of previously-indexed commits.

_GIT_COMMIT_MAX_CHARS = _env_int("MANNAMINNE_GIT_COMMIT_MAX_CHARS", 4000)

def _git_repos():
    # Allowlist override: MANNAMINNE_GIT_REPOS=brf-auto,dotfiles restricts to
    # those repo names (comma/os.pathsep separated). Unset → all local repos.
    # Curation: vendored/forked third-party clones carry upstream commit history
    # that is noise, not Fredrik's decision record — the allowlist is how a
    # future run scopes to his OWN repos once the set is chosen.
    allow = os.environ.get("MANNAMINNE_GIT_REPOS", "").replace(os.pathsep, ",")
    allow_set = {n.strip() for n in allow.split(",") if n.strip()} or None
    if allow_set is None:
        # Persistent curated allowlist (used by the nightly refresh + default
        # manual runs). Env override above wins for one-off scoped runs.
        try:
            cfg = (Path(HOME) / ".config/mannaminne/code_repos.txt").read_text()
            names = {ln.strip() for ln in cfg.splitlines()
                     if ln.strip() and not ln.startswith("#")}
            allow_set = names or None
        except Exception:
            allow_set = None
    roots = []
    for d in sorted(glob.glob(str(Path(HOME) / "Projects/*"))):
        p = Path(d)
        try:
            # Symlinks are FOLLOWED, not skipped — a project archived to a FERMI
            # symlink (project-archival cold-pass) stays indexed while the volume
            # is mounted ((p/'.git').is_dir() resolves through the symlink). A
            # broken symlink (volume unmounted) fails is_dir() → skipped, and the
            # project-scoped prune in cmd_ingest PRESERVES its chunks. Together
            # these make the index survive archive→restore cycles.
            if not (p / ".git").is_dir():
                continue
        except OSError:
            continue
        if allow_set is None or p.name in allow_set:
            roots.append(p)
    dotfiles = Path(HOME) / "dotfiles"
    if (dotfiles / ".git").is_dir() and (allow_set is None or "dotfiles" in allow_set):
        roots.append(dotfiles)
    return roots

def discover_git_commits():
    repos = _git_repos()
    # .git/logs/HEAD grows by one line per ref update, so its (mtime,size)
    # fingerprint changes exactly when new commits land → clean incremental skip.
    _skip_if_unchanged("git_commit", [str(r / ".git/logs/HEAD") for r in repos])
    n = 0
    for repo in repos:
        name = repo.name
        # Per-REPO skip: .git/logs/HEAD changes exactly when a ref moves, so an
        # untouched repo needs no `git log` and no re-upsert of its commits. Carried
        # by PROJECT because a repo's chunks are keyed gitcommit:<repo>:<sha>.
        if _unchanged("git_commit", str(repo / ".git/logs/HEAD"), project=name):
            continue
        try:
            out = subprocess.run(
                ["git", "-C", str(repo), "log", "--no-merges", "-z",
                 "--format=%H%x1f%an%x1f%aI%x1f%s%x1f%b"],
                capture_output=True, text=True, timeout=180,
                encoding="utf-8", errors="replace").stdout
        except Exception as e:
            print(f"  (git_commit/{name}: git log failed: {type(e).__name__})", flush=True)
            continue
        for rec in out.split("\x00"):
            if not rec.strip():
                continue
            parts = rec.split("\x1f")
            if len(parts) < 5:
                continue
            sha, author, date, subject, body = (parts + [""] * 5)[:5]
            sha = sha.strip()
            if not sha:
                continue
            created = (date or "")[:10]
            header = f"commit {sha[:8]} · {name} · {created} · {author}".strip()
            full = f"{header}\n{subject}\n\n{body}".strip()[:_GIT_COMMIT_MAX_CHARS]
            yield from _rows("git_commit", f"gitcommit:{name}:{sha}", name,
                             (subject or sha[:8])[:80], full, created,
                             chunker=_single_chunk)
            n += 1
    print(f"  git_commit: {n} commits from {len(repos)} repos", flush=True)

# --- code (cAST tree-sitter symbol chunks — the missing "where is X / what does
# X do" layer) ---------------------------------------------------------------
# Reuses discover plumbing but chunks via code_chunker (cAST split-then-merge +
# metadata header). v1 lands as a `code` source_kind in the existing `chunks`
# table (not a dedicated code_chunks table) — fastest path, all plumbing reused,
# and the project + source_kind filters cleanly separate code from life-corpus
# at query time. Dedicated symbol/line columns are the documented later refinement.
# Budget defaults to ~700 nw-chars to FIT the Darwin ctx-512 embedder (the
# standing path while the Z4 ctx-8192 accelerator is VPN-pending).

_CODE_MAX_FILE_BYTES = _env_int("MANNAMINNE_CODE_MAX_FILE_BYTES", 200_000)
_CODE_SKIP_SUBSTR = ("/vendor/", "/node_modules/", "/.git/", "/dist/", "/build/",
                     "/tmp/", "/coverage/", "/.venv/", "/target/", ".min.js", ".min.css")

def discover_code():
    import code_chunker
    max_chars = _env_int("MANNAMINNE_CODE_MAX_CHARS", 700)
    repos = _git_repos()
    files = []
    for repo in repos:
        try:
            tracked = subprocess.run(["git", "-C", str(repo), "ls-files"],
                                     capture_output=True, text=True, timeout=60,
                                     encoding="utf-8", errors="replace").stdout.splitlines()
        except Exception:
            continue
        for rel in tracked:
            if code_chunker.guess_language(rel) is None:
                continue
            if any(s in "/" + rel for s in _CODE_SKIP_SUBSTR):
                continue
            files.append((repo, rel))
    _skip_if_unchanged("code", [str(repo / rel) for repo, rel in files])
    n = 0
    for repo, rel in files:
        fp = repo / rel
        name = repo.name
        sid = f"code:{name}:{rel}"
        if _unchanged("code", str(fp), source_id=sid):
            continue
        try:
            if fp.stat().st_size > _CODE_MAX_FILE_BYTES:
                continue
            src = fp.read_bytes()
            created = time.strftime("%Y-%m-%d", time.gmtime(fp.stat().st_mtime))
        except Exception:
            continue
        try:
            chunks = code_chunker.chunk_code(src, rel, max_chars=max_chars)
        except Exception:
            continue
        for ci, ch in enumerate(chunks):
            text = ch.text.replace("\x00", "")
            title = (f"{rel} › {ch.symbol}" if ch.symbol else rel)[:120].replace("\x00", "")
            yield (f"{sid}#{ci}", "code", sid, ci, name, title, text, created, created, h(text))
            n += 1
    print(f"  code: {n} chunks from {len(repos)} repos", flush=True)

ALL = {"messenger": discover_messenger, "aichat": discover_aichat,
       "note": discover_notes, "doc": discover_docs, "session": discover_sessions,
       "email": discover_email, "things3": discover_things3, "fyr": discover_fyr,
       "screenshot": discover_screenshots, "git_commit": discover_git_commits,
       "code": discover_code, "said": discover_said, "fbgroup": discover_fbgroup,
       "ruby": discover_ruby, "chat": discover_chat, "facebook": discover_facebook,
       "link": discover_links, "beeper": discover_beeper}

# --- ingest -----------------------------------------------------------------

def cmd_words(args):
    """Make the word index on this machine equal to Postgres."""
    import word_index
    conn = load_conn()
    try:
        print(f"word index: {json.dumps(word_index.sync(conn))} -> {word_index.PATH}", flush=True)
    finally:
        conn.close()


def cmd_ingest(args):
    import word_index
    conn = load_conn()
    cur = conn.cursor()
    word_index.mark_behind()
    kinds = args.sources or list(ALL)
    seen, total, completed_kinds = [], 0, []
    for kind in kinds:
        n = 0
        try:
            for batch in _batches(ALL[kind]()):
                seen.extend(row[0] for row in batch)
                _written(conn, lambda: _upsert(cur, batch)); n += len(batch)
        except SourceUnavailable as e:
            conn.rollback()
            print(f"  {kind}: SKIPPED — {e} (existing chunks preserved, NOT pruned)", flush=True)
            continue
        except SourceUnchanged:
            print(f"  {kind}: unchanged on disk — skipped (no re-ingest)", flush=True)
            continue
        completed_kinds.append(kind)
        skipped = len(_CARRIED_SOURCES.get(kind, ())) + len(_CARRIED_PROJECTS.get(kind, ()))
        if skipped:
            print(f"  {kind}: {skipped} unchanged source(s) skipped (per-file)", flush=True)
        total += n
        print(f"  {kind}: {n} chunks upserted", flush=True)
    # orphan cleanup: drop chunks of the COMPLETED kinds NOT produced this run
    # (source object deleted, or shrank below a chunk_idx). Temp-table anti-join.
    # Kinds skipped via SourceUnavailable are excluded so an unmounted external
    # volume never prunes its own index.
    if seen and completed_kinds:
        cur.execute("CREATE TEMP TABLE _seen (id text)")
        with cur.copy("COPY _seen (id) FROM STDIN") as cp:
            for x in seen:
                cp.write_row((x,))
        cur.execute("CREATE INDEX ON _seen (id)")
        # Carry-forward (per-file incremental ingest): a file skipped as unchanged
        # emitted no rows this run, so its chunks are absent from _seen and the
        # prune below would DELETE them. Mark them seen straight from the table.
        # A kind whose carry fails is dropped from the prune entirely — the failure
        # mode of this optimisation must be "keeps too much", never "deletes".
        carry_failed = set()
        for k in list(completed_kinds):
            sids = sorted(_CARRIED_SOURCES.get(k, ()))
            projs = sorted(_CARRIED_PROJECTS.get(k, ()))
            if not sids and not projs:
                continue
            try:
                if sids:
                    cur.execute("INSERT INTO _seen (id) SELECT id FROM chunks "
                                "WHERE source_kind = %s AND source_id = ANY(%s)", (k, sids))
                if projs:
                    cur.execute("INSERT INTO _seen (id) SELECT id FROM chunks "
                                "WHERE source_kind = %s AND project = ANY(%s)", (k, projs))
            except Exception as e:
                conn.rollback()
                carry_failed.add(k)
                print(f"  {k}: carry-forward failed ({type(e).__name__}) — "
                      f"prune SKIPPED for this kind, chunks preserved", flush=True)
        pruned = 0
        # Non-code kinds: kind-scoped prune (each has its own SourceUnavailable/
        # SourceUnchanged guard; a skipped kind never reaches completed_kinds).
        # _PARTIAL_KINDS are excluded too: a kind that deliberately re-emitted only
        # PART of itself this run (see the constant's docstring) would otherwise
        # have the un-emitted part deleted as orphaned.
        other = [k for k in completed_kinds
                 if k not in ("code", "git_commit") and k not in _PARTIAL_KINDS
                 and k not in carry_failed]
        if other:
            cur.execute("DELETE FROM chunks WHERE source_kind = ANY(%s) "
                        "AND NOT EXISTS (SELECT 1 FROM _seen s WHERE s.id = chunks.id)", (other,))
            pruned += cur.rowcount
        # code/git_commit: PROJECT-scoped prune — only within repos actually
        # processed THIS run. A repo absent this run (archived to a FERMI symlink
        # whose volume is unmounted, temporarily removed, or deleted) is NOT in
        # processed_projects, so its chunks are PRESERVED — the index survives
        # archive→restore cycles. Within a processed repo a deleted file still
        # prunes (project matches, id unseen). Subsumes the old env-allowlist
        # skip: an env-scoped subset run only sees its own projects, so it can
        # only prune its own repos.
        code_kinds = [k for k in completed_kinds
                      if k in ("code", "git_commit") and k not in carry_failed]
        # Repos processed this run. A repo whose files were ALL skipped as unchanged
        # contributes nothing to `seen`, so it is not in this list and is preserved
        # whole; a repo with SOME files skipped is in the list, and those files'
        # chunks are in _seen via the carry-forward above.
        processed_projects = sorted({
            x.split(":", 2)[1] for x in seen
            if (x.startswith("code:") or x.startswith("gitcommit:")) and x.count(":") >= 2
        })
        if code_kinds and processed_projects:
            cur.execute("DELETE FROM chunks WHERE source_kind = ANY(%s) "
                        "AND project = ANY(%s) "
                        "AND NOT EXISTS (SELECT 1 FROM _seen s WHERE s.id = chunks.id)",
                        (code_kinds, processed_projects))
            pruned += cur.rowcount
        # A partial kind prunes nothing as a kind, but a source it read whole this run is complete:
        # its rows not emitted are gone from that source (a session read again with fewer pieces).
        for k in completed_kinds:
            read = sorted(_READ_SOURCES.get(k, ()))
            if k in _PARTIAL_KINDS and k not in carry_failed and read:
                cur.execute("DELETE FROM chunks WHERE source_kind = %s AND source_id = ANY(%s) "
                            "AND NOT EXISTS (SELECT 1 FROM _seen s WHERE s.id = chunks.id)", (k, read))
                pruned += cur.rowcount
        cur.execute("DROP TABLE _seen"); conn.commit()
        print(f"  pruned {pruned} orphaned chunks", flush=True)
    # Fingerprints are saved only now, after the prune (2026-12-11): saved when a kind completed,
    # a run stopped before the prune left a re-read file marked unchanged while its old pieces
    # were never removed, and the next runs carried them on. Stopped anywhere, a run now reads
    # its files again next time.
    for kind in completed_kinds:
        if kind in _PENDING_FINGERPRINTS:
            _save_fingerprint(kind, _PENDING_FINGERPRINTS[kind])
        _save_file_fps(kind)
    print(f"ingest done: {total} chunks. (full-text search is live now.)", flush=True)
    # Left behind on a failure, the mark sends searches to Postgres after BEHIND_MAX, and the next ingest repairs it.
    try:
        print(f"word index: {json.dumps(word_index.sync(conn))}", flush=True)
    except Exception as e:
        print(f"word index NOT synced: {type(e).__name__}: {e}", file=sys.stderr, flush=True)

#: Pieces whose text changed while they had a vector. The old vector stays until the new one is
#: made, so an edited note is found by meaning all along; embed takes these after the pieces that
#: have none. Dropping the old vector at once left a day's edits out of search by meaning until the
#: night, which the notes' five daily rereads would have made the normal state of every edited note.
_STALE_TABLE = "CREATE TABLE IF NOT EXISTS embed_stale (id text PRIMARY KEY)"


def _written(conn, work, tries=6):
    """Run `work` and commit it; when Postgres ended it to break a deadlock, roll back and do it
    again. Two writers that lock the same rows in different orders stop each other, and one is
    picked to fail: a reread at 02:08 ended the night's embedding after 2,500 of 21,097 chunks."""
    for n in range(1, tries + 1):
        try:
            out = work()
            conn.commit()
            return out
        except Exception as e:
            if type(e).__name__ != "DeadlockDetected" or n == tries:
                raise
            conn.rollback()
            print(f"  another writer held the same rows (try {n}); doing this batch again", flush=True)
            time.sleep(n)


#: When a source last changed, beside the chunks and not in them: writing a new date into a chunk
#: that has a vector costs an entry in the vector index (15 ms against 1 ms for a chunk without
#: one), and every chunk of a note got one each day the note was touched. Search shows this date.
_DATES_TABLE = "CREATE TABLE IF NOT EXISTS source_dates (source_id text PRIMARY KEY, updated text)"


def _upsert(cur, rows):
    """Write the rows that differ from what is stored, and only those. Three cases for a text that
    is new at its place: the same text stood elsewhere in the source (a paragraph added above moves
    every chunk below it), so its vector moves with it and nothing is embedded again; the place had
    another text with a vector, which stays until a new one is made (embed_stale); or neither, and
    it waits for its first vector. A batch holds whole sources where it can (_batches), since a
    moved text is looked for among the source's rows as they stood before the batch."""
    if not rows:
        return
    kinds = sorted({r[1] for r in rows})
    cur.execute("SELECT id, content_hash, title, project, created, embedding IS NOT NULL "
                "FROM chunks WHERE source_kind = ANY(%s) AND id = ANY(%s)", (kinds, [r[0] for r in rows]))
    have = {r[0]: tuple(r[1:]) for r in cur.fetchall()}
    changed = [r for r in rows if r[0] not in have or have[r[0]][:4] != (r[9], r[5], r[4], r[7])]
    changed.sort(key=lambda r: r[0])              # every writer takes the rows in the same order
    new_text = [r for r in changed if r[0] not in have or have[r[0]][0] != r[9]]
    moved = set()
    if any(r[0] in have for r in new_text):
        cur.execute("CREATE TEMP TABLE IF NOT EXISTS moved_vectors (content_hash text PRIMARY KEY, embedding vector)")
        cur.execute("TRUNCATE moved_vectors")
        cur.execute(_STALE_TABLE)
        cur.execute("""INSERT INTO moved_vectors
                       SELECT DISTINCT ON (c.content_hash) c.content_hash, c.embedding FROM chunks c
                       WHERE c.source_kind = ANY(%s) AND c.source_id = ANY(%s) AND c.content_hash = ANY(%s)
                         AND c.embedding IS NOT NULL
                         AND NOT EXISTS (SELECT 1 FROM embed_stale s WHERE s.id = c.id)""",
                    (kinds, sorted({r[2] for r in new_text}), sorted({r[9] for r in new_text})))
        cur.execute("SELECT content_hash FROM moved_vectors")
        moved = {r[0] for r in cur.fetchall()}
    insert = """INSERT INTO chunks (id,source_kind,source_id,chunk_idx,project,title,text,created,updated,content_hash{col})
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s{val})
                ON CONFLICT (id, source_kind) DO UPDATE SET
                  text=EXCLUDED.text, title=EXCLUDED.title, project=EXCLUDED.project,
                  created=EXCLUDED.created, updated=EXCLUDED.updated,
                  content_hash=EXCLUDED.content_hash{upd}"""
    with_vector = [r for r in new_text if r[9] in moved]
    ids = {r[0] for r in with_vector}
    plain = [r for r in changed if r[0] not in ids]
    if plain:
        cur.executemany(insert.format(col="", val="", upd=""), plain)
    if with_vector:
        cur.executemany(insert.format(
            col=",embedding", val=",(SELECT embedding FROM moved_vectors WHERE content_hash=%s)",
            upd=", embedding=EXCLUDED.embedding"), [(*r, r[9]) for r in with_vector])
        cur.execute("DELETE FROM embed_stale WHERE id = ANY(%s)", (sorted(ids),))
    stale = [r[0] for r in new_text if r[0] not in ids and r[0] in have and have[r[0]][4]]
    if stale:
        cur.execute(_STALE_TABLE)
        cur.execute("INSERT INTO embed_stale (id) SELECT unnest(%s::text[]) ON CONFLICT DO NOTHING", (stale,))
    dates = {r[2]: r[8] for r in rows if r[8]}
    cur.execute(_DATES_TABLE)
    cur.execute("INSERT INTO source_dates SELECT * FROM unnest(%s::text[], %s::text[]) "
                "ON CONFLICT (source_id) DO UPDATE SET updated = EXCLUDED.updated "
                "WHERE source_dates.updated IS DISTINCT FROM EXCLUDED.updated",
                (list(dates), list(dates.values())))


def _batches(rows, size=500, most=4000):
    """Rows in batches of at least `size` that end where a source ends, or at `most`."""
    batch = []
    for row in rows:
        if len(batch) >= most or (len(batch) >= size and row[2] != batch[-1][2]):
            yield batch
            batch = []
        batch.append(row)
    if batch:
        yield batch

# --- embed ------------------------------------------------------------------

def _embed_urls():
    if EXPLICIT_EMBED_URL:
        return [EXPLICIT_EMBED_URL]
    urls = []
    for u in (Z4_EMBED_URL, DARWIN_EMBED_URL):
        if u and u not in urls:
            urls.append(u)
    return urls

_CTX_EXCEEDED_RE = re.compile(
    r"request \((\d+) tokens\) exceeds the available context size \((\d+) tokens\)")

# Diagnostics: why the most recently-dropped chunk failed permanently, so the
# cmd_embed "no progress" message stops blind-guessing "endpoint down/ceded".
_LAST_DROP_REASON = None


class EmbedContextExceeded(Exception):
    """A single input is denser than the ACTIVE endpoint's token context (e.g.
    750 chars of OCR/code text = >512 tokens on the Darwin ctx-512 server, while
    Z4 at ctx-8192 takes it whole). Carries the parsed budget so the caller can
    truncate-and-retry instead of dropping the chunk to NULL forever."""
    def __init__(self, budget_tokens, request_tokens=0, detail=""):
        self.budget_tokens = int(budget_tokens)
        self.request_tokens = int(request_tokens)
        self.detail = detail
        super().__init__(f"input {self.request_tokens} tokens exceeds endpoint "
                         f"context {self.budget_tokens}")


def _record_drop(cid, exc):
    global _LAST_DROP_REASON
    _LAST_DROP_REASON = f"{type(exc).__name__}: {str(exc)[:140]}"


def _ctx_exceeded_from(http_error):
    """Return an EmbedContextExceeded if this HTTPError is llama.cpp's
    'request (N tokens) exceeds the available context size (M tokens)' 400,
    else None (so the caller re-raises the original error unchanged)."""
    if getattr(http_error, "code", None) != 400:
        return None
    try:
        body = http_error.read().decode("utf-8", "replace")
    except Exception:
        return None
    mm = _CTX_EXCEEDED_RE.search(body)
    if not mm:
        return None
    return EmbedContextExceeded(budget_tokens=mm.group(2),
                               request_tokens=mm.group(1), detail=body[:200])


def _post_embed(url, texts, timeout):
    body = json.dumps({"input": texts, "model": EMBED_MODEL}).encode()
    req = urllib.request.Request(url, data=body,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read())
    except urllib.error.HTTPError as e:
        ctx = _ctx_exceeded_from(e)
        if ctx is not None:
            raise ctx from e
        raise
    return [d["embedding"][:EMBED_DIM] for d in data["data"]]

def _z4_in_cooldown():
    """True if the Z4 tunnel failed recently and is still inside its cooldown."""
    try:
        with open(Z4_COOLDOWN_FILE) as fh:
            return time.time() < float(fh.read().strip())
    except Exception:
        return False

def _z4_set_cooldown():
    try:
        os.makedirs(os.path.dirname(Z4_COOLDOWN_FILE), exist_ok=True)
        with open(Z4_COOLDOWN_FILE, "w") as fh:
            fh.write(str(time.time() + Z4_COOLDOWN_SECS))
    except Exception:
        pass

def _z4_clear_cooldown():
    try:
        os.remove(Z4_COOLDOWN_FILE)
    except Exception:
        pass

def _embed_batch(texts, for_query=False, within=None):
    """`within`: seconds for all the addresses together, not for each."""
    global _EMBED_URL_CACHE
    until = None if within is None else time.monotonic() + within
    errors = []
    ctx_exc = None
    if EXPLICIT_EMBED_URL:
        candidates = [EXPLICIT_EMBED_URL]
    elif for_query:
        # Interactive QUERY embed: Darwin is the always-on standing endpoint
        # (~80ms idle); Z4 is a batch accelerator that is USUALLY DOWN. A search
        # must never pay Z4's probe timeout, so go Darwin-FIRST and give the Z4
        # fallback a ≤1s fast-fail. If Darwin is also unreachable the caller's
        # try/except degrades to keyword-only — never a multi-second hang.
        candidates = list(dict.fromkeys(u for u in (QUERY_EMBED_URL, DARWIN_EMBED_URL, Z4_EMBED_URL) if u))
    else:
        # BATCH embed: prefer the Z4 tunnel when available (much faster). After a
        # Z4 failure a file-based cooldown skips re-probing it for Z4_COOLDOWN_SECS,
        # so a long Darwin run does not pay the probe timeout on every batch; the
        # cooldown auto-expires so the run migrates back to Z4 once it returns.
        candidates = _embed_urls()
        if _z4_in_cooldown():
            candidates = [u for u in candidates if u != Z4_EMBED_URL] or candidates
    for url in candidates:
        try:
            if for_query and url == Z4_EMBED_URL:
                timeout = QUERY_PROBE_TIMEOUT       # fast-fail the usually-dead Z4
            elif EXPLICIT_EMBED_URL or url == _EMBED_URL_CACHE or url == DARWIN_EMBED_URL:
                timeout = EMBED_TIMEOUT
            else:
                timeout = EMBED_PROBE_TIMEOUT
            if until is not None:
                timeout = min(timeout, until - time.monotonic())
                if timeout <= 0.02:
                    errors.append(f"{url}: no time left")
                    break
            out = _post_embed(url, texts, timeout)
            _EMBED_URL_CACHE = url
            if url == Z4_EMBED_URL:
                _z4_clear_cooldown()
            return out
        except EmbedContextExceeded as e:
            # The endpoint is HEALTHY; the input is too big for its context. Do
            # NOT cooldown Z4 for this. Remember it so the caller can truncate +
            # retry, and try any remaining (possibly larger-ctx) endpoint.
            ctx_exc = e
            errors.append(f"{url}: context-exceeded "
                          f"({e.request_tokens}>{e.budget_tokens} tok)")
            if EXPLICIT_EMBED_URL:
                break
            if url == _EMBED_URL_CACHE:
                _EMBED_URL_CACHE = None
        except Exception as e:
            errors.append(f"{url}: {type(e).__name__}: {e}")
            if url == Z4_EMBED_URL:
                _z4_set_cooldown()
            if EXPLICIT_EMBED_URL:
                break
            if url == _EMBED_URL_CACHE:
                _EMBED_URL_CACHE = None
    if ctx_exc is not None:
        raise ctx_exc
    raise RuntimeError("all embedding endpoints failed: " + " | ".join(errors))

def _embed_query_text(q: str) -> str:
    # Qwen3 embeddings are instruction-aware on the query side. Documents stay
    # raw; only the query receives the retrieval task framing.
    return f"Instruct: {QUERY_INSTRUCTION}\nQuery: {q}"

def _embed_index_text(text: str) -> str:
    return text[:EMBED_MAX_CHARS]

def _embed_pairs(pair):
    if not pair:
        return []
    try:
        embs = _embed_batch([_embed_index_text(t) for _, t in pair])
        return [(pair[i][0], embs[i]) for i in range(len(pair))]
    except EmbedContextExceeded as e:
        # One item in the batch is over the endpoint's token context. Bisect to
        # isolate it, then truncate-and-retry that single chunk.
        if len(pair) == 1:
            return _embed_one_truncated(pair[0], e)
        mid = max(1, len(pair) // 2)
        return _embed_pairs(pair[:mid]) + _embed_pairs(pair[mid:])
    except Exception as e:
        if len(pair) == 1:
            _record_drop(pair[0][0], e)
            return []
        mid = max(1, len(pair) // 2)
        return _embed_pairs(pair[:mid]) + _embed_pairs(pair[mid:])


def _embed_one_truncated(item, exc):
    """Shrink a single over-context chunk to fit the endpoint's parsed token
    budget and retry, so it gets a (head) semantic vector instead of staying
    NULL (FTS-only) forever. Endpoint-aware by construction: we only arrive here
    because an endpoint actually rejected the full text — Z4 (ctx-8192) takes
    these whole, so truncation is inherently the Darwin-only (ctx-512) path.
    A later Z4-fidelity re-embed pass could recompute these at full length."""
    cid, text = item
    cur = _embed_index_text(text)
    budget = exc.budget_tokens or 512
    req = exc.request_tokens or (len(cur) // 2) or 1
    for _ in range(6):
        target = max(1, int(len(cur) * (budget * 0.88) / max(req, 1)))
        if target >= len(cur):
            target = max(1, int(len(cur) * 0.85))   # guarantee forward progress
        cur = cur[:target]
        try:
            embs = _embed_batch([cur])
            return [(cid, embs[0])]
        except EmbedContextExceeded as e2:
            budget = e2.budget_tokens or budget
            req = e2.request_tokens or req
        except Exception as e:
            _record_drop(cid, e)
            return []
    _record_drop(cid, RuntimeError(
        f"still over-context after truncation (budget {budget} tok)"))
    return []

def _vec(v):
    return "[" + ",".join(f"{x:.6f}" for x in v) + "]"

#: Which mail deserves the expensive machinery?
#:
#: The first attempt stored a per-MESSAGE fact on every CHUNK — 2.2 M writes to
#: record 110 k facts, against the most write-hostile table in the system.
#: Measured 2026-08-20: 139 s to update 5 000 rows, i.e. 70 nights for the
#: backlog. A message-level table is ~300 k tiny rows and populates in one pass.
#:
#: It also replaces the marker heuristic, which was simply wrong. "Contains an
#: unsubscribe link" detects MACHINE-SENT; it was being used to judge WORTHLESS.
#: Measured, it condemned gmail.com (real people), apoex.se (Fredrik's old job)
#: and talk.theborderland.se (his community). Sender domain says WHO wrote, which
#: is the question actually being asked.
#:
#: Exclusion here is from EMBEDDING only. Keyword search still covers every word;
#: what a skipped message loses is search-by-meaning, which for a Substack essay
#: or a Papertrail alert is close to worthless. Fully reversible: clear the table
#: and the next embed pass picks them up.
EMAIL_CLASS_CONFIG = os.path.expanduser("~/.config/mannaminne/email_classes.txt")
#: `bulk` is set by mail_judge.py, for mail no sender rule places: a decision
#: model reads sender and subject and says person, account or bulk. The rules
#: above it always win, and a rule written later overrules it.
EMBED_SKIP_CLASSES = {"telemetry", "reading", "bulk"}

#: A chunk `c` that embed would take: not mail in a skipped class. With `embedding IS NULL`
#: this is the queue, the one figure that means "waiting to be embedded" (a raw NULL count
#: also holds the skipped mail, three times as much in 2026-10). Parameter: the skip list.
EMBED_TAKES_SQL = """NOT EXISTS (SELECT 1 FROM email_class e
                                 WHERE e.mid = split_part(c.id,'#',1) AND e.class = ANY(%s))"""


def waiting_count(cur):
    """How many chunks embed would still take: the queue by the production predicate."""
    cur.execute("SELECT count(*) FROM chunks c WHERE c.embedding IS NULL AND " + EMBED_TAKES_SQL,
                (list(EMBED_SKIP_CLASSES),))
    return cur.fetchone()[0]

def _load_email_rules():
    """(domain → class, [(subject substring, class, sender domain or None)]) from
    the user-editable config. Absent file = classify nothing.

    A `subject:` line outranks the sender's domain. It exists for machine mail
    sent from a domain whose human mail is kept: measured 2026-10-04, two
    families of automated error mail were 108 603 of apoex.se's messages and a
    sixth of all email text, inside a domain the config explicitly keeps.

    `<class> <domain> subject:<text>` limits the rule to one sender (and its
    subdomains). It exists for the opposite case: a message a person sent through
    a site whose own notices are skipped, such as a social network's direct
    messages. Replies count there, so such a rule does not step around them."""
    domains, subjects = {}, []
    try:
        with open(EMAIL_CLASS_CONFIG, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                parts = line.split(None, 1)
                if len(parts) != 2:
                    continue
                cls, rest = parts[0].strip().lower(), parts[1].strip()
                if rest.lower().startswith("subject:"):
                    needle = rest[len("subject:"):].strip().lower()
                    if needle:
                        subjects.append((needle, cls, None))
                elif re.match(r"\S+\s+subject:", rest, re.I):
                    sender, needle = re.split(r"\s+subject:", rest, maxsplit=1, flags=re.I)
                    needle = needle.strip().lower()
                    if needle:
                        subjects.append((needle, cls, sender.strip().lower()))
                else:
                    domains[rest.lower()] = cls
    except FileNotFoundError:
        pass
    return domains, subjects

def _winning_rule(domain, rules):
    """(rule's domain, class) of the most specific sender rule covering `domain`, or None.
    A rule covers its own domain and every subdomain of it, whole parts only."""
    if not domain:
        return None
    best = None
    for rule, cls in rules.items():
        if domain == rule or domain.endswith("." + rule):
            if best is None or len(rule) > len(best[0]):
                best = (rule, cls)
    return best


#: Which mail a `subject:` rule takes. A reply or a forward of machine mail is a
#: person writing, so the rule steps around it: measured 2026-10-04, 551 such
#: messages were colleagues discussing the alerts, inside a domain that is kept
#: precisely for its human mail.
SUBJECT_RULE_SQL = """strpos(lower(c.title), %(needle)s) > 0
        AND left(lower(c.title), strpos(lower(c.title), %(needle)s) - 1)
            !~ '(^|[^a-z])(re|sv|fw|fwd|vb|vs) *:'"""

#: A subject rule that names its sender takes only that sender's mail (and its
#: subdomains'); one without a sender takes every sender's.
SUBJECT_SENDER_SQL = """(%(sender)s::text IS NULL OR EXISTS (
        SELECT 1 FROM email_class sx WHERE sx.mid = c.source_id
          AND (sx.domain = %(sender)s OR sx.domain LIKE '%%.' || %(sender)s)))"""

def _ensure_email_class(conn, cur, verbose=True):
    """Populate the message-level class table. Cheap, idempotent, resumable."""
    cur.execute("""CREATE TABLE IF NOT EXISTS email_class (
                     mid text PRIMARY KEY, domain text, class text)""")
    cur.execute("CREATE INDEX IF NOT EXISTS email_class_class ON email_class (class)")
    import mail_judge
    mail_judge.ensure_columns(cur)   # set_by, jev_class, jev_prob: who set a class
    conn.commit()
    classes, subjects = _load_email_rules()
    if not classes and not subjects:
        return
    cur.execute("""SELECT count(*) FROM chunks c WHERE c.source_kind='email' AND c.chunk_idx=0
                   AND NOT EXISTS (SELECT 1 FROM email_class e
                                   WHERE e.mid = split_part(c.id,'#',1))""")
    todo = cur.fetchone()[0]
    if todo:
        if verbose:
            print(f"  classifying {todo} message(s) by sender domain", flush=True)
        # One pass over the header chunks: extract the From: domain, map it, store it.
        cur.execute(r"""
            INSERT INTO email_class (mid, domain, class)
            SELECT split_part(c.id,'#',1),
                   lower(substring(c.text from 'From:[^@
]*@([A-Za-z0-9._-]+)')),
                   'unknown'
            FROM chunks c
            WHERE c.source_kind='email' AND c.chunk_idx=0
            ON CONFLICT (mid) DO NOTHING""")
        conn.commit()
    # Apply the config on every run, not only when new mail arrived: an edited
    # rule must reach the mail already classified. Subject rules are resolved
    # first and the domain pass steps around their messages, so a `keep` domain
    # and a `telemetry` subject inside it do not rewrite each other every run.
    cur.execute("CREATE TEMP TABLE IF NOT EXISTS _subject_class (mid text PRIMARY KEY, class text)")
    cur.execute("TRUNCATE _subject_class")
    for needle, cls, sender in subjects:
        cur.execute(f"""INSERT INTO _subject_class (mid, class)
                        SELECT c.source_id, %(cls)s FROM chunks c
                        WHERE c.source_kind='email' AND c.chunk_idx=0
                          AND {SUBJECT_RULE_SQL} AND {SUBJECT_SENDER_SQL}
                        ON CONFLICT (mid) DO NOTHING""", {"cls": cls, "needle": needle, "sender": sender})
    changed = 0
    # A domain SUFFIX match, so mail.substack.com counts too. Where two rules cover
    # one sender (`reading m.mail.coursera.org` and `keep coursera.org`), the more
    # specific rule wins, in one statement, so two rules never rewrite each other's
    # rows on every run.
    cur.execute("CREATE TEMP TABLE IF NOT EXISTS _domain_rule (domain text PRIMARY KEY, class text)")
    cur.execute("TRUNCATE _domain_rule")
    for dom, cls in classes.items():
        cur.execute("INSERT INTO _domain_rule VALUES (%s, %s) ON CONFLICT (domain) DO UPDATE SET class = EXCLUDED.class",
                    (dom, cls))
    cur.execute("""
        WITH senders AS (SELECT DISTINCT domain FROM email_class WHERE domain IS NOT NULL),
             won AS (SELECT DISTINCT ON (d.domain) d.domain, r.class
                     FROM senders d JOIN _domain_rule r
                       ON d.domain = r.domain OR d.domain LIKE '%.' || r.domain
                     ORDER BY d.domain, length(r.domain) DESC)
        UPDATE email_class e SET class = w.class, set_by = 'rule'
        FROM won w
        WHERE e.domain = w.domain AND e.class <> w.class
          AND NOT EXISTS (SELECT 1 FROM _subject_class s WHERE s.mid = e.mid)""")
    changed += cur.rowcount
    cur.execute("""UPDATE email_class e SET class = s.class, set_by='rule'
                   FROM _subject_class s WHERE s.mid = e.mid AND e.class <> s.class""")
    changed += cur.rowcount
    conn.commit()
    if verbose and (todo or changed):
        if changed:
            print(f"  email classes: {changed} message(s) reclassified by the config", flush=True)
        cur.execute("SELECT class, count(*) FROM email_class GROUP BY 1 ORDER BY 2 DESC")
        for cls, n in cur.fetchall():
            mark = "  (skipped for embedding)" if cls in EMBED_SKIP_CLASSES else ""
            print(f"    {cls}: {n} messages{mark}", flush=True)

def _embed_scope(projects, kinds, senders=None):
    """SQL fragment and parameters that narrow the embed queue to chosen projects, source kinds and
    mail senders (a sender is a domain; its subdomains count).

    None means no narrowing. A filter, never an ordering, so a scoped run finishes when ITS chunks are
    done however long the rest of the queue is. An empty list is refused, since reading it as
    "everything" would start the whole backlog by accident."""
    sql, params = "", []
    for column, values, flag in (("c.project", projects, "--project"), ("c.source_kind", kinds, "--kind")):
        if values is None:
            continue
        if not values:
            raise SystemExit(f"embed: {flag} needs at least one name")
        sql += f" AND {column} = ANY(%s)"
        params.append(list(values))
    if senders is not None:
        if not senders:
            raise SystemExit("embed: --sender needs at least one domain")
        doms = [d.strip().lower() for d in senders if d.strip()]
        sql += (" AND EXISTS (SELECT 1 FROM email_class e WHERE e.mid = c.source_id"
                " AND (e.domain = ANY(%s) OR e.domain LIKE ANY(%s)))")
        params += [doms, ["%." + d for d in doms]]
    return sql, params

def cmd_embed(args):
    conn = load_conn()
    cur = conn.cursor()
    _ensure_email_class(conn, cur)
    scope_sql, scope_params = _embed_scope(getattr(args, "project", None) if args else None,
                                           getattr(args, "kind", None) if args else None,
                                           getattr(args, "sender", None) if args else None)
    cur.execute(_STALE_TABLE); conn.commit()
    cur.execute("SELECT count(*) FROM chunks c WHERE c.embedding IS NULL" + scope_sql, scope_params)
    pending = cur.fetchone()[0]
    cur.execute("SELECT count(*) FROM embed_stale s JOIN chunks c ON c.id = s.id "
                "WHERE c.embedding IS NOT NULL" + scope_sql, scope_params)
    pending += cur.fetchone()[0]
    max_total = getattr(args, "limit", 0) if args else 0
    print(f"embedding: {pending} chunks pending" + (f" in scope {scope_params}" if scope_params else ""), flush=True)
    idle_rounds = 0
    done = 0
    start = time.monotonic()
    while True:
        select_limit = EMBED_SELECT_LIMIT
        if max_total:
            remaining = max_total - done
            if remaining <= 0:
                break
            select_limit = min(select_limit, remaining)
        # Skip, don't sort. Ordering still queues the junk; filtering never does.
        cur.execute("""SELECT c.id,c.text,c.content_hash FROM chunks c
                       WHERE c.embedding IS NULL""" + scope_sql + " AND " + EMBED_TAKES_SQL + """
                       LIMIT %s""", (*scope_params, list(EMBED_SKIP_CLASSES), select_limit))
        found = cur.fetchall()
        if len(found) < select_limit:
            # Then the pieces whose text changed since their vector was made.
            cur.execute("""SELECT c.id,c.text,c.content_hash FROM embed_stale s JOIN chunks c ON c.id = s.id
                           WHERE c.embedding IS NOT NULL""" + scope_sql + " AND " + EMBED_TAKES_SQL + """
                           LIMIT %s""", (*scope_params, list(EMBED_SKIP_CLASSES), select_limit - len(found)))
            found = found + cur.fetchall()
        rows = [(cid, text) for cid, text, _ in found]
        hashes = {cid: hsh for cid, _, hsh in found}
        conn.commit()  # close the read transaction before slow network embedding work
        if not rows:
            break
        print(f"  selected {len(rows)} pending chunks for embedding", flush=True)
        pairs = [rows[i:i + EMBED_BATCH_SIZE] for i in range(0, len(rows), EMBED_BATCH_SIZE)]
        results = []
        ex = concurrent.futures.ThreadPoolExecutor(max_workers=EMBED_WORKERS)
        try:
            for res in ex.map(_embed_pairs, pairs):
                results.extend(res)
        except KeyboardInterrupt:
            ex.shutdown(wait=False, cancel_futures=True)
            raise
        else:
            ex.shutdown(wait=True)
        wrote = len(results)
        results.sort(key=lambda r: r[0])              # every writer takes the rows in the same order

        def write():
            if not results:
                return
            cur.executemany(                # psycopg pipelines it: about one round trip, not 500
                # Only while the text is still the one embedded: a reread may have changed it since.
                "UPDATE chunks SET embedding=%s::vector WHERE id=%s AND content_hash=%s",
                [(_vec(emb), cid, hashes[cid]) for cid, emb in results])
            cur.executemany(
                "DELETE FROM embed_stale s USING chunks c WHERE s.id=%s AND c.id=s.id AND c.content_hash=%s",
                [(cid, hashes[cid]) for cid, _ in results])
        _written(conn, write)
        done += wrote
        if wrote:
            idle_rounds = 0
        print(f"  embedded ~{done}/{pending} (+{wrote})", flush=True)
        if max_total and done >= max_total:
            break
        if EMBED_MAX_SECONDS and (time.monotonic() - start) >= EMBED_MAX_SECONDS:
            print(f"  time budget {EMBED_MAX_SECONDS:.0f}s reached — stopping "
                  f"(committed progress persists; next run resumes)", flush=True)
            break
        if wrote == 0:
            # Surface the ACTUAL reason (over-context after truncation, a parse
            # error, etc.) instead of blind-guessing "endpoint down" — the last
            # drop reason is set whenever a chunk is permanently dropped.
            reason = _LAST_DROP_REASON or "endpoint unreachable/ceded"
            idle_rounds += 1
            if scope_params and idle_rounds >= 10:
                # A scoped run is a bounded job: it leaves, with its reason, when its chunks will not
                # embed. The unscoped run keeps waiting, since it may be ceding to a busy GPU.
                print(f"  no progress in {idle_rounds} rounds ({reason}) — stopping the scoped run", flush=True)
                break
            print(f"  no progress ({reason}) — backing off 30s", flush=True)
            time.sleep(30)
    cur.execute("DELETE FROM embed_stale s WHERE NOT EXISTS (SELECT 1 FROM chunks c WHERE c.id = s.id)")
    conn.commit()
    # build HNSW once vectors exist (idempotent)
    # Looked up first: CREATE INDEX IF NOT EXISTS waits for every writer even when the index is
    # there, and a count of all vectors reads the whole table, so a short run spent minutes here.
    cur.execute("SELECT to_regclass('chunks_emb_hnsw') IS NULL AND EXISTS "
                "(SELECT 1 FROM chunks WHERE embedding IS NOT NULL)")
    if cur.fetchone()[0]:
        print("building the HNSW index (cosine, half precision)...", flush=True)
        cur.execute(f"CREATE INDEX IF NOT EXISTS chunks_emb_hnsw ON chunks "
                    f"USING hnsw (({HALFVEC_ORDER}) halfvec_cosine_ops)")
        conn.commit()
    print("embed done.", flush=True)

# --- search -----------------------------------------------------------------

#: ⚠️ Was `[a-z0-9]+`, which SHREDDED every Swedish word containing å, ä or ö —
#: silently, since the fragments are valid tokens that simply match nothing.
#: What it did to real words: `smörgåsbord` → ['sm', 'rg', 'sbord'] · `hälsa` → ['lsa']
#: · `varför` → ['varf'] · `böcker` → ['cker']. Roughly half this corpus is Swedish,
#: and the words that carry å, ä or ö are among its most searched, so soft-term
#: search had been quietly blind to a large slice of the material. `\w` with re.UNICODE
#: keeps letters from any language; the underscore is stripped separately so
#: snake_case identifiers still split into their parts for code search.
_TERM_RE = re.compile(r"[^\W_]+", re.UNICODE)
_QUERY_STOP_TERMS = {
    "a", "about", "an", "and", "are", "as", "at", "be", "but", "by", "can", "did",
    "do", "does", "for", "from", "had", "has", "have", "how", "i", "in",
    "is", "it", "me", "my", "of", "on", "or", "our", "that", "the", "this",
    "to", "was", "were", "what", "when", "where", "which", "who", "why",
    "said", "say", "with", "you",
}
#: Swedish function words. The list above was English-only, so a Swedish query
#: sent its own filler straight into a per-term ranking scan: `och` alone matches
#: 227 247 chunks and cost **29 s** on its own (measured 2026-08-16). Half this
#: corpus is Swedish, so this is not an edge case.
_SWEDISH_STOP_TERMS = {
    "och", "att", "det", "som", "en", "ett", "den", "de", "dem", "är", "var",
    "för", "med", "på", "av", "till", "från", "om", "men", "eller", "inte",
    "jag", "du", "han", "hon", "vi", "ni", "man", "sig", "sin", "sitt",
    "har", "hade", "ska", "skulle", "kan", "kunde", "vill", "ville", "blir",
    "blev", "här", "där", "när", "vad", "hur", "varför", "vilken", "vilka",
    "så", "då", "nu", "bara", "också", "efter", "under", "över", "mot",
    "mig", "min", "mitt", "mina", "dig", "din", "ditt", "vara", "vid", "än",
}
_SOFT_QUERY_STOP_TERMS = _QUERY_STOP_TERMS | _SWEDISH_STOP_TERMS | {
    "archive", "find", "local", "look", "remember", "search", "semantic",
}

#: Cap on how many FTS matches get ranked for ONE soft term.
#:
#: `ORDER BY ts_rank(...) DESC LIMIT 12` makes Postgres compute the rank for EVERY
#: matching row and sort all of them, to return twelve — no index can produce
#: ts_rank order. So cost tracks the term's match count, not the query's length,
#: which is why an eleven-word query took 48–58 s while a three-word one took 3.7 s
#: on the same scope: the long one contained a high-frequency term.
#:
#: Measured 2026-08-16, ranking a bounded candidate set instead:
#:   `och`    18.74 s → 0.69 s  (27×)
#:   `system`  5.06 s → 0.10 s  (49×)
#:
#: The precision cost is close to nil: a term matching six figures of chunks is not
#: discriminative, and soft terms enter the blend at weight 0.35. Discriminative
#: terms match few rows and never reach the cap, so they rank exactly as before.
SEARCH_SOFT_CANDIDATE_CAP = _env_int("MANNAMINNE_SOFT_CANDIDATE_CAP", 5000)

#: Swedish builds meaning by COMPOUNDING, not by inflecting, which is precisely
#: what exact-token matching misses: `möte` never reaches `möten`,
#: `mötesrum`, `mötesprotokoll`. Measured recall against the live index
#: (set membership so load-independent): `möte` 4 127 → 8 506 (2.1x, 2026-10-11),
#: `bostad` 1 173 → 6 778 (5.8x), `hyra` 2 882 → 4 060 (1.4x) (both 2026-08-16).
#: A prefix query is a superset of its exact term, so this ADDS recall without
#: losing any hit, and it stays ONE query per term — no extra round trips.
#: Swedish STEMMING was the obvious alternative and was measured and rejected:
#: the snowball stemmer unifies only 1 of 4 real pairs (`möte`/`möten` yes;
#: `möte`/`mötesrum`, `bostad`/`bostäder`, `hyra`/`hyran` no; re-measured
#: 2026-10-11) and mangles English in a mixed corpus (`files` → `fil`).
#: Short prefixes explode (`bil:*` → bilaga, bild, billig), hence the floor.
#: Kill-switch: MANNAMINNE_SOFT_PREFIX=0 restores exact-only matching.
SOFT_PREFIX = os.environ.get("MANNAMINNE_SOFT_PREFIX", "1") not in ("0", "false", "")
SOFT_PREFIX_MIN_CHARS = _env_int("MANNAMINNE_SOFT_PREFIX_MIN_CHARS", 4)
#: Bitmap heap scans at the default 4 MB go lossy on common terms and recheck
#: whole pages: `need:*` touched 80 000 buffers at 4 MB and 21 000 at 64 MB.
#: On the prior-art eval set (2026-10-16) the average search fell from 5.5 s to
#: 1.5 s with recall and rank unchanged. Skipping very common soft terms was
#: tried the same evening and dropped: it saved another 0.5 s but lost a hit.
SEARCH_WORK_MEM = os.environ.get("MANNAMINNE_SEARCH_WORK_MEM", "64MB")

#: A plain search leaves mail out; `-e` searches mail and `-A/--all` searches everything.
#: Mail is four fifths of the rows. Since 2026-10-17 `chunks` is split by source kind into
#: `chunks_mail` and `chunks_rest`, each with its own indexes, so a search that excludes mail
#: reads only the smaller part, which fits in Darwin's memory. Measured before the split:
#: leaving mail out changed no hit on the three eval sets. Written as an exclusion, not a list
#: of kinds, so a source kind added later is searched by default without anyone remembering it.
#: `said` (his own messages, 2026-10-18) is left out too: every one of those words is already
#: in the `session` rows, so a plain search would show each hit twice. `--said` searches it alone.
DEFAULT_EXCLUDED_KINDS = ("email", "said")

#: The vector index stores half-precision copies (`embedding::halfvec`), about half the size;
#: the column itself stays full precision. The search orders by this exact expression so the
#: index is used, and scores the returned rows at full precision.
HALFVEC_ORDER = f"embedding::halfvec({EMBED_DIM})"

SOFT_TERM_WEIGHT = 0.35

def _soft_tsquery(term: str) -> str:
    """Prefix-expand a soft term when it is long enough to be discriminating."""
    if SOFT_PREFIX and len(term) >= SOFT_PREFIX_MIN_CHARS:
        return f"{term}:*"
    return term

def _query_terms(q: str, limit: int = SEARCH_SOFT_TERM_LIMIT) -> list[str]:
    terms: list[str] = []
    seen = set()
    for term in _TERM_RE.findall(q.lower()):
        if term in _QUERY_STOP_TERMS or len(term) < 2:
            continue
        if term not in seen:
            terms.append(term)
            seen.add(term)
        if len(terms) >= limit:
            break
    return terms

def _soft_terms(q: str) -> list[str]:
    terms = [t for t in _query_terms(q) if t not in _SOFT_QUERY_STOP_TERMS]
    return terms or _query_terms(q)

def _should_exact_phrase(q: str) -> bool:
    return 0 < len(_query_terms(q, limit=SEARCH_EXACT_MAX_TERMS + 1)) <= SEARCH_EXACT_MAX_TERMS

def _rrf(rank: int, k: int = RRF_K) -> float:
    return 1.0 / (k + rank)

def _recency01(datestr: str) -> float:
    """Newer→1.0, older→0.0, linear over RECENCY_WINDOW_DAYS. 0.0 if unparseable."""
    try:
        t = time.mktime(time.strptime((datestr or "")[:10], "%Y-%m-%d"))
    except Exception:
        return 0.0
    days_ago = max(0.0, (time.time() - t) / 86400.0)
    return max(0.0, 1.0 - days_ago / RECENCY_WINDOW_DAYS)

def _fuse_ranked(results, limit: int, hashes=None):
    for x in results.values():
        score = x.get("kw_rrf", 0.0)
        if x.get("kw_rank") and not x.get("kw_rrf"):
            score += 1.6 * _rrf(x["kw_rank"])
        if x.get("sem_rank"):
            score += 1.0 * _rrf(x["sem_rank"])
        if x.get("exact"):
            score += 0.02
        # recency edge on the project record only (supersession signal)
        if x["r"][1] in _PROJECT_RECORD_KINDS and x["r"][5]:
            score += RECENCY_WEIGHT * _recency01(x["r"][5])
        x["score"] = score
    ranked = sorted(results.values(),
                    key=lambda x: (x.get("score", 0.0), x.get("sem", 0.0)),
                    reverse=True)
    out = []
    seen_sources = set()
    seen_texts = set()
    hashes = hashes or {}
    for x in ranked:
        source_id = str(x["r"][0]).rsplit("#", 1)[0]
        if source_id in seen_sources:
            continue
        # The same text held twice (a forked or resumed session copies his earlier prompts into
        # its own file; 617 of his prompt texts were held more than once on 2026-10-25) shows once.
        text_hash = hashes.get(x["r"][0])
        if text_hash and text_hash in seen_texts:
            continue
        if text_hash:
            seen_texts.add(text_hash)
        seen_sources.add(source_id)
        out.append(x)
        if len(out) >= limit:
            break
    return out

def _show_source_dates(cur, ranked):
    """Each hit's last-changed date is its source's, which the chunks do not carry (_DATES_TABLE)."""
    sources = {str(x["r"][0]).rsplit("#", 1)[0] for x in ranked}
    if not sources:
        return
    try:
        cur.execute("SELECT source_id, updated FROM source_dates WHERE source_id = ANY(%s)", (sorted(sources),))
        dates = {r[0]: r[1] for r in cur.fetchall()}
    except Exception:
        return                       # the hits keep the date their chunk was written with
    for x in ranked:
        day = dates.get(str(x["r"][0]).rsplit("#", 1)[0])
        if day:
            x["r"] = (*x["r"][:6], day, *x["r"][7:])


def _add_keyword_result(results, row, rank: int, weight: float, exact: bool = False):
    rid = row[0]
    if rid not in results:
        results[rid] = {"r": row[:6] + (row[7],), "kw": True, "sem": 0.0, "kwscore": 0.0}
    x = results[rid]
    x["kw"] = True
    x["kw_rrf"] = x.get("kw_rrf", 0.0) + weight * _rrf(rank)
    x["kw_rank"] = min(rank, x.get("kw_rank", rank))
    x["kwscore"] = max(float(row[6] or 0.0) if len(row) > 6 else 0.0, x.get("kwscore", 0.0))
    x["exact"] = bool(x.get("exact") or exact)

#: A snippet is a DECISION SURFACE, not decoration: it is the only evidence the
#: agent has when choosing whether this hit is worth opening. `left(text,200)`
#: showed the chunk's OPENING, which is unrelated to why it matched — measured
#: 2026-08-19, a hit for "hälsa" led with a KRAV report URL while the sentence
#: containing the word sat 400 chars in. Same token budget, near-zero signal.
#: ts_headline centres the window on the match instead, costs the same (0.01 s on
#: 12 rows), and marks elision with … so the reader knows it is a window and not
#: the room. Sieve (arXiv 2608.02751) measured query-focused snippets + selective
#: fetch at HIGHER accuracy with 20.7–50.6 % FEWER tokens, and removing the
#: query-focused snippet alone cost 2.9–6.8 accuracy points.
SNIPPET_SQL = ("ts_headline('simple',text,plainto_tsquery('simple',%s),"
               "'StartSel=«,StopSel=»,MaxWords=32,MinWords=14,"
               "MaxFragments=3,FragmentDelimiter= … ')")

class _OutOfTime(Exception):
    """The search's time budget is spent; what has been found so far stands."""


def _left(deadline):
    """Seconds left of the budget, or None when the search has none."""
    return None if deadline is None else deadline - time.monotonic()


def _timed(cur, sql: str, params: list, deadline=None):
    """Run one query of a search. With a deadline the query may use what is left and no more: Postgres cancels it,
    the savepoint keeps the transaction usable, and the caller goes on with what it already has."""
    if deadline is None:
        cur.execute(sql, params)
        return cur.fetchall()
    left = _left(deadline)
    if left < 0.05:
        raise _OutOfTime()
    cur.execute("SAVEPOINT timed")
    cur.execute("SELECT set_config('statement_timeout', %s, true)", [str(int(left * 1000))])
    try:
        cur.execute(sql, params)
        rows = cur.fetchall()
    except Exception as e:
        cur.execute("ROLLBACK TO SAVEPOINT timed")
        if "statement timeout" in str(e):
            raise _OutOfTime() from e
        raise
    cur.execute("RELEASE SAVEPOINT timed")
    cur.execute("SELECT set_config('statement_timeout', '0', true)")
    return rows


#: The any-word list is one list ranked over the whole question, where the Postgres path gives each word its
#: own short list at SOFT_TERM_WEIGHT. Picked from 0.4, 0.7, 1.0, 1.4 and 2.0 on the 41 questions of the three private
#: sets (2026-12-12), so it is fitted to them: prior work found 9 of 13 by the Postgres path and 13 of 13 at 1.4, Swedish
#: 13 and 14 of 24, the general set 4 of 4 both ways with the answer a little further down.
ANY_WORD_WEIGHT = _env_float("MANNAMINNE_ANY_WORD_WEIGHT", 1.4, min_value=0.0)


def _local_word_rows(q: str, sets, deadline=None):
    """For each (scope, projects, exclude): its (all-words rows, any-word rows) from the index on this machine
    (word_index.py), or None where that index cannot answer and the caller uses Postgres. The words are ranked
    once for all the sets. Out of time is an empty answer: Postgres would not be quicker."""
    import word_index
    here = [i for i, (scope, _, exclude) in enumerate(sets) if word_index.covers(scope, exclude)]
    out = [None] * len(sets)
    if not here:
        return out
    why = word_index.why_not()
    if why:
        print(f"(word index on this machine not used: {why}; Postgres answers, slower and capped)", file=sys.stderr)
        return out
    kw = dict(limit=SEARCH_KEYWORD_LIMIT, sets=[sets[i] for i in here], deadline=deadline)
    try:
        with concurrent.futures.ThreadPoolExecutor(1) as beside:
            every = beside.submit(word_index.search_many, list(dict.fromkeys(_TERM_RE.findall(q.lower()))), True, **kw)
            some = word_index.search_many(_soft_terms(q), False,
                                          prefix_from=SOFT_PREFIX_MIN_CHARS if SOFT_PREFIX else 0, **kw)
            every = every.result()
    except Exception as e:
        if deadline is not None and "interrupted" in str(e):
            print("(words skipped: out of time)", file=sys.stderr)
            return [([], []) if i in here else None for i in range(len(sets))]
        print(f"(word index on this machine failed: {e}; Postgres answers)", file=sys.stderr)
        return out
    for i, pair in zip(here, zip(every, some)):
        out[i] = pair
    return out


def _merge_word_rows(results, pair):
    every, some = pair
    for rows, weight in ((every, 1.6), (some, ANY_WORD_WEIGHT)):
        for rank, (rid, kind, project, title, created, updated) in enumerate(rows, 1):
            _add_keyword_result(results, (rid, kind, project, title, None, created, 0.0, updated), rank, weight=weight)


def _keyword_results(cur, q: str, where_scope: str, params_scope: list, deadline=None, results=None, words=None):
    """`words`: what the index on this machine found (_local_word_rows), or None when Postgres is to find the words."""
    results = {} if results is None else results
    done = words is not None
    if done:
        _merge_word_rows(results, words)
    try:
        _keyword_layers(cur, q, where_scope, params_scope, deadline, results, phrase_only=done)
    except _OutOfTime:
        pass
    return results


def _keyword_layers(cur, q: str, where_scope: str, params_scope: list, deadline, results, phrase_only=False):
    if _should_exact_phrase(q):
        rows = _timed(
            cur,
            f"""SELECT id,source_kind,project,title,{SNIPPET_SQL},created,1.0 AS rank,updated
                FROM chunks
                WHERE text ILIKE %s{where_scope}
                ORDER BY length(text) ASC
                LIMIT %s""",
            [q, f"%{q}%", *params_scope, min(SEARCH_KEYWORD_LIMIT, 25)], deadline)
        for rank, r in enumerate(rows, 1):
            _add_keyword_result(results, r, rank, weight=2.4, exact=True)
    if phrase_only:
        return

    rows = _timed(
        cur,
        f"""SELECT id,source_kind,project,title,{SNIPPET_SQL},created,
                   ts_rank(tsv, plainto_tsquery('simple',%s)) AS rank,updated
            FROM chunks
            WHERE tsv @@ plainto_tsquery('simple',%s){where_scope}
            ORDER BY ts_rank(tsv, plainto_tsquery('simple',%s)) DESC
            LIMIT %s""",
        [q, q, q, *params_scope, q, SEARCH_KEYWORD_LIMIT], deadline)
    for rank, r in enumerate(rows, 1):
        _add_keyword_result(results, r, rank, weight=1.6)

    # Each soft term weighs by how rare it is where the search looks (2026-10-25): a word matching
    # the whole capped candidate set (make, walk, audio in his prompts) weighs half of
    # SOFT_TERM_WEIGHT, the rarest one and a half. Every soft term used to weigh the same, so a
    # seven-word question gave a chunk a vote for each common word it shared. Splitting one weight
    # evenly across the terms was tried first and lowered prior-art MRR from 0.61 to 0.54, since it
    # weakened the one rare word a long question hinges on as much as the common ones.
    # With a deadline the longest words go first: they are the likeliest to be rare, so a budget that runs out
    # has spent itself on the words a question hinges on.
    terms = _soft_terms(q)
    for term in terms if deadline is None else sorted(terms, key=len, reverse=True):
        # Rank a BOUNDED candidate set, not every match — see
        # SEARCH_SOFT_CANDIDATE_CAP for the measurements and why precision holds.
        tsq = _soft_tsquery(term)
        rows = _timed(
            cur,
            f"""SELECT id,source_kind,project,title,{SNIPPET_SQL},created,
                       ts_rank(tsv, to_tsquery('simple',%s)) AS rank,updated,
                       count(*) OVER () AS df
                FROM (SELECT id,source_kind,project,title,text,created,tsv,updated
                      FROM chunks
                      WHERE tsv @@ to_tsquery('simple',%s){where_scope}
                      LIMIT %s) AS candidates
                ORDER BY ts_rank(tsv, to_tsquery('simple',%s)) DESC
                LIMIT %s""",
            [q, tsq, tsq, *params_scope, SEARCH_SOFT_CANDIDATE_CAP,
             tsq, SEARCH_SOFT_PER_TERM_LIMIT], deadline)
        if not rows:
            continue
        df = rows[0][8]
        rarity = math.log((SEARCH_SOFT_CANDIDATE_CAP + 1) / (df + 1)) / math.log(SEARCH_SOFT_CANDIDATE_CAP + 1)
        weight = SOFT_TERM_WEIGHT * (0.5 + rarity)
        for rank, r in enumerate(rows, 1):
            _add_keyword_result(results, r[:8], rank, weight=weight)

def _fill_snippets(cur, q: str, ranked):
    """The passage around the match for the hits that are shown and lack one, in one query."""
    missing = [x["r"][0] for x in ranked if x["r"][4] is None]
    if not missing:
        return
    try:
        cur.execute(f"SELECT id,{SNIPPET_SQL} FROM chunks WHERE id = ANY(%s)", [q, missing])
        found = dict(cur.fetchall())
    except Exception as e:
        print(f"(snippets skipped: {e})", file=sys.stderr)
        return
    for x in ranked:
        if x["r"][4] is None:
            x["r"] = x["r"][:4] + (found.get(x["r"][0], ""),) + x["r"][5:]


def _question_vector(q: str, deadline=None):
    """The question as a vector, in the form Postgres reads."""
    left = _left(deadline)
    # At most half the budget waits for the embedder: it has one slot, and the nightly fill can be in it.
    return _vec(_embed_batch([_embed_query_text(q)], for_query=True,
                             within=None if left is None else max(0.3, left / 2))[0])


def _semantic_results(cur, q: str, where_scope: str, params_scope: list, results: dict, deadline=None, vector=None):
    """The passages nearest in meaning, merged into `results`. Never breaks a search: no embedder, or no
    time left, and the keyword layer stands alone. `vector`: a call that returns the question's vector."""
    try:
        qe = vector() if vector else _question_vector(q, deadline)
        try:
            cur.execute(f"SET LOCAL hnsw.ef_search = {HNSW_EF_SEARCH}")
            # A scoped search filters the HNSW candidates AFTER the index walk, so
            # when the scope is a small share of the corpus most of the ef_search
            # candidates are thrown away (measured 2026-10-16: a doc-scoped query
            # kept 55 of 100, with docs ~5 % of 2.35 M chunks). pgvector 0.8's
            # iterative scan keeps walking until the LIMIT is met. On the prior-art
            # set it turned the one miss into a rank-1 hit (recall 0.92 -> 1.00,
            # MRR 0.53 -> 0.60). Unscoped searches need no filter and skip it.
            if where_scope:
                cur.execute("SET LOCAL hnsw.iterative_scan = relaxed_order")
        except Exception:
            pass
        rows = _timed(
            cur,
            f"""SELECT id,source_kind,project,title,NULL::text,created,
                       1-(embedding<=>%s::vector) AS sem,updated FROM chunks
                WHERE embedding IS NOT NULL{where_scope}
                ORDER BY {HALFVEC_ORDER}<=>%s::halfvec({EMBED_DIM}) LIMIT %s""",
            [qe, *params_scope, qe, SEARCH_SEMANTIC_LIMIT], deadline)
        for rank, r in enumerate(rows, 1):
            rid = r[0]
            if rid in results:
                results[rid]["sem"] = float(r[6])
                results[rid]["sem_rank"] = rank
            else:
                results[rid] = {"r": r[:6] + (r[7],), "kw": False, "sem": float(r[6]),
                                "kwscore": 0.0, "sem_rank": rank}
    except _OutOfTime:
        print("(semantic layer skipped: out of time)", file=sys.stderr)
    except Exception as e:
        print(f"(semantic layer skipped: {e})", file=sys.stderr)
    return results


def search_results(q: str, scope=None, projects=None, keyword=False, limit=12, conn=None,
                   exclude=None, within=None, whole=False):
    """`within`: a time budget in seconds. The search returns what it has found when the budget is spent,
    instead of the caller killing it and getting nothing."""
    return search_many(q, [(scope, projects, exclude)], keyword=keyword, limit=limit, conn=conn, within=within,
                       whole=whole)[0]


def search_many(q: str, sets, keyword=False, limit=12, conn=None, within=None, whole=False):
    """One question searched in several scopes at once: `sets` is [(scope, projects, exclude), ...], the answer one
    ranked list for each. `whole` gives every hit its chunk's text as x["text"].

    What the scopes share is done once (the question's vector, the ranking of its words), and what waits for
    another machine runs beside what works on this one. Before (2026-12-13) a caller with two scopes started two
    programs: the embedder has one slot, so the second question waited for the first, and the words of the question
    were ranked twice, after the vectors and not beside them."""
    deadline = None if within is None else time.monotonic() + within
    with concurrent.futures.ThreadPoolExecutor(max_workers=2 + len(sets)) as pool:
        vector = None if keyword else pool.submit(_question_vector, q, deadline)
        words = pool.submit(_local_word_rows, q, sets, deadline)
        if conn is not None:                # the caller's connection: one scope after another
            return [_search_one(q, one, i, vector, words, limit, conn, deadline, whole) for i, one in enumerate(sets)]
        runs = [pool.submit(_search_one, q, one, i, vector, words, limit, None, deadline, whole)
                for i, one in enumerate(sets)]
        return [r.result() for r in runs]


#: Seconds past its budget that a search may spend on showing what it found: a hit without its passage helps little.
LAST_STEPS = 1.0


def _last_step(cur, deadline, what, run):
    """One of the small queries after the ranking. It never costs the hits: on a failure, or when a budgeted search has
    no time left for it, they are shown without what it would have added."""
    try:
        cur.execute("SAVEPOINT last_step")
        if deadline is not None:
            cur.execute("SELECT set_config('statement_timeout', %s, true)",
                        [str(max(50, int((_left(deadline) + LAST_STEPS) * 1000)))])
        out = run()
        cur.execute("RELEASE SAVEPOINT last_step")
        return out
    except Exception as e:
        print(f"({what} skipped: {str(e).splitlines()[0] if str(e) else type(e).__name__})", file=sys.stderr)
        try:
            cur.execute("ROLLBACK TO SAVEPOINT last_step")
        except Exception:
            pass
        return None


def _search_one(q, one, index, vector, words, limit, conn, deadline, whole):
    scope, projects, exclude = one
    owned = conn is None
    try:
        conn = conn or load_conn(_left(deadline))
    except Exception as e:
        found = words.result()[index] if deadline is not None else None
        if found is None:
            raise
        # Someone is waiting, the server does not answer, and the words are on this machine.
        print(f"(meaning and passages skipped, words alone: {e})", file=sys.stderr)
        results = {}
        _merge_word_rows(results, found)
        return _fuse_ranked(results, limit)
    cur = conn.cursor()
    try:
        cur.execute(f"SET LOCAL work_mem = '{SEARCH_WORK_MEM}'")
    except Exception:
        pass
    # Two independent hard filters, both threaded through the existing
    # where_scope/params_scope seam (kept in placeholder order): source_kind
    # (which corpus) AND project (which repo/project). project scoping is what
    # makes the cross-project index usable — restrict "was this tried in THIS
    # repo?" to the repo, instead of leaking cross-project noise.
    where_parts, params_scope = [], []
    if scope:
        where_parts.append(" AND source_kind = ANY(%s)")
        params_scope.append(scope)
    if exclude:
        # Postgres skips the excluded partition outright for this form (checked with EXPLAIN).
        where_parts.append(" AND source_kind <> ALL(%s)")
        params_scope.append(list(exclude))
    if projects:
        where_parts.append(" AND project = ANY(%s)")
        params_scope.append(projects)
    where_scope = "".join(where_parts)
    # Two layers. Semantic: when embeddings exist and the embedder answers. Keyword: no GPU; exact phrase only for
    # short queries, since the FTS layers serve long natural-language ones better. The semantic layer goes first on
    # this connection, because it answers in about the same time whatever the question's length while the keyword
    # layer, where Postgres has to find the words, runs one query for each word.
    results = {}
    if vector is not None:
        _semantic_results(cur, q, where_scope, params_scope, results, deadline, vector=vector.result)
    _keyword_results(cur, q, where_scope, params_scope, deadline, results, words=words.result()[index])
    def hashes_of(ids):
        cur.execute("SELECT id, content_hash FROM chunks WHERE id = ANY(%s) "
                    "AND source_kind <> ALL(%s)", [ids, ["code", "git_commit"]])
        return dict(cur.fetchall())
    hashes = _last_step(cur, deadline, "duplicate check", lambda: hashes_of(list(results))) if results else {}
    ranked = _fuse_ranked(results, limit, hashes or {})
    _last_step(cur, deadline, "dates", lambda: _show_source_dates(cur, ranked))
    _last_step(cur, deadline, "snippets", lambda: _fill_snippets(cur, q, ranked))
    if whole:
        texts = _last_step(cur, deadline, "passages", lambda: _whole_texts(cur, [x["r"][0] for x in ranked])) or {}
        for x in ranked:
            x["text"] = texts.get(x["r"][0], "")
    if owned:
        conn.close()
    return ranked

def _coverage_sql(scope, projects, exclude=None):
    where, params = [], []
    if scope:
        where.append("source_kind = ANY(%s)")
        params.append(list(scope))
    if exclude:
        where.append("source_kind <> ALL(%s)")
        params.append(list(exclude))
    if projects:
        where.append("project = ANY(%s)")
        params.append(list(projects))
    sql = ("SELECT source_kind, count(*) FILTER (WHERE embedding IS NULL), count(*) FROM chunks"
           + (" WHERE " + " AND ".join(where) if where else "") + " GROUP BY 1")
    return sql, params

def _embedding_coverage(scope, projects, exclude=None):
    """Per source kind: (kind, chunks with no embedding, chunks), for exactly what a search covers.
    Its own connection, so it can run beside the search. Counted live: nothing is cached."""
    sql, params = _coverage_sql(scope, projects, exclude)
    conn = load_conn()
    try:
        cur = conn.cursor()
        cur.execute("SET statement_timeout = '3s'")
        cur.execute(sql, params)
        return cur.fetchall()
    finally:
        conn.close()

def _coverage_notice(rows=None, error=None, late=False):
    """The line a search prints on stderr when part of what it covered cannot be found by meaning.

    None when every chunk in scope has an embedding. Why it exists: from 2026-09-05 to 2026-10-09 the
    newest notes had no embeddings, every search over them fell back to shared words, and nothing said so."""
    if late or error:
        why = "the count did not come back in time" if late else f"the count failed: {error}"
        return (f"mannaminne: could not check how much of this scope is embedded ({why}). "
                f"Results may rest on shared words only.")
    parts = [f"{kind} {pending:,} of {total:,} ({round(100 * pending / total)}%)"
             for kind, pending, total in sorted(rows or [], key=lambda r: -r[1]) if pending and total]
    if not parts:
        return None
    return ("mannaminne: search by meaning is PARTIAL here. Chunks with no embedding yet: " + " · ".join(parts)
            + ". Those can be found by shared words only, and the newest notes are the likeliest to be among them.")

def _whole_texts(cur, ids):
    """The whole chunk text for each hit id, one query (`--whole`)."""
    if not ids:
        return {}
    cur.execute("SELECT id, text FROM chunks WHERE id = ANY(%s)", [list(ids)])
    return dict(cur.fetchall())


def cmd_search(args):
    q = " ".join(args.query)
    scope = _scope(args)
    exclude = _exclude(args, scope)
    projects = _project_scope(args)
    within = getattr(args, "within", None)
    whole = getattr(args, "whole", False)
    also = [_also_scope(a) for a in getattr(args, "also", None) or []]
    cover, counter = {}, None
    if not args.keyword and within is None:
        import threading

        def _count():
            try:
                cover["rows"] = _embedding_coverage(scope, projects, exclude)
            except Exception as e:  # the notice must never break a search, and never stay quiet either
                cover["error"] = str(e)[:120]
        counter = threading.Thread(target=_count, daemon=True)
        counter.start()
    if also:
        lists = search_many(q, [(scope, projects, exclude), *also], keyword=args.keyword, limit=args.limit,
                            within=within, whole=whole)
    else:
        lists = [search_results(q, scope=scope, projects=projects, keyword=args.keyword, limit=args.limit,
                                exclude=exclude, within=within, whole=whole)]
    if counter:
        counter.join(timeout=2.5)
        note = _coverage_notice(cover.get("rows"), cover.get("error"), late=counter.is_alive())
        if note:
            print(note, file=sys.stderr)
    for n, ranked in enumerate(lists):
        _print_hits(ranked, pretty=getattr(args, "pretty", False), whole=whole, number=n if also else None)


def _print_hits(ranked, pretty, whole, number):
    """One search's hits. `number`: which of several searches they belong to (`--also`), as the field `set`."""
    if not pretty:
        # DEFAULT: JSONL — one JSON object per hit. date / source / score are
        # FIELDS, not a droppable prose header line, so a consuming agent that
        # filters the results cannot accidentally strip recency/source/relevance
        # (the 2026-07 miss that motivated making JSON the default). No results
        # → zero lines (exit 0). --pretty restores the coloured human prose.
        for i, x in enumerate(ranked, 1):
            r = x["r"]
            print(json.dumps({
                **({} if number is None else {"set": number}),
                **({"text": x.get("text", "")} if whole else {}),
                "rank": i,
                "source": r[1],
                "created": r[5] or None,
                "updated": (r[6] if len(r) > 6 else None) or None,
                "project": r[2],
                "title": r[3],
                "sem": round(x["sem"], 3),
                "kw": bool(x["kw"]),
                "snippet": (r[4] or "").replace("\n", " ")[:500],
                # The chunk's id names the thing to open: a note's path, a session's id, a commit (2026-11-08).
                "id": r[0],
            }, ensure_ascii=False))
        return
    if not ranked:
        print("No results."); return
    tag = {"session": "\033[36m[session]", "doc": "\033[33m[doc]", "messenger": "\033[35m[msgr]",
           "aichat": "\033[34m[aichat]", "note": "\033[32m[note]", "email": "\033[90m[email]",
           "things3": "\033[93m[things3]", "fyr": "\033[91m[fyr]",
           "screenshot": "\033[96m[shot]", "git_commit": "\033[92m[commit]",
           "code": "\033[94m[code]", "fbgroup": "\033[35m[fbgroup]", "facebook": "\033[35m[fb]",
           "ruby": "\033[91m[ruby]", "chat": "\033[35m[chat]", "link": "\033[36m[link]",
           "beeper": "\033[35m[beeper]"}
    for i, x in enumerate(ranked, 1):
        r = x["r"]
        kw = " \033[32m[kw]\033[0m" if x["kw"] else ""
        # Date is a BRIGHT visual anchor (not buried in dim parens): on a
        # flip-flopped topic the reader must instantly see which hit is current.
        date = f" \033[1;33m{r[5]}\033[0m" if r[5] else ""
        print(f"{i}. {tag.get(r[1],'[?]')}\033[0m \033[1m{r[3]}\033[0m{date}  "
              f"\033[2m({r[2]}, sem={x['sem']:.2f})\033[0m{kw}")
        print(f"   \033[2m{(r[4] or '').replace(chr(10),' ')[:180]}\033[0m")

def _result_blob(result) -> str:
    return " ".join(str(x or "") for x in result["r"]).lower()

def _case_scope(case):
    scope = case.get("scope")
    if isinstance(scope, str):
        return [scope]
    if isinstance(scope, list):
        return scope
    return None

def _case_exclude(case):
    """An eval case searches what a plain `mannaminne "<query>"` searches, unless it says otherwise:
    a named scope, or `"all": true` for every source."""
    if _case_scope(case) or case.get("all"):
        return None
    return list(DEFAULT_EXCLUDED_KINDS)

def _case_projects(case):
    proj = case.get("project") or case.get("repo")
    if isinstance(proj, str):
        return [proj]
    if isinstance(proj, list):
        return proj
    return None

def _case_expectations(case):
    exp = case.get("must_match") or case.get("expected") or []
    if isinstance(exp, (str, dict)):
        return [exp]
    return exp

def _expectation_matches(result, expected) -> bool:
    blob = _result_blob(result)
    if isinstance(expected, str):
        return expected.lower() in blob
    if isinstance(expected, dict):
        checks = []
        if expected.get("contains"):
            checks.append(str(expected["contains"]).lower() in blob)
        field_map = {"id": 0, "source_kind": 1, "project": 2, "title": 3, "text": 4, "created": 5}
        for key, idx in field_map.items():
            if expected.get(key):
                checks.append(str(expected[key]).lower() in str(result["r"][idx] or "").lower())
        return bool(checks) and all(checks)
    return False

def _hit_rank(results, expectations):
    for i, r in enumerate(results, 1):
        if any(_expectation_matches(r, e) for e in expectations):
            return i
    return None

def _pctl(values, pct: float) -> float:
    if not values:
        return 0.0
    vals = sorted(values)
    idx = min(len(vals) - 1, max(0, int(round((len(vals) - 1) * pct))))
    return vals[idx]

#: A query set written against one person's corpus is that person's data: the
#: questions say what is in the corpus. So the real sets live outside the
#: repository, beside the other personal lists, and the repository carries one
#: invented example that shows the format.
REPO_EVAL_EXAMPLE = Path(__file__).resolve().parents[1] / "eval" / "example_queries.json"

def _eval_dir() -> Path:
    return Path(os.environ.get("MANNAMINNE_EVAL_DIR")
                or os.path.expanduser("~/.config/mannaminne/eval"))

def _eval_file(arg) -> Path:
    """The query set to run. No argument: the private `golden_queries.json` when
    there is one, else the repository's example. A path that exists is used as
    given; a bare name is looked up in the private directory."""
    if not arg:
        private = _eval_dir() / "golden_queries.json"
        return private if private.is_file() else REPO_EVAL_EXAMPLE
    given = Path(arg).expanduser()
    if given.is_file():
        return given
    private = _eval_dir() / given.name
    if private.is_file():
        return private
    sys.exit(f"no query set {arg!r}: looked at {given} and in {_eval_dir()}")

def cmd_eval(args):
    path = _eval_file(args.file)
    print(f"query set: {path}", file=sys.stderr)
    cases = json.loads(path.read_text(encoding="utf-8"))
    conn = load_conn()
    rows = []
    hits = 0
    rr_sum = 0.0
    latencies = []
    for case in cases:
        q = case["query"]
        expectations = _case_expectations(case)
        t0 = time.perf_counter()
        ranked = search_results(q, scope=_case_scope(case), projects=_case_projects(case),
                                keyword=args.keyword, limit=args.k, conn=conn,
                                exclude=_case_exclude(case))
        latency_ms = (time.perf_counter() - t0) * 1000
        latencies.append(latency_ms)
        # The result rows carry only left(text,200), so a topic word deeper in the
        # chunk read as a MISS even when the right document was returned at rank 1.
        # Measured 2026-08-19: 'hälsa' and 'wireguard' both exist in the corpus and
        # both were retrieved, yet failed their label on the truncation alone. Widen
        # the blob with the full text before judging, so the instrument measures
        # retrieval rather than snippet luck.
        ids = [r["r"][0] for r in ranked]
        if ids:
            cur = conn.cursor()
            cur.execute("SELECT id,text FROM chunks WHERE id = ANY(%s)", [ids])
            full = dict(cur.fetchall())
            for r in ranked:
                r["r"] = tuple(r["r"]) + (full.get(r["r"][0], ""),)
        rank = _hit_rank(ranked, expectations)
        hit = rank is not None
        hits += 1 if hit else 0
        rr_sum += (1.0 / rank) if rank else 0.0
        rows.append({"query": q, "hit": hit, "rank": rank,
                     "latency_ms": round(latency_ms, 1),
                     "top": [r["r"][3] for r in ranked[:3]]})
    conn.close()
    summary = {"cases": len(cases), f"recall@{args.k}": hits / len(cases) if cases else 0.0,
               "mrr": rr_sum / len(cases) if cases else 0.0,
               "latency_ms_avg": round(sum(latencies) / len(latencies), 1) if latencies else 0.0,
               "latency_ms_p95": round(_pctl(latencies, 0.95), 1),
               "rows": rows}
    if args.json:
        print(json.dumps(summary, indent=2))
        return
    print(f"eval: {summary['cases']} cases  recall@{args.k}={summary[f'recall@{args.k}']:.2f}  "
          f"mrr={summary['mrr']:.2f}  avg={summary['latency_ms_avg']:.1f}ms  "
          f"p95={summary['latency_ms_p95']:.1f}ms")
    for row in rows:
        mark = "ok" if row["hit"] else "MISS"
        rank = row["rank"] if row["rank"] is not None else "-"
        print(f"  {mark:4} rank={rank:>2} {row['latency_ms']:>7.1f}ms  {row['query']}")
        if args.show_top or not row["hit"]:
            for title in row["top"]:
                print(f"       top: {title}")

def cmd_stats(args):
    conn = load_conn(); cur = conn.cursor()
    cur.execute("SELECT source_kind,count(*),count(embedding) FROM chunks GROUP BY source_kind ORDER BY 2 DESC")
    print("mannaminne (Postgres+pgvector on Darwin) — chunk counts:")
    tot = emb = 0
    for k, c, e in cur.fetchall():
        print(f"  {k:10} {c:>8} chunks  ({e} embedded)"); tot += c; emb += e
    print(f"  {'TOTAL':10} {tot:>8} chunks  ({emb} embedded, {tot-emb} pending)")

# --- scope / cli ------------------------------------------------------------

def _scope(args):
    flags = []
    for k in ("session", "doc", "messenger", "aichat", "note", "email",
              "things3", "fyr", "screenshot", "git_commit", "code", "said", "fbgroup", "ruby",
              "chat", "facebook", "link", "beeper"):
        if getattr(args, k, False):
            flags.append(k)
    if flags:
        return flags
    invoked = os.environ.get("MANNAMINNE_INVOKED_AS") or os.path.basename(sys.argv[0])
    if invoked == "ccsearch":
        return ["session", "doc", "git_commit", "code"]   # ccsearch alias → code-project sources
    return None                     # mannaminne / minne → every source but mail, see _exclude

def _exclude(args, scope):
    """Kinds a search leaves out: mail, unless a kind was named or `--all` was given."""
    if scope or getattr(args, "all", False):
        return None
    return list(DEFAULT_EXCLUDED_KINDS)

def _project_scope(args):
    """Hard project/repo filter (WHERE project = ANY). `--project brf-auto` or
    `--project a b c`. Empty → no project filter (all projects)."""
    proj = getattr(args, "project", None)
    return [p for p in proj if p] if proj else None

def _also_scope(flags: str):
    """The (scope, projects, exclude) that a string of scope flags names, as after `--also`."""
    import shlex
    sp = argparse.ArgumentParser(prog="mannaminne --also")
    _add_search_args(sp)
    a = sp.parse_args(shlex.split(flags))
    scope = _scope(a)
    return scope, _project_scope(a), _exclude(a, scope)

def _add_search_args(sp):
    sp.add_argument("query", nargs="*")
    sp.add_argument("-k", "--keyword", action="store_true")
    sp.add_argument("-n", "--limit", type=int, default=12)
    sp.add_argument("-s", "--session", action="store_true")
    sp.add_argument("-d", "--doc", action="store_true")
    sp.add_argument("-m", "--messenger", action="store_true")
    sp.add_argument("-a", "--aichat", action="store_true")
    sp.add_argument("--note", action="store_true")
    sp.add_argument("-e", "--email", action="store_true",
                    help="search mail (a plain search leaves mail out)")
    sp.add_argument("-A", "--all", action="store_true",
                    help="search every source, mail included (slower: mail is read from disk)")
    sp.add_argument("-t", "--things3", action="store_true")
    sp.add_argument("-f", "--fyr", action="store_true")
    sp.add_argument("-p", "--photos", dest="screenshot", action="store_true")
    sp.add_argument("-g", "--git", dest="git_commit", action="store_true")
    sp.add_argument("-c", "--code", action="store_true")
    sp.add_argument("--said", action="store_true",
                    help="search only what Fredrik himself typed in Claude Code sessions "
                         "(left out of a plain search, where -s holds the same words)")
    sp.add_argument("--fbgroup", action="store_true",
                    help="the 2011-2013 Facebook group (Collaborative Argumentation Analysis), "
                         "one source per post with its comments")
    sp.add_argument("--facebook", action="store_true",
                    help="his own Facebook posts and comments, 2007 on (one source per kind and day)")
    sp.add_argument("--chat", action="store_true",
                    help="Skype (2012-2018) and Adium (ICQ, Google Talk, MSN, Facebook chat, IRC; "
                         "2010-2011), one source per conversation per day")
    sp.add_argument("-b", "--beeper", action="store_true",
                    help="chats in Beeper: Messenger (encrypted one-to-one chats and anything newer than "
                         "the Facebook download), WhatsApp, Signal, Instagram, Discord; one source per "
                         "conversation per day (from 2026-11-08)")
    sp.add_argument("--links", dest="link", action="store_true",
                    help="links he saved instead of keeping tabs open (the lankar inbox, from 2026-11-08)")
    sp.add_argument("--ruby", action="store_true",
                    help="what Fredrik said to Ruby, the voice assistant, and what she answered "
                         "(from 2026-01-16)")
    sp.add_argument("-P", "--project", "--repo", nargs="*",
                    help="restrict to project/repo(s), e.g. --project brf-auto")
    sp.add_argument("--also", action="append", metavar="FLAGS",
                    help="search the same question in one more scope at the same time, e.g. --also=-d or "
                         "--also='-d -P deliberus'; may be repeated. Each hit then says which search found it in the "
                         "field `set` (0 is the main one). Costs little more than one search.")
    sp.add_argument("--within", type=float, default=None, metavar="SECONDS",
                    help="return what is found within this many seconds, meaning first, then the longest words; "
                         "no embedding-coverage notice (for hooks, which someone waits for)")
    sp.add_argument("--whole", action="store_true",
                    help="JSONL only: add a `text` field with each hit's whole chunk. The snippet is a "
                         "window on the match for choosing what to open; a reader that quotes or predicts "
                         "from a hit needs the room, not the window (2026-10-18).")
    sp.add_argument("--pretty", action="store_true",
                    help="human-readable coloured prose output. DEFAULT is JSONL "
                         "(one JSON object per hit with date/source/score/snippet "
                         "fields) so an agent consuming results can't accidentally "
                         "strip a load-bearing field by grepping the prose.")

def main():
    argv = sys.argv[1:]
    cmds = {"ingest", "embed", "stats", "search", "eval", "judge-mail", "sync-words", "beside"}
    if not argv or argv[0] not in cmds:
        sp = argparse.ArgumentParser(prog="mannaminne")
        _add_search_args(sp)
        a = sp.parse_args(argv)
        if not a.query:
            print("usage: mannaminne <query> | ingest [--sources ...] | embed | search [-smdan] | stats | judge-mail | "
                  "sync-words | beside (which documents lie beside a whole text, piece by piece)")
            return
        cmd_search(a)
        return
    cmd, rest = argv[0], argv[1:]
    if cmd == "ingest":
        sp = argparse.ArgumentParser(); sp.add_argument("--sources", nargs="*")
        cmd_ingest(sp.parse_args(rest))
    elif cmd == "embed":
        sp = argparse.ArgumentParser()
        sp.add_argument("--limit", type=int, default=0,
                        help="maximum pending chunks to embed in this run")
        sp.add_argument("--project", nargs="*", default=None,
                        help="embed only these projects' chunks, e.g. --project deliberus")
        sp.add_argument("--kind", nargs="*", default=None,
                        help="embed only these source kinds: doc, code, git_commit, session, ...")
        sp.add_argument("--sender", nargs="*", default=None,
                        help="only mail from these sender domains (subdomains count)")
        cmd_embed(sp.parse_args(rest))
    elif cmd == "sync-words":
        cmd_words(None)
    elif cmd == "beside":
        sp = argparse.ArgumentParser(prog="mannaminne beside", description="Reads {\"pieces\": [...], \"projects\": [...]} "
                                     "on stdin; prints the documents nearest to each piece.")
        sp.add_argument("--within", type=float, default=None, metavar="SECONDS")
        import beside
        beside.main(sp.parse_args(rest).within)
    elif cmd == "stats":
        if "--waiting" in rest:   # one number, for scripts: the embedding queue
            conn = load_conn()
            print(waiting_count(conn.cursor()))
        else:
            cmd_stats(None)
    elif cmd == "judge-mail":
        sp = argparse.ArgumentParser(prog="mannaminne judge-mail",
                                     description="Class the mail no sender rule places, from sender and subject.")
        sp.add_argument("--limit", type=int, default=0, help="ask about at most this many mails")
        sp.add_argument("--workers", type=int, default=8)
        sp.add_argument("--max-usd", type=float, default=0.25, help="stop when this much is spent")
        sp.add_argument("--dry-run", action="store_true", help="ask about one batch and store nothing")
        a = sp.parse_args(rest)
        import mail_judge
        conn = load_conn()
        _ensure_email_class(conn, conn.cursor(), verbose=False)   # the sender rules first: they are free
        mail_judge.run(conn, limit=a.limit, workers=a.workers, max_usd=a.max_usd, dry_run=a.dry_run)
    elif cmd == "search":
        sp = argparse.ArgumentParser(); _add_search_args(sp)
        cmd_search(sp.parse_args(rest))
    elif cmd == "eval":
        sp = argparse.ArgumentParser()
        sp.add_argument("--file", default=None,
                        help="a path, or the name of a set in ~/.config/mannaminne/eval/")
        sp.add_argument("-k", type=int, default=10)
        sp.add_argument("--keyword", action="store_true")
        sp.add_argument("--json", action="store_true")
        sp.add_argument("--show-top", action="store_true")
        cmd_eval(sp.parse_args(rest))

if __name__ == "__main__":
    main()
