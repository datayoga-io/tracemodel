import pytest

from tracemodel import lineage


@pytest.fixture(autouse=True)
def lineage_subset_check():
    """Every calculation in the suite checks that the cells it reads are among the ones its formula's read
    patterns predict (R11b); a mismatch a caller swallowed still fails the test here."""
    lineage.CHECK_SUBSET = True
    lineage.mismatches.clear()
    yield
    lineage.CHECK_SUBSET = False
    found, lineage.mismatches[:] = list(lineage.mismatches), []
    assert not found, found
