"""The word index on this machine: every match ranked, repaired by comparison, and silent about nothing.

Run: cd py && .venv/bin/python -m unittest tests.test_word_index -v
"""
import contextlib
import io
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import mannaminne as m  # noqa: E402
import word_index as wi  # noqa: E402


class FakePostgres:
    """Answers the two queries `sync` sends, from a dict of rows; a cursor that is asked anything else fails."""

    def __init__(self, rows):
        self.rows = {r[0]: r for r in rows}   # id, kind, project, title, created, updated, key, text
        self.read = 0

    def cursor(self, name=None):
        return FakeCursor(self)

    def rollback(self):
        pass


class FakeCursor:
    itersize = 0

    def __init__(self, pg):
        self.pg, self.out = pg, []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params):
        kept = [r for r in self.pg.rows.values() if r[1] not in params[0]]
        if "id = ANY" in sql:
            wanted = set(params[1])
            self.out = [r for r in kept if r[0] in wanted]
            self.pg.read += len(self.out)
        else:
            assert sql.startswith("SELECT id, md5("), sql
            self.out = [(r[0], r[6]) for r in kept]

    def fetchmany(self, n):
        out, self.out = self.out[:n], self.out[n:]
        return out

    def fetchall(self):
        out, self.out = self.out, []
        return out


def row(rid, text, kind="doc", project="p", title="", key=None):
    return (rid, kind, project, title, "2026-12-12", "2026-12-12", key or f"{title}|{text}", text)


class WordIndex(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name) / "words.db"

    def tearDown(self):
        self.dir.cleanup()

    def ids(self, terms, every=False, **kw):
        return [r[0] for r in wi.search(terms, every, kw.pop("limit", 50), path=self.path, **kw)]

    def test_every_match_is_ranked_and_the_rare_word_wins(self):
        # 6,000 notes hold the common word: the Postgres path looked at 5,000 of a word's matches and stopped.
        rows = [row(f"doc:{i}", "protokoll från mötet " + "fyllnad " * 8) for i in range(6000)]
        rows.append(row("doc:last", "protokoll om slussen"))
        wi.sync(FakePostgres(rows), self.path)
        self.assertEqual(self.ids(["protokoll", "slussen"], limit=1), ["doc:last"])
        self.assertEqual(len(self.ids(["protokoll"], limit=10000)), 6001)

    def test_swedish_words_are_found_by_how_they_begin(self):
        wi.sync(FakePostgres([row("a", "mötesprotokollet låg kvar"), row("b", "hål i taket"), row("c", "häl och tå")]), self.path)
        self.assertEqual(self.ids(["mötes"], prefix_from=4), ["a"])
        self.assertEqual(self.ids(["mötes"]), [])
        self.assertEqual(self.ids(["hål"]), ["b"])    # å and ä are different letters, never folded together

    def test_all_words_and_the_scope(self):
        wi.sync(FakePostgres([row("a", "röd cykel"), row("b", "röd bil", kind="session"), row("c", "blå cykel", project="q")]), self.path)
        self.assertEqual(self.ids(["röd", "cykel"], every=True), ["a"])
        self.assertEqual(self.ids(["röd"], exclude=["session"]), ["a"])
        self.assertEqual(self.ids(["cykel"], projects=["q"]), ["c"])
        self.assertEqual(self.ids(["röd"], scope=["session"]), ["b"])

    def test_sync_repairs_the_difference_and_reads_nothing_else(self):
        pg = FakePostgres([row("a", "första"), row("b", "andra"), row("c", "tredje")])
        wi.sync(pg, self.path)
        self.assertEqual(pg.read, 3)
        pg.rows["a"] = row("a", "omskriven")
        del pg.rows["b"]
        pg.rows["d"] = row("d", "fjärde")
        pg.read = 0
        self.assertEqual({k: v for k, v in wi.sync(pg, self.path).items() if k != "seconds"},
                         {"rows": 3, "removed_or_changed": 2, "added": 2})
        self.assertEqual(pg.read, 2)
        self.assertEqual((self.ids(["första"]), self.ids(["andra"]), self.ids(["omskriven"]), self.ids(["fjärde"])),
                         ([], [], ["a"], ["d"]))

    def test_mail_is_never_copied_and_a_search_that_covers_it_goes_to_postgres(self):
        wi.sync(FakePostgres([row("m", "hemligt brev", kind="email"), row("a", "öppet brev")]), self.path)
        self.assertEqual(self.ids(["brev"]), ["a"])
        self.assertFalse(wi.covers(["email"], None))
        self.assertFalse(wi.covers(None, None))
        self.assertTrue(wi.covers(None, ("email", "said")))
        self.assertTrue(wi.covers(["doc"], None))

    def test_an_empty_answer_from_postgres_never_empties_the_copy(self):
        wi.sync(FakePostgres([row("a", "kvar")]), self.path)
        with self.assertRaises(RuntimeError):
            wi.sync(FakePostgres([]), self.path)
        self.assertEqual(self.ids(["kvar"]), ["a"])

    def test_behind_for_hours_means_postgres_and_it_is_said(self):
        pg = FakePostgres([row("a", "ett")])
        self.assertIn("not built", wi.why_not(self.path))
        wi.sync(pg, self.path)
        self.assertIsNone(wi.why_not(self.path))
        wi.mark_behind(self.path)
        self.assertIsNone(wi.why_not(self.path), "an ingest under way does not turn it off")
        self.assertIn("behind", wi.why_not(self.path, now=time.time() + wi.BEHIND_MAX + 60))
        wi.sync(pg, self.path)
        self.assertIsNone(wi.why_not(self.path, now=time.time() + wi.BEHIND_MAX + 60), "a repaired copy is not behind")
        err = io.StringIO()
        with mock.patch.object(wi, "why_not", return_value="behind for 4.0 hours"), contextlib.redirect_stderr(err):
            self.assertEqual(m._local_word_rows("ett", [(["doc"], None, None)]), [None])
        self.assertIn("Postgres answers", err.getvalue())

    def test_a_copy_of_an_older_form_is_rebuilt_never_read(self):
        wi.sync(FakePostgres([row("a", "ett")]), self.path)
        db = sqlite3.connect(self.path)
        db.execute("UPDATE meta SET v='1' WHERE k='form'")
        db.commit()
        db.close()
        self.assertIn("older form", wi.why_not(self.path))
        self.assertEqual(wi.sync(FakePostgres([row("a", "ett")]), self.path)["added"], 1)
        self.assertIsNone(wi.why_not(self.path))

    def test_the_search_merges_both_lists(self):
        wi.sync(FakePostgres([row("a", "kylskåp och frys"), row("b", "kylskåpet läcker"), row("c", "frys")]), self.path)
        results = {}
        with mock.patch.object(wi, "PATH", self.path):
            m._merge_word_rows(results, m._local_word_rows("kylskåp frys", [(["doc"], None, None)])[0])
        self.assertEqual(set(results), {"a", "b", "c"})
        best = max(results, key=lambda i: results[i]["kw_rrf"])
        self.assertEqual(best, "a")
        self.assertIsNone(results["a"]["r"][4], "the passage is fetched afterwards, for the hits that are shown")

    def test_several_scopes_in_one_pass_give_what_each_gives_alone(self):
        rows = [row(f"doc:{i}", f"protokoll {i} " + "fyllnad " * (i % 9)) for i in range(400)]
        rows += [row(f"s:{i}", f"protokoll {i} " + "ord " * (i % 7), kind="session", project="q") for i in range(400)]
        rows += [row("r:1", "protokoll " + "lång utfyllnad " * 60, kind="ruby")]          # the worst match of all
        wi.sync(FakePostgres(rows), self.path)
        sets = [(None, None, ["session"]), (["doc"], None, None), (None, ["q"], None), (["ruby"], None, None)]
        for one_pass in (3000, 100):        # 100: the single Ruby row lies outside the pass and is asked for alone
            with mock.patch.object(wi, "ONE_PASS", one_pass):
                many = wi.search_many(["protokoll"], False, 50, sets, path=self.path)
            for (scope, projects, exclude), got in zip(sets, many):
                alone = wi.search(["protokoll"], False, 50, scope, projects, exclude, path=self.path)
                self.assertEqual({r[0] for r in got} if len(got) < 50 else len(got), {r[0] for r in alone} if len(alone) < 50 else 50)
            self.assertEqual([r[0] for r in many[3]], ["r:1"])

    def test_the_word_search_stops_at_its_deadline(self):
        wi.sync(FakePostgres([row(f"doc:{i}", "protokoll från mötet") for i in range(5000)]), self.path)
        with self.assertRaises(sqlite3.OperationalError), mock.patch.object(wi, "_hold_to", lambda db, d: db.set_progress_handler(lambda: time.monotonic() > d, 100)):
            wi.search(["protokoll"], False, 50, path=self.path, deadline=time.monotonic() - 1)
        err = io.StringIO()
        with mock.patch.object(wi, "why_not", return_value=None), contextlib.redirect_stderr(err), \
                mock.patch.object(wi, "search_many", side_effect=sqlite3.OperationalError("interrupted")):
            self.assertEqual(m._local_word_rows("ett", [(["doc"], None, None)], deadline=1.0), [([], [])])
        self.assertIn("out of time", err.getvalue())

    def test_the_live_copy_finds_what_the_corpus_holds(self):
        """Against the real index, where there is one: Swedish and English, and fast."""
        live = Path.home() / ".local/share/mannaminne/words.db"      # read only: the tests' own index lies elsewhere
        if wi.why_not(live) is not None:
            self.skipTest("no usable index on this machine")
        for terms in (["deliberus", "argument"], ["hyra", "kontrakt"]):
            started = time.time()
            self.assertGreater(len(wi.search(terms, True, 20, path=live)), 0, terms)
            self.assertLess(time.time() - started, 3.0)


class SeveralScopesAtOnce(unittest.TestCase):
    """`--also`: what the searches share is done once, and what waits for another machine does not wait in line."""

    def run_many(self, sets, embed=0.0, words=0.0, sql=0.0, **kw):
        log = []

        class Cur:
            def execute(self, statement, params=None):
                self.vector = "ORDER BY embedding" in statement
                if self.vector:
                    time.sleep(sql)
                    log.append("vector")

            def fetchall(self):
                return [("doc:x#0", "doc", "p", "T", None, "", 0.9, "")] if self.vector else []

        class Conn:
            def __init__(self, within=None): pass
            def cursor(self): return Cur()
            def close(self): pass

        def vector(texts, for_query=False, within=None):
            log.append("embed")
            time.sleep(embed)
            return [[0.0] * m.EMBED_DIM]

        def rows(q, asked, deadline=None):
            log.append("words")
            time.sleep(words)
            return [([], [("doc:y#0", "doc", "p", "Y", "", "")]) for _ in asked]
        with mock.patch.object(m, "load_conn", Conn), mock.patch.object(m, "_embed_batch", vector), \
                mock.patch.object(m, "_local_word_rows", rows):
            started = time.monotonic()
            out = m.search_many("en fråga", sets, **kw)
        return out, log, time.monotonic() - started

    def test_the_question_is_embedded_and_its_words_ranked_once(self):
        out, log, _ = self.run_many([(None, None, ["email"]), (["doc"], None, None), (["doc"], ["deliberus"], None)])
        self.assertEqual((log.count("embed"), log.count("words"), log.count("vector")), (1, 1, 3))
        self.assertEqual([{x["r"][0] for x in hits} for hits in out], [{"doc:x#0", "doc:y#0"}] * 3)

    def test_the_parts_run_beside_each_other(self):
        _, _, took = self.run_many([(None, None, ["email"]), (["doc"], None, None)], embed=0.3, words=0.5, sql=0.2)
        self.assertLess(took, 0.8, "0.5 beside 0.3 + 0.2; one after the other is 1.2 for a single scope")

    def test_a_caller_with_its_own_connection_gets_the_same_answer(self):
        class Conn:
            closed = False
            def cursor(self):
                return mock.Mock(fetchall=lambda: [])
            def close(self):
                self.closed = True
        conn = Conn()
        out, _, _ = self.run_many([(["doc"], None, None)], conn=conn)
        self.assertEqual([x["r"][0] for x in out[0]], ["doc:y#0"])
        self.assertFalse(conn.closed)

    def test_each_hit_says_which_search_found_it(self):
        import argparse
        import json
        sp = argparse.ArgumentParser()
        m._add_search_args(sp)
        hit = {"r": ("doc:x#0", "doc", "p", "T", "s", "", ""), "sem": 0.5, "kw": True, "text": "hela"}
        seen = []
        out = io.StringIO()
        with mock.patch.object(m, "search_many", side_effect=lambda q, sets, **kw: seen.append(sets) or [[hit]] * len(sets)), \
                contextlib.redirect_stdout(out):
            m.cmd_search(sp.parse_args(["--also=-d", "--also=-d -P deliberus", "--within", "4", "--whole", "en fråga"]))
        self.assertEqual(seen, [[(None, None, list(m.DEFAULT_EXCLUDED_KINDS)), (["doc"], None, None), (["doc"], ["deliberus"], None)]])
        self.assertEqual([(json.loads(l)["set"], json.loads(l)["text"]) for l in out.getvalue().splitlines()],
                         [(0, "hela"), (1, "hela"), (2, "hela")])


class TheTimeBudget(unittest.TestCase):
    def test_a_server_that_does_not_answer_leaves_the_words(self):
        """On the night of 11 to 12 December 2026 the Mac and the line were strained and 17 of 95 searches gave nothing."""
        found = [([], [("doc:y#0", "doc", "p", "Y", "", "")])]
        err = io.StringIO()
        with mock.patch.object(m, "load_conn", side_effect=OSError("timeout expired")) as conn, \
                mock.patch.object(m, "_embed_batch", side_effect=OSError("no route")), \
                mock.patch.object(m, "_local_word_rows", return_value=found), contextlib.redirect_stderr(err):
            out = m.search_many("en fråga", [(["doc"], None, None)], within=3, whole=True)
            with self.assertRaises(OSError):            # nobody waits: the fault is the answer
                m.search_many("en fråga", [(["doc"], None, None)])
        self.assertEqual([x["r"][0] for x in out[0]], ["doc:y#0"])
        self.assertLessEqual(conn.call_args_list[0][0][0], 3)
        self.assertIn("skipped", err.getvalue())

    def test_a_passage_that_cannot_be_fetched_does_not_cost_the_hits(self):
        class Cur:
            def execute(self, statement, params=None):
                self.n = getattr(self, "n", 0)
                if "ts_headline" in statement or "SELECT id, text" in statement:
                    raise RuntimeError("canceling statement due to statement timeout")
            def fetchall(self): return []
        conn = mock.Mock(cursor=Cur)
        err = io.StringIO()
        with mock.patch.object(m, "_embed_batch", side_effect=OSError("slow")), contextlib.redirect_stderr(err), \
                mock.patch.object(m, "_local_word_rows", return_value=[([], [("doc:y#0", "doc", "p", "Y", "", "")])]):
            out = m.search_many("en fråga", [(["doc"], None, None)], within=3, whole=True, conn=conn)
        self.assertEqual([(x["r"][0], x["text"]) for x in out[0]], [("doc:y#0", "")])
        self.assertIn("passages skipped", err.getvalue())

    def test_a_search_out_of_time_returns_what_it_has(self):
        results = {"a": {"r": ("a",), "kw": True}}
        out = m._keyword_results(None, "kylskåp", "", [], deadline=time.monotonic() - 1, results=results)
        self.assertIs(out, results)

    def test_the_embedder_gets_at_most_the_time_it_is_given(self):
        asked = []
        with mock.patch.object(m, "_post_embed", side_effect=lambda url, texts, timeout: asked.append(timeout) or [[0.0]]):
            m._embed_batch(["fråga"], for_query=True, within=0.4)
        self.assertLessEqual(asked[0], 0.4)

    def test_two_silent_embedders_share_the_time_they_are_given(self):
        def silent(url, texts, timeout):
            time.sleep(timeout)
            raise OSError("timed out")
        started = time.monotonic()
        with mock.patch.object(m, "_post_embed", side_effect=silent), self.assertRaises(RuntimeError):
            m._embed_batch(["fråga"], for_query=True, within=0.4)
        self.assertLess(time.monotonic() - started, 0.6)


if __name__ == "__main__":
    unittest.main()
