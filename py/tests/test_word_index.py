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
            self.assertFalse(m._local_word_layers("ett", ["doc"], None, None, {}))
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
            self.assertTrue(m._local_word_layers("kylskåp frys", ["doc"], None, None, results))
        self.assertEqual(set(results), {"a", "b", "c"})
        best = max(results, key=lambda i: results[i]["kw_rrf"])
        self.assertEqual(best, "a")
        self.assertIsNone(results["a"]["r"][4], "the passage is fetched afterwards, for the hits that are shown")

    def test_the_live_copy_finds_what_the_corpus_holds(self):
        """Against the real index, where there is one: Swedish and English, and fast."""
        live = Path.home() / ".local/share/mannaminne/words.db"      # read only: the tests' own index lies elsewhere
        if wi.why_not(live) is not None:
            self.skipTest("no usable index on this machine")
        for terms in (["deliberus", "argument"], ["hyra", "kontrakt"]):
            started = time.time()
            self.assertGreater(len(wi.search(terms, True, 20, path=live)), 0, terms)
            self.assertLess(time.time() - started, 3.0)


class TheTimeBudget(unittest.TestCase):
    def test_a_search_out_of_time_returns_what_it_has(self):
        results = {"a": {"r": ("a",), "kw": True}}
        out = m._keyword_results(None, "kylskåp", "", [], deadline=time.monotonic() - 1, results=results)
        self.assertIs(out, results)

    def test_the_embedder_gets_at_most_the_time_it_is_given(self):
        asked = []
        with mock.patch.object(m, "_post_embed", side_effect=lambda url, texts, timeout: asked.append(timeout) or [[0.0]]):
            m._embed_batch(["fråga"], for_query=True, within=0.4)
        self.assertLessEqual(asked[0], 0.4)


if __name__ == "__main__":
    unittest.main()
