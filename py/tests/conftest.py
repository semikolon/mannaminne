"""No test may touch the files searches run on. A test of the ingest once marked the live word index as behind, and
every search fell back to the slow path for four hours (2026-12-12)."""
import os
import tempfile
from pathlib import Path

LIVE = Path.home() / ".local/share/mannaminne"
os.environ["MANNAMINNE_WORD_INDEX"] = str(Path(tempfile.mkdtemp(prefix="mannaminne-tests-")) / "words.db")   # read at import


def pytest_collection_finish(session):
    import word_index
    assert LIVE not in word_index.PATH.parents, "the tests would write to the live word index"
