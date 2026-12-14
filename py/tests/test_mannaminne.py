import io
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import mannaminne as m


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self):
        return json.dumps(self.payload).encode()


class ChunkingTests(unittest.TestCase):
    def test_char_chunk_overlap_and_limit(self):
        chunks = list(m.chunk("abcdefghij", size=4, overlap=1, max_chunks=3))
        self.assertEqual(chunks, [(0, "abcd"), (1, "defg"), (2, "ghij")])

    def test_markdown_chunks_repeat_heading_path(self):
        text = "# Alpha\n" + ("one two three four five " * 20) + "\n## Beta\nBeta body"
        chunks = list(m.chunk_markdown(text, size=90, overlap=10, max_chunks=20))
        alpha_chunks = [c for _, c in chunks if "one two" in c or "three four" in c]
        self.assertTrue(alpha_chunks)
        self.assertTrue(all(c.startswith("Heading: Alpha\n\n") for c in alpha_chunks))
        self.assertTrue(any(c.startswith("Heading: Alpha > Beta\n\n") for _, c in chunks))

    def test_rows_strip_nuls_and_hash_chunk_text(self):
        rows = list(m._rows("doc", "doc:x", "proj", "T\x00itle", "a\x00b", "",
                            chunker=lambda _full: [(0, "a\x00b")]))
        self.assertEqual(rows[0][5], "Title")
        self.assertEqual(rows[0][6], "ab")
        # Index 8 is `updated`, 9 is the content hash. The assertion below read
        # index 8 as the hash and had been failing since the created/updated split
        # added a column ahead of it (commit 2bf1bf3) — column drift, not a bug in
        # _rows. `updated` floors to `created` when not given, which is "" here.
        self.assertEqual(rows[0][8], "")
        self.assertEqual(rows[0][9], m.h("ab"))


class EmbeddingTests(unittest.TestCase):
    def setUp(self):
        self.old = (
            m._EMBED_URL_CACHE, m.EXPLICIT_EMBED_URL, m.Z4_EMBED_URL,
            m.DARWIN_EMBED_URL, m.EMBED_DIM, m.EMBED_PROBE_TIMEOUT,
            m.EMBED_TIMEOUT,
        )
        m._EMBED_URL_CACHE = None
        m.EXPLICIT_EMBED_URL = None
        m.Z4_EMBED_URL = "http://z4.local/v1/embeddings"
        m.DARWIN_EMBED_URL = "http://darwin.local/v1/embeddings"
        m.EMBED_DIM = 3
        m.EMBED_PROBE_TIMEOUT = 0.5
        m.EMBED_TIMEOUT = 12.0
        # Isolate the Z4 cooldown file so a real cooldown left by live embed runs
        # doesn't make these Z4-preference tests skip Z4.
        self._old_cooldown_file = m.Z4_COOLDOWN_FILE
        m.Z4_COOLDOWN_FILE = os.path.join(tempfile.gettempdir(), "mannaminne-test-nocooldown")
        m._z4_clear_cooldown()

    def tearDown(self):
        (
            m._EMBED_URL_CACHE, m.EXPLICIT_EMBED_URL, m.Z4_EMBED_URL,
            m.DARWIN_EMBED_URL, m.EMBED_DIM, m.EMBED_PROBE_TIMEOUT,
            m.EMBED_TIMEOUT,
        ) = self.old
        m.Z4_COOLDOWN_FILE = self._old_cooldown_file

    def test_embed_batch_prefers_z4_when_available(self):
        calls = []

        def fake_urlopen(req, timeout):
            calls.append((req.full_url, timeout, json.loads(req.data.decode())))
            return FakeResponse({"data": [{"embedding": [1, 2, 3, 4]}]})

        with mock.patch("urllib.request.urlopen", fake_urlopen):
            self.assertEqual(m._embed_batch(["hello"]), [[1, 2, 3]])

        self.assertEqual(calls[0][0], "http://z4.local/v1/embeddings")
        self.assertEqual(m._EMBED_URL_CACHE, "http://z4.local/v1/embeddings")

    def test_embed_batch_falls_back_to_darwin(self):
        calls = []

        def fake_urlopen(req, timeout):
            calls.append((req.full_url, timeout))
            if req.full_url == "http://z4.local/v1/embeddings":
                raise TimeoutError("z4 unavailable")
            return FakeResponse({"data": [{"embedding": [4, 5, 6, 7]}]})

        with mock.patch("urllib.request.urlopen", fake_urlopen):
            self.assertEqual(m._embed_batch(["hello"]), [[4, 5, 6]])

        self.assertEqual(calls, [
            ("http://z4.local/v1/embeddings", 0.5),
            ("http://darwin.local/v1/embeddings", 12.0),
        ])
        self.assertEqual(m._EMBED_URL_CACHE, "http://darwin.local/v1/embeddings")

    def test_embed_batch_retries_z4_after_darwin_cache(self):
        m._EMBED_URL_CACHE = "http://darwin.local/v1/embeddings"
        calls = []

        def fake_urlopen(req, timeout):
            calls.append(req.full_url)
            return FakeResponse({"data": [{"embedding": [7, 8, 9, 10]}]})

        with mock.patch("urllib.request.urlopen", fake_urlopen):
            self.assertEqual(m._embed_batch(["hello"]), [[7, 8, 9]])

        self.assertEqual(calls, ["http://z4.local/v1/embeddings"])
        self.assertEqual(m._EMBED_URL_CACHE, "http://z4.local/v1/embeddings")

    def test_embed_pairs_splits_failed_batches(self):
        def fake_embed(texts):
            if len(texts) > 1:
                raise RuntimeError("batch too large")
            return [[len(texts[0])]]

        with mock.patch.object(m, "_embed_batch", fake_embed):
            out = m._embed_pairs([("a", "hello"), ("b", "world!")])

        self.assertEqual(out, [("a", [5]), ("b", [6])])

    def test_post_embed_parses_context_exceeded_400(self):
        # llama.cpp returns HTTP 400 when a single input exceeds the server's
        # token context (Darwin embedder ctx=512). _post_embed must surface a
        # typed EmbedContextExceeded carrying the parsed budget, not a generic
        # error, so the caller can truncate-and-retry.
        import urllib.error
        body = (b'{"error":{"code":400,"message":"request (548 tokens) exceeds '
                b'the available context size (512 tokens), try increasing it"}}')

        def fake_urlopen(req, timeout):
            raise urllib.error.HTTPError(
                req.full_url, 400, "Bad Request", {}, io.BytesIO(body))

        with mock.patch("urllib.request.urlopen", fake_urlopen):
            with self.assertRaises(m.EmbedContextExceeded) as ctx:
                m._post_embed("http://darwin.local/v1/embeddings", ["x" * 750], 12.0)
        self.assertEqual(ctx.exception.budget_tokens, 512)
        self.assertEqual(ctx.exception.request_tokens, 548)

    def test_embed_batch_propagates_context_exceeded_over_generic(self):
        # z4 down (network) + darwin ctx-exceeded => the batch must raise the
        # typed EmbedContextExceeded (so _embed_pairs can truncate), NOT the
        # generic "all endpoints failed" RuntimeError.
        def fake_post(url, texts, timeout):
            if url == m.Z4_EMBED_URL:
                raise TimeoutError("z4 down")
            raise m.EmbedContextExceeded(budget_tokens=512, request_tokens=548)

        with mock.patch.object(m, "_post_embed", fake_post):
            with self.assertRaises(m.EmbedContextExceeded):
                m._embed_batch(["x" * 750])

    def test_embed_pairs_truncates_over_context_single_chunk(self):
        # A single over-context chunk must be shrunk to fit and embedded (head
        # semantic vector) rather than dropped to NULL forever. Simulate a
        # 512-ctx endpoint that rejects inputs longer than 500 chars.
        long = "x" * 750

        def fake_embed(texts):
            if len(texts[0]) > 500:
                raise m.EmbedContextExceeded(budget_tokens=512, request_tokens=550)
            return [[1, 2, 3]]

        with mock.patch.object(m, "_embed_batch", fake_embed):
            out = m._embed_pairs([("cid", long)])
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0][0], "cid")
        self.assertEqual(out[0][1], [1, 2, 3])

    def test_embed_pairs_records_drop_reason_not_misleading_default(self):
        # A persistent non-ctx failure must surface its real reason via
        # _LAST_DROP_REASON so cmd_embed stops mislabeling it "endpoint down".
        m._LAST_DROP_REASON = None

        def fake_embed(texts):
            raise RuntimeError("all embedding endpoints failed: boom")

        with mock.patch.object(m, "_embed_batch", fake_embed):
            out = m._embed_pairs([("cid", "hello")])
        self.assertEqual(out, [])
        self.assertIsNotNone(m._LAST_DROP_REASON)
        self.assertIn("boom", m._LAST_DROP_REASON)


class RankingAndEvalTests(unittest.TestCase):
    def row(self, title):
        return ("id", "doc", "proj", title, "text", "")

    def source_row(self, source_id, title):
        return (f"{source_id}#0", "doc", "proj", title, "text", "")

    def test_query_terms_drop_filler_and_soft_terms_drop_generic_search_words(self):
        self.assertEqual(
            m._query_terms("what did I say about local codebase vector search?"),
            ["local", "codebase", "vector", "search"],
        )
        self.assertEqual(
            m._soft_terms("local codebase vector search"),
            ["codebase", "vector"],
        )

    def test_fusion_keeps_exact_keyword_above_semantic_only(self):
        ranked = m._fuse_ranked({
            "sem": {"r": self.row("semantic generic"), "kw": False, "sem": 0.99, "sem_rank": 1},
            "kw": {"r": self.row("exact needle"), "kw": True, "sem": 0.2, "kw_rank": 1, "exact": True},
        }, limit=2)
        self.assertEqual(ranked[0]["r"][3], "exact needle")

    def test_fusion_deduplicates_source_objects(self):
        ranked = m._fuse_ranked({
            "doc:one#0": {"r": self.source_row("doc:one", "first chunk"), "kw": True, "kw_rrf": 0.2},
            "doc:one#1": {"r": self.source_row("doc:one", "second chunk"), "kw": True, "kw_rrf": 0.1},
            "doc:two#0": {"r": self.source_row("doc:two", "other source"), "kw": True, "kw_rrf": 0.05},
        }, limit=3)
        self.assertEqual([r["r"][3] for r in ranked], ["first chunk", "other source"])

    def test_expectation_matching_supports_strings_and_fields(self):
        result = {"r": ("id:1", "doc", "dotfiles", "CLAUDE.md", "mannaminne canonical", "")}
        self.assertTrue(m._expectation_matches(result, "canonical"))
        self.assertTrue(m._expectation_matches(result, {"title": "CLAUDE.md", "project": "dotfiles"}))
        self.assertFalse(m._expectation_matches(result, {"title": "other"}))


class SessionDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self._old_env = os.environ.get("MANNAMINNE_SESSION_PATHS")
        # Never the real Cursor archive on FERMI: each test names its own exports.
        self._cursor = mock.patch.dict(os.environ, {"MANNAMINNE_CURSOR_GLOBS": ""})
        self._cursor.start()

    def tearDown(self):
        self._cursor.stop()
        if self._old_env is None:
            os.environ.pop("MANNAMINNE_SESSION_PATHS", None)
        else:
            os.environ["MANNAMINNE_SESSION_PATHS"] = self._old_env

    # Shapes copied from real files on 2026-11-30: a claude-code-log v0.5.1 cache entry
    # (~/.claude/projects/-Users-fredrikbranstrom-dotfiles/cache/, December 2025) and the
    # head of a Cursor 1.2.1 markdown export (agent-loom/transcripts/, July 2025).
    _CACHE = {
        "_no_timestamp": [{"type": "summary", "summary": "Serena shims", "leafUuid": "x", "cwd": None}],
        "2025-12-20T11:17:50.392Z": [{"type": "user", "timestamp": "2025-12-20T11:17:50.392Z",
            "message": {"role": "user", "content": [{"citations": None, "type": "text",
                "text": "Read up on the Claude Code shims pipeline - put a subagent on finding out all there is to know about it."}]}}],
        "2025-12-20T11:17:58.665Z": [{"type": "assistant", "timestamp": "2025-12-20T11:17:58.665Z",
            "message": {"role": "assistant", "content": [{"citations": None, "type": "text",
                "text": "I see the error in the screenshot - \"The language server manager is not initialized\" during project activation."}]}}],
        "2025-12-20T11:18:06.661Z": [{"type": "assistant", "timestamp": "2025-12-20T11:18:06.661Z",
            "message": {"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_1", "name": "Task",
                "input": {"prompt": "tool input must not be indexed"}}]}}],
    }
    _CURSOR = ("# Create Norn HUD Electron + Capacitor skeleton\n"
               "_Exported on 7/8/2025 at 01:13:46 GMT+2 from Cursor (1.2.1)_\n\n---\n\n"
               "**User**\n\nCreate an Electron + Capacitor skeleton for the \u201cNorn HUD\u201d:\n\n"
               "Vite + React + Tailwind; install shadcn/ui and Radix for a native-feel Card + Button,\n\n---\n\n"
               "**Cursor**\n\nI'll create the Norn HUD skeleton with Electron and Capacitor.\n\n---\n")

    def test_old_sessions_from_claude_code_log_cache_are_read_once(self):
        import tempfile
        sid = "40afeb02-2ba1-4c1e-9d3b-0a1b2c3d4e5f"
        both = "11111111-2222-4333-8444-555555555555"
        with tempfile.TemporaryDirectory() as live, tempfile.TemporaryDirectory() as arch:
            for root in (live, arch):     # the live cache and its identical FERMI copy
                c = Path(root) / "-Users-x-dotfiles" / "cache"
                c.mkdir(parents=True)
                (c / f"{sid}.json").write_text(json.dumps(self._CACHE), encoding="utf-8")
                (c / f"{both}.json").write_text(json.dumps(self._CACHE), encoding="utf-8")
                (c / "index.json").write_text(json.dumps({"sessions": {}}), encoding="utf-8")
            self._write_session(live, "-Users-x-dotfiles", both, "the transcript wins")
            os.environ["MANNAMINNE_SESSION_PATHS"] = f"{live}{os.pathsep}{arch}"
            rows = list(m.discover_sessions())
        by = {}
        for r in rows:
            by.setdefault(r[2], []).append(r)
        self.assertEqual(set(by), {f"session:{sid}", f"session:{both}"})
        text = " ".join(r[6] for r in by[f"session:{sid}"])
        self.assertIn("user: Read up on the Claude Code shims pipeline", text)
        self.assertIn("assistant: I see the error in the screenshot", text)
        self.assertNotIn("tool input must not be indexed", text)
        self.assertEqual(by[f"session:{sid}"][0][7], "2025-12-20")
        self.assertEqual(by[f"session:{sid}"][0][4], "dotfiles")
        self.assertIn("the transcript wins", " ".join(r[6] for r in by[f"session:{both}"]))

    def test_a_title_only_live_file_does_not_hide_the_archive_copy(self):
        # The desktop app appends title lines to transcripts; for a moved session that
        # would leave a live file with no messages, which used to claim the session id.
        import tempfile
        with tempfile.TemporaryDirectory() as live, tempfile.TemporaryDirectory() as arch:
            d = Path(live) / "proj-alpha"
            d.mkdir()
            (d / "moved-sid.jsonl").write_text(json.dumps(
                {"type": "custom-title", "customTitle": "Renamed", "sessionId": "moved-sid"}) + "\n")
            self._write_session(arch, "proj-alpha", "moved-sid", "needle in the archive copy")
            os.environ["MANNAMINNE_SESSION_PATHS"] = f"{live}{os.pathsep}{arch}"
            rows = list(m.discover_sessions())
        self.assertIn("needle in the archive copy", " ".join(r[6] for r in rows))

    def test_cursor_exports_read_as_sessions_once_per_text(self):
        import tempfile
        with tempfile.TemporaryDirectory() as live, tempfile.TemporaryDirectory() as cur:
            for proj in ("agent-loom", "copy-of-agent-loom"):
                d = Path(cur) / "exports" / proj
                d.mkdir(parents=True)
                (d / "cursor_create_norn_hud_electron_capacit.md").write_text(self._CURSOR, encoding="utf-8")
            os.environ["MANNAMINNE_SESSION_PATHS"] = live
            with mock.patch.dict(os.environ, {"MANNAMINNE_CURSOR_GLOBS": f"{cur}/exports/*/cursor_*.md"}):
                rows = list(m.discover_sessions())
        self.assertEqual(len({r[2] for r in rows}), 1)
        r = rows[0]
        self.assertTrue(r[2].startswith("session:cursor:"))
        self.assertEqual((r[1], r[4], r[5], r[7]),
                         ("session", "agent-loom", "Create Norn HUD Electron + Capacitor skeleton", "2025-07-08"))
        self.assertIn("user: Create an Electron + Capacitor skeleton", r[6])
        self.assertIn("assistant: I'll create the Norn HUD skeleton", r[6])
        self.assertNotIn("**User**", r[6])

    @staticmethod
    def _write_session(root, projdir, sid, user_text):
        d = Path(root) / projdir
        d.mkdir(parents=True, exist_ok=True)
        line = json.dumps({"type": "user", "timestamp": "2026-05-01T10:00:00Z",
                           "message": {"content": user_text}})
        (d / f"{sid}.jsonl").write_text(line + "\n", encoding="utf-8")

    def test_session_paths_env_override_splits_pathsep_live_first(self):
        os.environ["MANNAMINNE_SESSION_PATHS"] = f"/a/live{os.pathsep}/b/archive"
        self.assertEqual(m._session_paths(), ["/a/live", "/b/archive"])

    def test_discover_sessions_multi_path_dedup_live_wins(self):
        import tempfile
        with tempfile.TemporaryDirectory() as live, tempfile.TemporaryDirectory() as arch:
            # same sid in both roots, different text → live must win
            self._write_session(live, "proj-alpha", "dup-sid", "needle LIVE copy")
            self._write_session(arch, "proj-alpha", "dup-sid", "needle ARCHIVE copy")
            # archive-only session must still be discovered
            self._write_session(arch, "proj-beta", "arch-only", "needle ARCHIVE only")
            os.environ["MANNAMINNE_SESSION_PATHS"] = f"{live}{os.pathsep}{arch}"
            rows = list(m.discover_sessions())
            texts = " ".join(r[6] for r in rows)
            self.assertIn("LIVE copy", texts)
            self.assertNotIn("ARCHIVE copy", texts)          # dup deduped, live won
            self.assertIn("ARCHIVE only", texts)             # archive-unique kept
            sids = {r[2] for r in rows}
            self.assertEqual(sids, {"session:dup-sid", "session:arch-only"})

    def test_discover_fbgroup_one_source_per_post_dated_to_the_latest_year(self):
        # The fixture is one real post of Fredrik's own with his own comment under it,
        # copied from the archive (post 281209868594309); no other member's words.
        import tempfile
        archive = {"group": "Collaborative Argumentation Analysis", "scrape_date": "2026-03-27",
                   "posts": [
                       {"post_id": "281209868594309",
                        "post_url": "https://www.facebook.com/groups/arguable/posts/281209868594309/",
                        "poster_name": "Fredrik Bränström", "timestamp": "14y",
                        "content": "A map of possible features.",
                        "comments": [{"author": "Fredrik Bränström",
                                      "content": "...along with approximate delineation of the \"minimum viable product\", MVP."}]},
                       {"post_id": "2", "post_url": "https://www.facebook.com/groups/arguable/posts/2/",
                        "poster_name": "Fredrik Bränström", "timestamp": "",
                        "content": "", "comments": []},
                       # A re-harvested post: its header's date wins over the relative age, and its
                       # own scraped_at (not the file's date) is what the phrase says it was read on.
                       {"post_id": "765070753541549",
                        "post_url": "https://www.facebook.com/groups/arguable/posts/765070753541549/",
                        "poster_name": "Fredrik Bränström", "timestamp": "11y",
                        "date": "2014-11-27", "date_text": "November 27, 2014",
                        "scraped_at": "2026-10-22T20:00:00+02:00",
                        "content": "So, I was involved in making this happen as a web startup last year.",
                        "comments": []}]}
        with tempfile.TemporaryDirectory() as d:
            Path(d, "2026-03-27_archive.json").write_text(json.dumps(archive), encoding="utf-8")
            Path(d, "2026-03-27_archive.first-run.json").write_text(
                json.dumps({"group": "x", "scrape_date": "2026-03-27",
                            "posts": [{"post_id": "9", "poster_name": "Fredrik Bränström",
                                       "timestamp": "14y", "content": "stale", "comments": []}]}),
                encoding="utf-8")
            old_fp = m._FINGERPRINT_FILE
            m._FINGERPRINT_FILE = str(Path(d) / "fp.json")
            try:
                with mock.patch.dict(os.environ, {"MANNAMINNE_FBGROUP_DIR": d}):
                    rows = list(m.discover_fbgroup())
            finally:
                m._FINGERPRINT_FILE = old_fp
                m._PENDING_FINGERPRINTS.pop("fbgroup", None)
        by_sid = {}
        for r in rows:
            by_sid.setdefault(r[2], []).append(r)
        self.assertEqual(set(by_sid), {"fbgroup:281209868594309", "fbgroup:2", "fbgroup:765070753541549"})   # the first run is skipped
        dated = by_sid["fbgroup:765070753541549"][0]
        self.assertEqual(dated[7], "2014-11-27")
        self.assertIn("on 2014-11-27 (the post's own header, read 2026-10-22)", dated[6])
        post = by_sid["fbgroup:281209868594309"][0]
        self.assertEqual(post[1], "fbgroup")
        self.assertEqual(post[4], "deliberus")
        self.assertEqual(post[5], "Fredrik Bränström: A map of possible features.")
        self.assertEqual(post[7], "2012-03-27")                       # 14 years before the scrape, the latest it can be
        self.assertIn('between 2011-03-27 and 2012-03-27 (Facebook showed "14y" on 2026-03-27)', post[6])
        self.assertIn("\n\nComments:\nFredrik Bränström: ...along with approximate delineation", post[6])
        empty = by_sid["fbgroup:2"][0]
        self.assertEqual(empty[7], "")
        self.assertEqual(empty[5], "Fredrik Bränström: (link or photo post)")
        self.assertIn("date not captured", empty[6])
        self.assertIn("(link or photo post; the text was not captured)", empty[6])

    def _moj(self, s):
        return s.encode("utf-8").decode("latin1")     # how Meta's JSON export writes text

    def _messenger_thread(self, base, folder, other, messages):
        d = Path(base, folder)
        d.mkdir(parents=True)
        Path(d, "message_1.json").write_text(json.dumps({
            "participants": [{"name": self._moj(other)}, {"name": self._moj("Fredrik Bränström")}],
            "title": self._moj(other),
            "messages": [{"sender_name": self._moj(s), "timestamp_ms": ts, "content": self._moj(c)}
                         for s, ts, c in messages]}), encoding="utf-8")

    def test_discover_messenger_reads_a_thread_once_from_the_newer_download(self):
        # His own words from the 2026 download; the other side is invented (public repo).
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            old, new = Path(d, "old/inbox"), Path(d, "new/messages")
            self._messenger_thread(old, "adalund_77", "Ada Lund",
                                   [("Fredrik Bränström", 1500000000000, "Hej, försökte nå dig i går")])
            self._messenger_thread(new / "e2ee_cutover", "adalundqvist_77", "Ada Lundqvist",
                                   [("Fredrik Bränström", 1718302726000, "Får inte igång ljudet på datorn, hör av mig sen"),
                                    ("Fredrik Bränström", 1500000000000, "Hej, försökte nå dig i går")])
            self._messenger_thread(new / "inbox", "boek_88", "Bo Ek",
                                   [("Bo Ek", 1718302700000, "haha")])
            self._messenger_thread(old, "cia_99", "Cia Holm",
                                   [("Cia Holm", 1400000000000, "hej")])
            old_fp = m._FINGERPRINT_FILE
            m._FINGERPRINT_FILE = str(Path(d) / "fp.json")
            try:
                with mock.patch.dict(os.environ, {"MANNAMINNE_MESSENGER_DIR": str(old),
                                                  "MANNAMINNE_MESSENGER_NEWER_DIR": str(new)}):
                    rows = list(m.discover_messenger())
            finally:
                m._FINGERPRINT_FILE = old_fp
                m._PENDING_FINGERPRINTS.pop("messenger", None)
        by_sid = {r[2]: r for r in rows}
        # The thread in both keeps its 2023 source id, so its rows are replaced, not doubled.
        self.assertEqual(set(by_sid), {"msg:adalund_77", "msg:boek_88", "msg:cia_99"})
        ada = by_sid["msg:adalund_77"]
        self.assertIn("Får inte igång ljudet på datorn, hör av mig sen", ada[6])
        self.assertEqual(ada[5], "Ada Lundqvist")
        self.assertEqual(ada[7], "2024-06-13")

    def test_discover_facebook_keeps_his_own_words_apart(self):
        """A post own_words.py lists goes under the project facebook-own, whole; one that only
        quotes an article stays under facebook; comments are his."""
        import hashlib
        with tempfile.TemporaryDirectory() as d:
            act = os.path.join(d, "activity")
            os.makedirs(act)
            mine, quoted = "Seems like a scam. :(", "\"Tests confirmed that the drive produces thrust.\""
            ts = 1464436800
            with open(os.path.join(act, "posts.json"), "w") as f:
                json.dump([{"timestamp": ts, "title": "shared a link.", "text": mine},
                           {"timestamp": ts, "title": "shared a quote.", "text": quoted}], f)
            with open(os.path.join(act, "comments.json"), "w") as f:
                json.dump([{"timestamp": ts, "title": "commented.", "text": "Haha ja"}], f)
            with open(os.path.join(d, "own_words.json"), "w") as f:
                json.dump({hashlib.sha1(f"posts|{ts}|{mine}".encode()).hexdigest()[:16]: 5}, f)
            with mock.patch.dict(os.environ, {"MANNAMINNE_FACEBOOK_ACTIVITY_DIR": act}), \
                    mock.patch.object(m, "_skip_if_unchanged"):
                rows = list(m.discover_facebook())
        got = {r[2]: (r[4], r[6]) for r in rows}
        self.assertEqual({k: v[0] for k, v in got.items()},
                         {"facebook:own_posts:2016-05-28": "facebook-own", "facebook:posts:2016-05-28": "facebook",
                          "facebook:comments:2016-05-28": "facebook-own"})
        self.assertIn(mine, got["facebook:own_posts:2016-05-28"][1])
        self.assertNotIn(mine, got["facebook:posts:2016-05-28"][1])

    def test_discover_facebook_one_source_per_kind_and_day(self):
        # His own posts and comment, copied from the 2026 download's activity files.
        import tempfile
        status = ("Åkte förbi sjön i morse och isen hade börjat lägga sig. Räknar med "
                 "\"skridskoväder\" om en vecka, så länge det håller i sig.")
        with tempfile.TemporaryDirectory() as d:
            act = Path(d, "activity")
            act.mkdir()
            Path(act, "posts.json").write_text(json.dumps([
                {"timestamp": 1464444088, "title": self._moj("Fredrik Bränström updated his status."),
                 "text": self._moj(status)},
                {"timestamp": 1464444999, "title": self._moj("Fredrik Bränström shared a link."),
                 "text": "https://example.org/"}]), encoding="utf-8")
            Path(act, "comments.json").write_text(json.dumps([
                {"timestamp": 1464444088, "title": self._moj("Fredrik Bränström commented on Ada Lund's post."),
                 "text": self._moj("Får jag dela vidare det här?")}]), encoding="utf-8")
            old_fp = m._FINGERPRINT_FILE
            m._FINGERPRINT_FILE = str(Path(d) / "fp.json")
            try:
                with mock.patch.dict(os.environ, {"MANNAMINNE_FACEBOOK_ACTIVITY_DIR": str(act)}):
                    rows = list(m.discover_facebook())
            finally:
                m._FINGERPRINT_FILE = old_fp
                m._PENDING_FINGERPRINTS.pop("facebook", None)
        by_sid = {r[2]: r for r in rows}
        self.assertEqual(set(by_sid), {"facebook:posts:2016-05-28", "facebook:comments:2016-05-28"})
        posts = by_sid["facebook:posts:2016-05-28"]
        self.assertEqual((posts[1], posts[4], posts[7]), ("facebook", "facebook", "2016-05-28"))
        self.assertIn("updated his status.\n" + status[:40], posts[6])
        self.assertIn("https://example.org/", posts[6])
        self.assertIn("Får jag dela vidare", by_sid["facebook:comments:2016-05-28"][6])

    def test_discover_links_one_source_per_link_with_its_text(self):
        # Copied from ~/Projects/lankar/links.jsonl (the 2026-11-08 Zen import), two public GitHub
        # pages, one saved twice; the space and folder names are replaced, since this repository
        # is public.
        import tempfile
        lines = [
            {"id": "13129c3b3d3e", "url": "https://github.com/justLV/onju-voice",
             "title": "onju-voice: A hackable AI home assistant platform",
             "saved_at": "2026-11-08T16:16:00+01:00", "via": "zen-import", "browser": "zen",
             "context": "Zen: SPACE / FOLDER / pinned"},
            {"id": "2506ef54f9f8", "url": "https://github.com/MiguelsPizza/WebMCP?utm_source=tldrwebdev",
             "title": "MiguelsPizza/WebMCP: Bringing the power of MCP to the web",
             "saved_at": "2026-11-08T16:16:00+01:00", "via": "zen-import", "browser": "zen",
             "context": "Zen: SPACE / pinned"},
            {"id": "13129c3b3d3e", "url": "https://github.com/justLV/onju-voice", "title": "",
             "saved_at": "2026-11-09T09:30:00+01:00", "via": "save-key", "browser": "Google Chrome",
             "context": ""},
        ]
        with tempfile.TemporaryDirectory() as d:
            Path(d, "links.jsonl").write_text(
                "\n".join(json.dumps(x) for x in lines) + "\nnot json\n", encoding="utf-8")
            Path(d, "text").mkdir()
            Path(d, "text", "13129c3b3d3e.txt").write_text(
                "Onju Voice is a hackable AI home assistant platform.", encoding="utf-8")
            old_fp = m._FINGERPRINT_FILE
            m._FINGERPRINT_FILE = str(Path(d) / "fp.json")
            try:
                with mock.patch.dict(os.environ, {"MANNAMINNE_LINKS_DIR": d}):
                    rows = list(m.discover_links())
            finally:
                m._FINGERPRINT_FILE = old_fp
                m._PENDING_FINGERPRINTS.pop("link", None)
        by_sid = {}
        for r in rows:
            by_sid.setdefault(r[2], []).append(r)
        self.assertEqual(set(by_sid), {"link:13129c3b3d3e", "link:2506ef54f9f8"})
        onju = by_sid["link:13129c3b3d3e"][0]
        self.assertEqual((onju[1], onju[4]), ("link", "lankar"))
        self.assertEqual((onju[7], onju[8]), ("2026-11-08", "2026-11-09"))   # first save, last save
        self.assertEqual(onju[5], "onju-voice: A hackable AI home assistant platform")  # an empty title keeps the old
        self.assertIn("https://github.com/justLV/onju-voice", onju[6])
        self.assertIn("zen, Google Chrome", onju[6])
        self.assertIn("hackable AI home assistant platform.", onju[6])   # the page text
        self.assertNotIn("\n\n", by_sid["link:2506ef54f9f8"][0][6])      # no text fetched, no body

    def test_discover_ruby_one_source_per_thread_with_both_voices(self):
        # Copied from ~/.claude/logs/ruby_conversations.jsonl (the first line, a backfill whose
        # reply was kept only as a size note, and the 2026-07-03 bedroom test), chosen because
        # this repository is public and these two say nothing private.
        import tempfile
        lines = [
            {"timestamp": "2026-01-16T23:49:06.352245", "thread_id": None, "source": "backfill",
             "user_text": "Okay, so what happens then?...",
             "assistant_text": "Generated response (551 chars, cost $0.000800): 'Now that it’s persisted to disk, the daemon will r...'",
             "assistant_truncated": True, "model": None, "concern_type": None,
             "narration_id": None, "tools_used": False},
            {"timestamp": "2026-07-03T12:13:00.000000Z", "thread_id": "t-bedroom", "source": "direct",
             "user_text": "Hey, Ruby. Can you hear me? This is my bedroom. This is me.",
             "assistant_text": "[calm][warm] I hear you, Fredrik. I am here, in the quiet of your room, listening.",
             "assistant_truncated": False, "model": "gemini-3.5-flash", "concern_type": None,
             "narration_id": None, "tools_used": True},
            {"timestamp": "2026-07-04T00:10:00.000000Z", "thread_id": "t-bedroom", "source": "direct",
             "user_text": "Goodnight.", "assistant_text": "[soft] Goodnight.",
             "assistant_truncated": False, "model": "gemini-3.5-flash", "concern_type": None,
             "narration_id": None, "tools_used": False},
        ]
        with tempfile.TemporaryDirectory() as d:
            log = Path(d, "ruby_conversations.jsonl")
            log.write_text("\n".join(json.dumps(x) for x in lines) + "\nnot json\n", encoding="utf-8")
            old_fp = m._FINGERPRINT_FILE
            m._FINGERPRINT_FILE = str(Path(d) / "fp.json")
            try:
                with mock.patch.dict(os.environ, {"MANNAMINNE_RUBY_LOG": str(log)}):
                    rows = list(m.discover_ruby())
            finally:
                m._FINGERPRINT_FILE = old_fp
                m._PENDING_FINGERPRINTS.pop("ruby", None)
        by_sid = {}
        for r in rows:
            by_sid.setdefault(r[2], []).append(r)
        self.assertEqual(set(by_sid), {"ruby:t-bedroom", "ruby:2026-01-16"})
        thread = by_sid["ruby:t-bedroom"][0]
        self.assertEqual((thread[1], thread[4]), ("ruby", "ruby"))
        self.assertEqual((thread[7], thread[8]), ("2026-07-03", "2026-07-04"))
        self.assertTrue(thread[5].startswith("Hey, Ruby. Can you hear me?"))
        self.assertIn("Fredrik: Hey, Ruby. Can you hear me?", thread[6])
        self.assertIn("Ruby: I hear you, Fredrik.", thread[6])        # the voice tags are not words
        self.assertIn("Ruby: Goodnight.", thread[6])
        backfill = by_sid["ruby:2026-01-16"][0][6]
        self.assertIn("Fredrik: Okay, so what happens then?", backfill)
        self.assertNotIn("Generated response", backfill)               # a size note, not her reply

    def test_discover_said_keeps_his_messages_and_drops_the_turns_that_are_not_his(self):
        import tempfile
        with tempfile.TemporaryDirectory() as live:
            d = Path(live) / "proj-alpha"
            d.mkdir(parents=True)
            def turn(typ, content, **extra):
                o = {"type": typ, "timestamp": "2026-05-01T10:00:00Z",
                     "message": {"role": "user" if typ == "user" else "assistant",
                                 "content": content}}
                o.update(extra)
                return json.dumps(o)
            lines = [
                turn("user", "Build it, the speaker filter"),
                turn("assistant", "Building it now"),
                turn("user", [{"type": "tool_result", "content": "ok"}]),
                turn("user", "<system-reminder>injected</system-reminder>"),
                turn("user", "Another Claude session sent a message: done"),
                turn("user", "summary of earlier work", isCompactSummary=True),
                turn("user", [{"type": "text", "text": "Isn't this too abstract for Jev?"}]),
            ]
            (d / "sid-1.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
            os.environ["MANNAMINNE_SESSION_PATHS"] = live
            # Never the real prompt history: it holds 29,000 of his own lines.
            with mock.patch.dict(os.environ, {"MANNAMINNE_PROMPT_HISTORY": str(Path(live) / "none.jsonl")}):
                rows = list(m.discover_said())
            texts = [r[6] for r in rows]
            self.assertEqual(texts, ["Build it, the speaker filter",
                                     "Isn't this too abstract for Jev?"])
            self.assertEqual({r[1] for r in rows}, {"said"})
            self.assertEqual({r[2] for r in rows}, {"said:sid-1"})
            self.assertEqual([r[3] for r in rows], [0, 1])
            self.assertEqual({r[4] for r in rows}, {"alpha"})
            self.assertEqual(rows[0][5], "Build it, the speaker filter")

    def test_discover_sessions_raises_on_unmounted_volume(self):
        os.environ["MANNAMINNE_SESSION_PATHS"] = "/Volumes/FERMI/claude-sessions-archive"
        with mock.patch.object(m, "_volume_available", return_value=False):
            with self.assertRaises(m.SourceUnavailable):
                list(m.discover_sessions())

    def test_volume_available_for_local_path_is_true(self):
        self.assertTrue(m._volume_available("/Users/x/.claude/projects"))


class IngestPruneSafetyTests(unittest.TestCase):
    def test_unavailable_kind_skipped_and_excluded_from_prune(self):
        recorded = []

        class FakeCopy:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def write_row(self, _r): pass

        class FakeCur:
            rowcount = 0
            def execute(self, sql, params=None): recorded.append((sql, params))
            def executemany(self, sql, rows): recorded.append((sql, list(rows)))
            def fetchall(self): return []
            def copy(self, _sql): return FakeCopy()

        class FakeConn:
            def cursor(self): return FakeCur()
            def commit(self): pass
            def rollback(self): pass

        def raising():
            raise m.SourceUnavailable("test unmount")
            yield  # pragma: no cover — makes this a generator

        def normal():
            yield ("doc:one#0", "doc", "doc:one", 0, "proj", "T", "body", "", "", "hash")

        args = type("A", (), {"sources": ["session", "doc"]})()
        with mock.patch.object(m, "load_conn", return_value=FakeConn()), \
             mock.patch.object(m, "ALL", {"session": raising, "doc": normal}):
            m.cmd_ingest(args)

        deletes = [(s, p) for (s, p) in recorded if isinstance(s, str) and s.startswith("DELETE FROM chunks")]
        self.assertEqual(len(deletes), 1)
        # prune scoped to the COMPLETED kind only — 'session' (unmounted) excluded
        self.assertEqual(deletes[0][1], (["doc"],))


class EmbedEndpointCooldownTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        self._tmp = tempfile.mkdtemp()
        self._old_file = m.Z4_COOLDOWN_FILE
        self._old_cache = m._EMBED_URL_CACHE
        m.Z4_COOLDOWN_FILE = os.path.join(self._tmp, "z4-cooldown")
        m._EMBED_URL_CACHE = None

    def tearDown(self):
        m.Z4_COOLDOWN_FILE = self._old_file
        m._EMBED_URL_CACHE = self._old_cache

    def test_cooldown_set_clear_roundtrip(self):
        self.assertFalse(m._z4_in_cooldown())
        m._z4_set_cooldown()
        self.assertTrue(m._z4_in_cooldown())
        m._z4_clear_cooldown()
        self.assertFalse(m._z4_in_cooldown())

    def test_embed_batch_tries_z4_first_when_not_cooled(self):
        if m.EXPLICIT_EMBED_URL:
            self.skipTest("MANNAMINNE_EMBED_URL set in env")
        m._z4_clear_cooldown()
        calls = []
        with mock.patch.object(m, "_post_embed",
                               side_effect=lambda url, texts, timeout: (calls.append(url), [[0.0]] * len(texts))[1]):
            m._embed_batch(["x"])
        self.assertEqual(calls[0], m.Z4_EMBED_URL)   # Z4 probed first

    def test_embed_batch_skips_z4_when_in_cooldown(self):
        if m.EXPLICIT_EMBED_URL:
            self.skipTest("MANNAMINNE_EMBED_URL set in env")
        m._z4_set_cooldown()
        calls = []
        with mock.patch.object(m, "_post_embed",
                               side_effect=lambda url, texts, timeout: (calls.append(url), [[0.0]] * len(texts))[1]):
            m._embed_batch(["x"])
        self.assertNotIn(m.Z4_EMBED_URL, calls)      # Z4 skipped during cooldown
        self.assertIn(m.DARWIN_EMBED_URL, calls)

    def test_z4_failure_sets_cooldown(self):
        if m.EXPLICIT_EMBED_URL:
            self.skipTest("MANNAMINNE_EMBED_URL set in env")
        m._z4_clear_cooldown()

        def post(url, texts, timeout):
            if url == m.Z4_EMBED_URL:
                raise ConnectionRefusedError("z4 down")
            return [[0.0]] * len(texts)

        with mock.patch.object(m, "_post_embed", side_effect=post):
            m._embed_batch(["x"])                     # Z4 fails → Darwin succeeds
        self.assertTrue(m._z4_in_cooldown())          # failure recorded a cooldown


class SourceFingerprintTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.mkdtemp()
        self._old = m._FINGERPRINT_FILE
        m._FINGERPRINT_FILE = os.path.join(self._tmp, "fp.json")
        m._PENDING_FINGERPRINTS.clear()

    def tearDown(self):
        m._FINGERPRINT_FILE = self._old
        m._PENDING_FINGERPRINTS.clear()

    def _mk(self, name, content="x"):
        p = os.path.join(self._tmp, name)
        with open(p, "w") as fh:
            fh.write(content)
        return p

    def test_fingerprint_changes_on_size(self):
        p = self._mk("a.txt", "hello")
        fp1 = m._fingerprint_paths([p])
        with open(p, "w") as fh:
            fh.write("hello world much longer now")
        self.assertNotEqual(fp1, m._fingerprint_paths([p]))

    def test_skip_raises_only_after_save_when_unchanged(self):
        p = self._mk("b.txt", "data")
        m._skip_if_unchanged("doc", [p])                 # no stored fp → proceeds
        self.assertIn("doc", m._PENDING_FINGERPRINTS)
        m._save_fingerprint("doc", m._PENDING_FINGERPRINTS["doc"])
        with self.assertRaises(m.SourceUnchanged):       # unchanged → skip
            m._skip_if_unchanged("doc", [p])

    def test_skip_proceeds_when_changed(self):
        p = self._mk("c.txt", "v1")
        m._skip_if_unchanged("note", [p])
        m._save_fingerprint("note", m._PENDING_FINGERPRINTS["note"])
        with open(p, "w") as fh:
            fh.write("v2 different length")
        m._skip_if_unchanged("note", [p])                # changed → must NOT raise

    def test_empty_paths_never_skips(self):
        m._save_fingerprint("email", m._fingerprint_paths([]))
        m._skip_if_unchanged("email", [])                # empty inputs must NOT skip

    def test_cmd_ingest_skips_unchanged_kind_and_excludes_from_prune(self):
        recorded = []

        class FakeCopy:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def write_row(self, _r): pass

        class FakeCur:
            rowcount = 0
            def execute(self, sql, params=None): recorded.append((sql, params))
            def executemany(self, sql, rows): recorded.append((sql, list(rows)))
            def fetchall(self): return []
            def copy(self, _sql): return FakeCopy()

        class FakeConn:
            def cursor(self): return FakeCur()
            def commit(self): pass
            def rollback(self): pass

        def unchanged():
            raise m.SourceUnchanged("doc")
            yield  # pragma: no cover

        def normal():
            yield ("x:1", "x", "x:1", 0, "p", "T", "body", "", "", "hh")

        args = type("A", (), {"sources": ["doc", "x"]})()
        with mock.patch.object(m, "load_conn", return_value=FakeConn()), \
             mock.patch.object(m, "ALL", {"doc": unchanged, "x": normal}):
            m.cmd_ingest(args)
        deletes = [(s, p) for (s, p) in recorded if isinstance(s, str) and s.startswith("DELETE FROM chunks")]
        self.assertEqual(len(deletes), 1)
        self.assertEqual(deletes[0][1], (["x"],))        # 'doc' (unchanged) excluded from prune


if __name__ == "__main__":
    unittest.main()


class SimplenoteDateTests(unittest.TestCase):
    """The .txt export is dateless; the JSON sidecar carries creationDate +
    lastModified. These pin the join between them.

    The fixture's SHAPE is copied from the real export — CRLF line endings inside
    the JSON `content` field, and the `Tags:` footer that the .txt writer appends
    and the JSON does not carry. Those two details are the entire reason a naive
    equality join fails, so an invented fixture would have passed while matching
    nothing (see global CLAUDE.md, *a fixture is copied from reality*). The prose
    is substituted; the format is not.
    """

    def _export(self, tmp):
        d = Path(tmp)
        (d / "source").mkdir(parents=True)
        (d / "source" / "notes.json").write_text(json.dumps({
            "activeNotes": [
                {"id": "a1", "content": "Kort anteckning\r\n\r\nEn rad text.",
                 "creationDate": "2012-02-29T01:25:45.000Z",
                 "lastModified": "2019-04-18T09:00:00.000Z"},
                {"id": "b2", "content": "Utan tagg\r\n\r\nAnnan text.",
                 "creationDate": "2020-07-17T08:11:23.340Z",
                 "lastModified": "2020-07-17T08:11:23.340Z"},
            ],
            "trashedNotes": [
                {"id": "t3", "content": "Slängd\r\n\r\nSka inte synas.",
                 "creationDate": "2011-01-01T00:00:00.000Z",
                 "lastModified": "2011-01-01T00:00:00.000Z"},
            ],
        }), encoding="utf-8")
        # The .txt writer uses LF and appends the tag footer.
        (d / "Kort anteckning.txt").write_text(
            "Kort anteckning\n\nEn rad text.\n\nTags: cv\n", encoding="utf-8")
        (d / "Utan tagg.txt").write_text(
            "Utan tagg\n\nAnnan text.\n", encoding="utf-8")
        return d

    def test_dates_join_across_the_tags_footer_and_crlf(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = self._export(tmp)
            dates = m._simplenote_dates(d)
            tagged = m._note_norm(m._NOTE_TAGS_FOOTER.sub(
                "", (d / "Kort anteckning.txt").read_text(encoding="utf-8")))
            self.assertEqual(dates[tagged], ("2012-02-29", "2019-04-18"))
            plain = m._note_norm((d / "Utan tagg.txt").read_text(encoding="utf-8"))
            self.assertEqual(dates[plain], ("2020-07-17", "2020-07-17"))

    def test_trashed_notes_are_not_indexed(self):
        with tempfile.TemporaryDirectory() as tmp:
            dates = m._simplenote_dates(self._export(tmp))
            self.assertNotIn(m._note_norm("Slängd\n\nSka inte synas."), dates)

    def test_duplicate_content_resolves_to_the_oldest_deterministically(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / "source").mkdir(parents=True)
            (d / "source" / "notes.json").write_text(json.dumps({"activeNotes": [
                {"id": "y", "content": "Samma", "creationDate": "2021-05-05T00:00:00.000Z",
                 "lastModified": "2021-05-05T00:00:00.000Z"},
                {"id": "x", "content": "Samma", "creationDate": "2014-01-02T00:00:00.000Z",
                 "lastModified": "2014-01-02T00:00:00.000Z"},
            ]}), encoding="utf-8")
            self.assertEqual(m._simplenote_dates(d)[m._note_norm("Samma")][0], "2014-01-02")

    def test_missing_json_costs_the_dates_not_the_notes(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(m._simplenote_dates(Path(tmp)), {})

    def test_real_export_joins_for_essentially_every_note(self):
        """The corpus assertion. A fixture pins the shape; only the real export
        pins reality — this is the check that would have caught a pattern that
        matched the fixture and nothing else."""
        d = Path(m.HOME) / ".claude/archives/simplenote-notes"
        files = sorted(d.glob("*.txt"))
        if not files or not (d / "source" / "notes.json").exists():
            self.skipTest("simplenote export not present on this machine")
        dates = m._simplenote_dates(d)
        dated = sum(
            1 for f in files
            if dates.get(m._note_norm(m._NOTE_TAGS_FOOTER.sub(
                "", f.read_text(encoding="utf-8", errors="replace"))))
        )
        self.assertGreaterEqual(dated / len(files), 0.99, f"only {dated}/{len(files)} joined")


class PartialKindPruneSafetyTests(unittest.TestCase):
    """The live-Gmail half made `email` a kind that can legitimately re-emit only
    PART of itself in a run: the 4.7 GB archives are skipped when unchanged, while
    the live half still runs. Without an exclusion the orphan-prune would read the
    un-emitted archive chunks as deleted and drop 658k of them."""

    def _run_ingest_recording_deletes(self, discoverers, kinds):
        recorded = []

        class FakeCopy:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def write_row(self, _r): pass

        class FakeCur:
            rowcount = 0
            def execute(self, sql, params=None): recorded.append((sql, params))
            def executemany(self, sql, rows): recorded.append((sql, list(rows)))
            def fetchall(self): return []
            def copy(self, _sql): return FakeCopy()

        class FakeConn:
            def cursor(self): return FakeCur()
            def commit(self): pass
            def rollback(self): pass

        args = type("A", (), {"sources": kinds})()
        with mock.patch.object(m, "load_conn", return_value=FakeConn()), \
             mock.patch.object(m, "ALL", discoverers):
            m.cmd_ingest(args)
        return [(s, p) for (s, p) in recorded
                if isinstance(s, str) and s.startswith("DELETE FROM chunks")]

    def setUp(self):
        self._saved = set(m._PARTIAL_KINDS)
        m._PARTIAL_KINDS.clear()

    def tearDown(self):
        m._PARTIAL_KINDS.clear()
        m._PARTIAL_KINDS.update(self._saved)

    def test_partial_kind_is_excluded_from_the_prune(self):
        def partial_email():
            m._PARTIAL_KINDS.add("email")
            yield ("email:new#0", "email", "email:new", 0, "gmail", "S", "b", "2026-08-13", "2026-08-13", "hh")

        def whole_doc():
            yield ("doc:one#0", "doc", "doc:one", 0, "proj", "T", "body", "", "", "hash")

        deletes = self._run_ingest_recording_deletes(
            {"email": partial_email, "doc": whole_doc}, ["email", "doc"])
        self.assertEqual(len(deletes), 1)
        self.assertEqual(deletes[0][1], (["doc"],), "email ran partially and must not be pruned")

    def test_email_is_never_pruned_even_with_the_archive_unplugged(self):
        # FERMI unmounted: the archive path is missing, the fingerprint differs,
        # so the archive branch runs and reads nothing. The 140 000 archived
        # messages must not then be pruned as orphans.
        with mock.patch.object(m, "MBOX_SOURCES", [("gone", "/Volumes/NOT-MOUNTED/x.mbox")]), \
             mock.patch.object(m, "GMAIL_LIVE", False), \
             mock.patch.object(m, "_skip_if_unchanged", lambda kind, paths: None):
            list(m.discover_email())
        self.assertIn("email", m._PARTIAL_KINDS)

    def test_a_whole_kind_is_still_pruned(self):
        def whole_email():
            yield ("email:new#0", "email", "email:new", 0, "gmail", "S", "b", "2026-08-13", "2026-08-13", "hh")

        deletes = self._run_ingest_recording_deletes({"email": whole_email}, ["email"])
        self.assertEqual(deletes[0][1], (["email"],))


class GmailLiveTests(unittest.TestCase):
    def test_watermark_advances_only_over_messages_that_came_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = os.path.join(tmp, "gmail_state.json")
            fetched = {"a": (b"From: x\r\nSubject: A\r\n\r\nbody", 1_700_000_000_000),
                       "b": None}  # b fails to read
            with mock.patch.object(m, "_GMAIL_STATE", state), \
                 mock.patch.object(m, "_gmail_list_ids", return_value=["a", "b"]), \
                 mock.patch.object(m, "_gmail_fetch_raw", side_effect=lambda i: fetched[i]):
                list(m._gmail_live_messages())
            saved = json.load(open(state))
            self.assertEqual(saved["watermark_ms"], 1_700_000_000_000)
            self.assertEqual(saved["retry_ids"], ["b"], "a failed id must be retried, not silently dropped")

    def test_mbox_and_live_share_one_id_so_a_duplicate_upserts_onto_itself(self):
        raw = (b"Message-ID: <abc@example.com>\r\nSubject: Hej\r\n"
               b"From: a@b.se\r\nDate: Tue, 12 Aug 2026 10:00:00 +0200\r\n\r\nkropp")
        from_mbox = list(m._email_rows(b"From x\n" + raw, set()))
        from_live = list(m._email_rows(raw, set(), fallback_epoch_ms=1_760_000_000_000))
        self.assertTrue(from_mbox and from_live)
        self.assertEqual(from_mbox[0][0], from_live[0][0])
        self.assertEqual(from_mbox[0][7], "2026-08-12")

    def test_internaldate_fills_in_for_a_malformed_date_header(self):
        raw = b"Message-ID: <z@x>\r\nSubject: Trasig\r\nDate: not-a-date\r\n\r\nkropp"
        ms = 1_723_500_000_000
        rows = list(m._email_rows(raw, set(), fallback_epoch_ms=ms))
        # Expected value COMPUTED from the input, not typed from memory: my first
        # pass asserted 2024-08-13 by eyeballing the epoch and was off by a day.
        self.assertEqual(rows[0][7], time.strftime("%Y-%m-%d", time.gmtime(ms / 1000)))
        self.assertEqual(rows[0][7], "2024-08-12")


class MalformedHeaderTests(unittest.TestCase):
    """A single malformed header aborted the 2026-08-13 Gmail backfill at 21%
    (26 000 of 123 338) with "address parts cannot contain CR or LF". The
    generator died and every remaining message went unfetched.

    The fixture below carries the REAL failure shape — a raw CR/LF folded into an
    address header, which `policy=default` only rejects when the header is
    stringified, not when the message is parsed. An invented "weird header" would
    not reproduce it, because the exception comes from address parsing
    specifically."""

    RAW = (b"Message-ID: <ok@example.com>\r\n"
           b"Subject: Fungerar\r\n"
           b"From: \"Broken\r\n Name\" <a@b.se>, <c@\r\nd.se>\r\n"
           b"To: x@y.se\r\n"
           b"Date: Tue, 12 Aug 2026 10:00:00 +0200\r\n\r\nkropp")

    def test_a_malformed_address_header_does_not_kill_the_message(self):
        rows = list(m._email_rows(self.RAW, set()))
        self.assertTrue(rows, "the message must still be indexed")
        self.assertEqual(rows[0][5], "Fungerar", "the good headers still land")

    def test_internaldate_still_dates_it_when_the_headers_are_mangled(self):
        # A raw CR/LF can break the header BOUNDARIES, so Date: may be
        # unrecoverable no matter how defensively it is read. That is exactly why
        # the live path passes Gmail's own internalDate as a fallback — assert the
        # guarantee the fix actually makes, not a date this hand-built fixture
        # happens to preserve.
        ms = 1_723_500_000_000
        rows = list(m._email_rows(self.RAW, set(), fallback_epoch_ms=ms))
        self.assertEqual(rows[0][7], time.strftime("%Y-%m-%d", time.gmtime(ms / 1000)))

    def test_the_message_is_keyed_and_deduped_normally(self):
        seen = set()
        first = list(m._email_rows(self.RAW, seen))
        second = list(m._email_rows(self.RAW, seen))
        self.assertTrue(first)
        self.assertEqual(second, [], "same Message-ID must dedup on the second pass")


class SwedishTokenisationTests(unittest.TestCase):
    """`_TERM_RE` was `[a-z0-9]+`, which silently shredded every Swedish word
    containing å/ä/ö into fragments that match nothing. Roughly half the corpus is
    Swedish, so soft-term search was blind to a large slice of it."""

    def test_swedish_words_survive_tokenisation(self):
        self.assertEqual(m._query_terms("smörgåsbord"), ["smörgåsbord"])
        self.assertEqual(m._query_terms("hälsa"), ["hälsa"])
        self.assertEqual(m._query_terms("återbetalning"), ["återbetalning"])

    def test_snake_case_still_splits_for_code_search(self):
        self.assertEqual(m._query_terms("snake_case_name"), ["snake", "case", "name"])

    def test_swedish_function_words_are_dropped_from_soft_terms(self):
        # `och` alone matched 227 247 chunks and cost 29 s before this list existed.
        terms = m._soft_terms("varför är det så att systemet inte kan hantera detta")
        for filler in ("varför", "är", "det", "så", "att", "inte", "kan"):
            self.assertNotIn(filler, terms)
        self.assertIn("systemet", terms)


class SoftTermCandidateCapTests(unittest.TestCase):
    def test_the_cap_is_applied_inside_the_ranking_subquery(self):
        """Ranking must happen over a BOUNDED candidate set. Without the cap,
        `ORDER BY ts_rank(...)` computes a rank for every match and sorts them all
        — 18.74 s for one common term, against 0.69 s bounded."""
        captured = []

        class Cur:
            def execute(self, sql, params=None): captured.append((sql, params))
            def fetchall(self): return []

        m._keyword_results(Cur(), "systemet", "", [])
        soft = [s for s, _ in captured if "candidates" in s]
        self.assertTrue(soft, "the soft-term query must rank a bounded subquery")
        self.assertIn("LIMIT", soft[0])
        self.assertTrue(any(m.SEARCH_SOFT_CANDIDATE_CAP in (p or []) for _, p in captured))


class SearchAgainstTheRealIndexTests(unittest.TestCase):
    """The corpus assertion the search path never had.

    Both 2026-08-16 bugs were invisible to unit tests by construction: the
    tokeniser bug needed non-ASCII CONTENT, and the ranking bug needed SCALE. Every
    existing test used English fixtures against synthetic data, so `[a-z0-9]+`
    passed all of them while shredding half the real corpus, and `ORDER BY ts_rank`
    over every match looked instant on a handful of rows.

    Skips when the live index is unreachable, so it never blocks an offline run."""

    def _conn(self):
        try:
            return m.load_conn()
        except Exception:
            self.skipTest("live index unreachable")

    def test_a_swedish_domain_term_actually_matches(self):
        cur = self._conn().cursor()
        res = m._keyword_results(cur, "förändring", "", [])
        self.assertGreater(len(res), 0,
                           "a common Swedish word must match; it returned nothing while "
                           "the tokeniser was shredding it into 'f' + 'r' + 'ndring'")

    def test_a_long_swedish_query_stays_under_the_latency_ceiling(self):
        import time
        cur = self._conn().cursor()
        q = "varför är det så att kanske systemet inte kan hantera detta"
        started = time.time()
        m._keyword_results(cur, q, "", [])
        elapsed = time.time() - started
        # Measured 48–58 s before the candidate cap, 1.65 s after. The ceiling is
        # deliberately loose: it exists to catch a return to full-match ranking,
        # not to police normal variance.
        self.assertLess(elapsed, 10.0,
                        f"long-query keyword pass took {elapsed:.1f}s — the soft-term "
                        "candidate cap has probably regressed")


class GwsResolutionTests(unittest.TestCase):
    """`gws` is a mise shim, so it exists only on an interactive PATH.

    Under launchd the nightly ingest got a minimal PATH and every live-Gmail sync
    died with ENOENT — logged, exit 0, archives preserved, and therefore silent:
    no new mail was indexed between the 2026-08-13 backfill and 2026-08-19 while
    the job reported success. These pin the resolution order.
    """

    def test_explicit_env_var_wins(self):
        with mock.patch.dict(os.environ, {"MANNAMINNE_GWS_BIN": "/custom/gws"}):
            self.assertEqual(m._gws_bin(), "/custom/gws")

    def test_falls_back_to_the_mise_shim_when_path_is_bare(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MANNAMINNE_GWS_BIN", None)
            with mock.patch.object(m.shutil, "which", return_value=None), \
                 mock.patch.object(m.os.path, "isfile",
                                   side_effect=lambda p: p == m._GWS_FALLBACKS[0]), \
                 mock.patch.object(m.os, "access", return_value=True):
                self.assertEqual(m._gws_bin(), m._GWS_FALLBACKS[0])

    def test_never_raises_when_nothing_is_found(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MANNAMINNE_GWS_BIN", None)
            with mock.patch.object(m.shutil, "which", return_value=None), \
                 mock.patch.object(m.os.path, "isfile", return_value=False):
                self.assertEqual(m._gws_bin(), "gws")


class SoftPrefixTests(unittest.TestCase):
    """Swedish compounds, so the terms here are Swedish on purpose.

    The 2026-08-16 tokeniser bug survived 41 tests because every fixture was
    English; a rule about Swedish morphology tested in English would repeat that
    exact mistake one level up.
    """

    def test_long_terms_are_prefix_expanded(self):
        self.assertEqual(m._soft_tsquery("möte"), "möte:*")
        self.assertEqual(m._soft_tsquery("bostad"), "bostad:*")
        self.assertEqual(m._soft_tsquery("förändring"), "förändring:*")

    def test_short_terms_stay_exact_because_short_prefixes_explode(self):
        # `bil:*` would drag in bilaga, bild, billig, bilder.
        self.assertEqual(m._soft_tsquery("bil"), "bil")
        self.assertEqual(m._soft_tsquery("ab"), "ab")

    def test_kill_switch_restores_exact_matching(self):
        with mock.patch.object(m, "SOFT_PREFIX", False):
            self.assertEqual(m._soft_tsquery("möte"), "möte")


class PrefixRecallAgainstTheRealIndexTests(unittest.TestCase):
    """Set membership, so this holds regardless of how loaded the box is.

    Measured: möte 4 127 → 8 506 (2026-10-11), bostad 1 173 → 6 778 (2026-08-16). The assertion is
    only that prefix is a strict superset, which is the property the ranking relies
    on — a prefix query can never lose a hit its exact form would have found."""

    def test_prefix_is_a_superset_of_the_exact_term(self):
        try:
            cur = m.load_conn().cursor()
        except Exception:
            self.skipTest("live index unreachable")
        cur.execute("SET statement_timeout='60s'")
        for term in ("möte", "bostad"):
            try:
                cur.execute("SELECT count(*) FROM chunks WHERE tsv @@ to_tsquery('simple',%s)", [term])
                exact = cur.fetchone()[0]
                cur.execute("SELECT count(*) FROM chunks WHERE tsv @@ to_tsquery('simple',%s)", [term + ":*"])
                prefix = cur.fetchone()[0]
            except Exception:
                self.skipTest("index busy (a nightly ingest holds it)")
            self.assertGreaterEqual(prefix, exact,
                                    f"{term}:* returned fewer than {term} — prefix must be a superset")


class EmailSubjectRuleTests(unittest.TestCase):
    """A `subject:` line overrides the sender domain's class: machine mail sent
    from a domain whose human mail is kept."""

    # Lines in the format of ~/.config/mannaminne/email_classes.txt.
    CONFIG = (
        "# kommentar\n"
        "telemetry papertrailapp.com\n"
        "keep example.org\n"
        "telemetry subject:A User Error Has Occurred\n"
        "keep linkedin.com subject:InMail\n"
    )

    def _rules(self, text):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "email_classes.txt"
            p.write_text(text, encoding="utf-8")
            with mock.patch.object(m, "EMAIL_CLASS_CONFIG", str(p)):
                return m._load_email_rules()

    def test_subject_lines_are_not_read_as_domains(self):
        domains, subjects = self._rules(self.CONFIG)
        self.assertEqual(domains, {"papertrailapp.com": "telemetry", "example.org": "keep"})
        self.assertEqual(subjects, [("a user error has occurred", "telemetry", None),
                                    ("inmail", "keep", "linkedin.com")])

    def test_a_subject_rule_can_name_its_sender(self):
        """`keep linkedin.com subject:InMail` keeps the messages people sent through a
        sender whose other mail is skipped, and touches no other sender's mail."""
        domains, subjects = self._rules("reading linkedin.com\nkeep linkedin.com subject:InMail\n")
        self.assertEqual(domains, {"linkedin.com": "reading"})
        self.assertEqual(subjects, [("inmail", "keep", "linkedin.com")])

    def test_missing_config_classifies_nothing(self):
        with mock.patch.object(m, "EMAIL_CLASS_CONFIG", "/nonexistent/email_classes.txt"):
            self.assertEqual(m._load_email_rules(), ({}, []))

    def test_live_subject_rules_outrank_the_domain_class(self):
        """Against the real index: every subject rule in the real config matches
        mail, and none of that mail is left on its domain's class."""
        _domains, subjects = m._load_email_rules()
        if not subjects:
            self.skipTest("no subject rules configured")
        try:
            conn = m.load_conn()
            cur = conn.cursor()
            cur.execute("SET statement_timeout='60s'")
            domains, _ = m._load_email_rules()
            own = [d for d, c in domains.items()]
            for needle, cls, sender in subjects:
                cur.execute(f"""SELECT count(*), count(*) FILTER (WHERE e.class = %(cls)s)
                                FROM chunks c JOIN email_class e ON e.mid = c.source_id
                                WHERE c.source_kind='email' AND c.chunk_idx=0
                                  AND {m.SUBJECT_RULE_SQL} AND {m.SUBJECT_SENDER_SQL}""",
                            {"cls": cls, "needle": needle, "sender": sender})
                total, classed = cur.fetchone()
                self.assertGreater(total, 0, f"subject rule {needle!r} matches no mail")
                self.assertEqual(classed, total, f"{total - classed} mail(s) matching {needle!r} are not {cls}")
                if sender:
                    continue   # a rule naming its sender is about that sender's mail, replies included
                # A reply to machine mail is a person writing: it stays on its domain's class.
                cur.execute("""SELECT count(*) FROM chunks c JOIN email_class e ON e.mid = c.source_id
                               WHERE c.source_kind='email' AND c.chunk_idx=0
                                 AND lower(c.title) LIKE %(reply)s AND e.class = %(cls)s
                                 AND NOT (e.domain = ANY(%(same)s))""",
                            {"reply": "re: %" + needle + "%", "cls": cls,
                             "same": [d for d in own if domains[d] == cls]})
                self.assertEqual(cur.fetchone()[0], 0, f"replies to {needle!r} were classed {cls}")
        except m_psycopg_errors() as e:
            self.skipTest(f"index unreachable or busy: {e}")


class EmailDomainRuleConflictTests(unittest.TestCase):
    """Two sender rules can cover the same mail: `reading m.mail.coursera.org` and
    `keep coursera.org`. The more specific one wins, whatever their order in the file."""

    RULES = {"m.mail.coursera.org": "reading", "coursera.org": "keep", "gmail.com": "keep"}

    def test_the_more_specific_rule_wins(self):
        self.assertEqual(m._winning_rule("m.mail.coursera.org", self.RULES), ("m.mail.coursera.org", "reading"))
        self.assertEqual(m._winning_rule("news.coursera.org", self.RULES), ("coursera.org", "keep"))
        self.assertEqual(m._winning_rule("coursera.org", self.RULES), ("coursera.org", "keep"))

    def test_a_rule_matches_whole_domain_parts_only(self):
        self.assertIsNone(m._winning_rule("notcoursera.org", self.RULES))
        self.assertIsNone(m._winning_rule("coursera.org.example.com", self.RULES))
        self.assertIsNone(m._winning_rule(None, self.RULES))

    def test_live_every_ruled_sender_carries_its_most_specific_rules_class(self):
        """Against the real index: the class table is where the rules leave it, so
        running the rules again would change nothing (no two rules rewriting each other)."""
        domains, _ = m._load_email_rules()
        if not domains:
            self.skipTest("no sender rules configured")
        try:
            conn = m.load_conn()
            cur = conn.cursor()
            cur.execute("SET statement_timeout='60s'")
            cur.execute("""SELECT e.domain, e.class, count(*) FROM email_class e
                           WHERE e.domain IS NOT NULL AND e.set_by IS DISTINCT FROM 'subject' GROUP BY 1, 2""")
            rows = cur.fetchall()
            cur.execute("SELECT DISTINCT e.class FROM email_class e")
            conn.rollback()
        except m_psycopg_errors() as e:
            self.skipTest(f"index unreachable or busy: {e}")
        _, subjects = m._load_email_rules()
        subject_classes = {cls for _, cls, _ in subjects}
        wrong = []
        for domain, cls, n in rows:
            won = m._winning_rule(domain, domains)
            # mail a subject rule took may carry that rule's class whatever its sender says
            if won and cls != won[1] and cls not in subject_classes:
                wrong.append((domain, cls, won, n))
        self.assertEqual(wrong, [], f"{len(wrong)} sender(s) not on their most specific rule's class")


class EvalFileLocationTests(unittest.TestCase):
    """Query sets written against one person's corpus are that person's data, so
    they live outside the repository. The repository carries one invented example."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.private = Path(self.tmp.name)
        patcher = mock.patch.dict(os.environ, {"MANNAMINNE_EVAL_DIR": self.tmp.name})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_private_set_is_the_default_when_it_exists(self):
        (self.private / "golden_queries.json").write_text("[]", encoding="utf-8")
        self.assertEqual(m._eval_file(None), self.private / "golden_queries.json")

    def test_without_a_private_set_the_repository_example_is_used(self):
        got = m._eval_file(None)
        self.assertEqual(got.name, "example_queries.json")
        self.assertTrue(got.is_file(), "the example the repository promises must exist")
        cases = json.loads(got.read_text(encoding="utf-8"))
        self.assertTrue(cases and all("query" in c and m._case_expectations(c) for c in cases))

    def test_a_bare_name_is_looked_up_in_the_private_directory(self):
        (self.private / "golden_queries_sv.json").write_text("[]", encoding="utf-8")
        self.assertEqual(m._eval_file("golden_queries_sv.json"), self.private / "golden_queries_sv.json")

    def test_an_existing_path_is_used_as_given(self):
        other = self.private / "elsewhere.json"
        other.write_text("[]", encoding="utf-8")
        self.assertEqual(m._eval_file(str(other)), other)

    def test_a_name_that_is_nowhere_says_where_it_looked(self):
        with self.assertRaises(SystemExit) as caught:
            m._eval_file("no_such_set.json")
        self.assertIn(self.tmp.name, str(caught.exception))

    def test_the_repository_holds_no_query_set_but_the_example(self):
        repo_eval = Path(m.__file__).resolve().parents[1] / "eval"
        self.assertEqual(sorted(p.name for p in repo_eval.glob("*.json")), ["example_queries.json"])


def m_psycopg_errors():
    import psycopg
    return (psycopg.OperationalError, psycopg.errors.QueryCanceled, FileNotFoundError)


class WaitingCountTests(unittest.TestCase):
    """`stats --waiting` is the queue embed works from: skipped mail is not in it."""

    def test_live_the_queue_leaves_out_skipped_mail(self):
        try:
            conn = m.load_conn()
            cur = conn.cursor()
            cur.execute("SET statement_timeout='60s'")
            waiting = m.waiting_count(cur)
            cur.execute("SELECT count(*) FROM chunks WHERE embedding IS NULL")
            raw = cur.fetchone()[0]
            cur.execute(f"""SELECT count(*) FROM chunks c JOIN email_class e ON e.mid = c.source_id
                            WHERE c.embedding IS NULL AND e.class = ANY(%s)""",
                        (list(m.EMBED_SKIP_CLASSES),))
            skipped = cur.fetchone()[0]
        except m_psycopg_errors() as e:
            self.skipTest(f"index unreachable or busy: {e}")
        self.assertEqual(waiting, raw - skipped)
