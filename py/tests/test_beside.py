import json
import time

import beside
import mannaminne as m


class Conn:
    """Answers the vector query with rows keyed by the vector it was asked about."""
    made = 0

    def __init__(self, rows, slow=0):
        type(self).made += 1
        self.rows, self.slow, self.out = rows, slow, []

    def cursor(self):
        return self

    def execute(self, sql, params=None):
        if sql.startswith("SELECT id"):
            time.sleep(self.slow)
            self.out = self.rows[params[0]]

    def fetchall(self):
        return self.out

    def close(self):
        pass


ROWS = {"[1]": [("doc:p:p/docs/a.md#3", 0.7), ("doc:p:p/docs/a.md#9", 0.6), ("doc:p:p/docs/b.md#1", 0.5)],
        "[2]": [("doc:p:p/docs/c.md#0", 0.8)]}


def run(monkeypatch, pieces, vectors, **kw):
    monkeypatch.setattr(m, "_vec", lambda v: "[%d]" % v)
    return beside.beside(pieces, ["p"], embed=lambda texts, left: [vectors[t] for t in texts], connect=lambda: Conn(ROWS), **kw)


def test_each_piece_gets_its_own_documents_once_each(monkeypatch):
    out = run(monkeypatch, ["one", "two"], {"one": 1, "two": 2})
    assert out["hits"][0] == {"piece": 0, "docs": [["doc:p:p/docs/a.md", 0.7], ["doc:p:p/docs/b.md", 0.5]]}
    assert out["hits"][1]["docs"] == [["doc:p:p/docs/c.md", 0.8]]
    assert (out["asked"], out["answered"]) == (2, 2)
    json.dumps(out)


def test_any_beginning_of_the_order_is_spread_over_the_text():
    order = beside.spread(40)
    assert sorted(order) == list(range(40))
    for k in (4, 8, 12):
        part = sorted(order[:k])
        gaps = [b - a for a, b in zip([-1] + part, part + [40])]
        assert max(gaps) <= 3 * 40 / k


def test_when_time_runs_short_it_says_how_much_it_reached(monkeypatch):
    monkeypatch.setattr(m, "_vec", lambda v: "[%d]" % v)

    def slow(texts, left):
        time.sleep(0.4)
        return [1] * len(texts)
    out = beside.beside(["x"] * 40, ["p"], within=1.0, embed=slow, connect=lambda: Conn(ROWS))
    assert 0 < out["answered"] < out["asked"] == 40


def test_an_embedder_that_hangs_costs_no_more_than_the_budget(monkeypatch):
    began = time.monotonic()
    out = beside.beside(["x"] * 8, ["p"], within=0.6, embed=lambda texts, left: time.sleep(3), connect=lambda: Conn(ROWS))
    assert time.monotonic() - began < 1.2
    assert out["answered"] == 0


def test_no_embedder_is_an_empty_answer_and_not_a_crash(monkeypatch):
    def down(texts, left):
        raise RuntimeError("all embedding endpoints failed")
    out = beside.beside(["x"], ["p"], embed=down, connect=lambda: Conn(ROWS))
    assert out == {"asked": 1, "answered": 0, "hits": []}


def test_only_a_text_that_may_leave_goes_to_the_spare_embedder(monkeypatch):
    asked = []
    monkeypatch.setattr(m, "SPARE_EMBED_URL", "http://spare")
    monkeypatch.setattr(m, "EXPLICIT_EMBED_URL", None)
    monkeypatch.setattr(m, "_post_embed", lambda url, texts, timeout: asked.append((url, len(texts))) or [1] * len(texts))
    run(monkeypatch, ["x"] * 20, {"x": 2})
    assert asked == []
    assert run(monkeypatch, ["x"] * 20, {"x": 2}, may_leave=True)["answered"] == 20
    assert asked == [("http://spare", 16), ("http://spare", 4)]


def test_a_spare_embedder_that_is_down_leaves_the_ordinary_way(monkeypatch):
    monkeypatch.setattr(m, "SPARE_EMBED_URL", "http://127.0.0.1:9/none")
    monkeypatch.setattr(m, "EXPLICIT_EMBED_URL", None)
    assert run(monkeypatch, ["one", "two"], {"one": 1, "two": 2}, may_leave=True)["answered"] == 2
