"""`Hierarchy` lookups: the answers `children`, `parent` and `description` give, and that they cost the size of the
answer, not the size of the dimension."""

import pytest

import tracemodel as tm
from tracemodel import dimensions
from tracemodel.errors import DefinitionError, UnknownCoord


def shaped(regions=3, per_region=4, declare_root=True):
    paths = (["/"] if declare_root else []) + [f"/r{r}" for r in range(regions)]
    paths += [f"/r{r}/l{r}_{i}" for r in range(regions) for i in range(per_region)]
    return tm.Hierarchy(paths)


def test_children_in_declaration_order():
    h = shaped()
    assert h.children("/") == ["/r0", "/r1", "/r2"]
    assert h.children("/r1") == ["/r1/l1_0", "/r1/l1_1", "/r1/l1_2", "/r1/l1_3"]
    assert h.children("/r1/l1_0") == []


def test_children_of_an_undeclared_root():
    h = shaped(declare_root=False)
    assert h.children("/") == ["/r0", "/r1", "/r2"]


def test_parent():
    h = shaped()
    assert h.parent("/r1/l1_2") == "/r1"
    assert h.parent("/r1") == "/"
    assert shaped(declare_root=False).parent("/r1") is None


@pytest.mark.parametrize("call", ["children", "parent", "description"])
def test_an_undeclared_path_is_refused(call):
    with pytest.raises(UnknownCoord):
        getattr(shaped(), call)("/nope")


def test_the_list_children_returns_is_the_callers():
    h = shaped()
    h.children("/r0").clear()
    assert h.children("/r0") == ["/r0/l0_0", "/r0/l0_1", "/r0/l0_2", "/r0/l0_3"]


def test_children_does_work_in_the_size_of_the_answer(monkeypatch):
    """Calling `children` on every parent must not walk every path each time."""
    h = shaped(regions=50, per_region=40)   # 2,051 paths
    calls = 0
    real = dimensions.parent_path

    def counting(path):
        nonlocal calls
        calls += 1
        return real(path)

    monkeypatch.setattr(dimensions, "parent_path", counting)
    for p in ["/"] + [f"/r{r}" for r in range(50)]:
        h.children(p)
    assert calls < len(h.paths)   # a scan per call would be 51 * 2,051


class _Tripwire(tuple):
    """A `paths` that fails the moment anything walks it or searches it."""

    def __iter__(self):
        raise AssertionError("walked the whole paths tuple")

    def __contains__(self, item):
        raise AssertionError("searched the whole paths tuple")


def test_lookups_never_walk_the_paths_tuple():
    """`children`, `parent`, `description` and `_require` read the index, whatever the size of the dimension."""
    h = shaped()
    h.paths = _Tripwire(h.paths)   # the index is built; from here a scan of `paths` is a regression
    assert h.children("/r1")[0] == "/r1/l1_0"
    assert h.children("/") == ["/r0", "/r1", "/r2"]
    assert h.parent("/r1/l1_0") == "/r1"
    assert h.description("/r1/l1_0") == "l1_0"
    with pytest.raises(UnknownCoord):
        h.children("/nope")


def test_a_duplicate_path_is_refused():
    with pytest.raises(DefinitionError, match="duplicate path"):
        tm.Hierarchy(["/a", "/a/b", "/a"])


def test_a_path_whose_parent_is_not_declared_is_refused():
    with pytest.raises(DefinitionError, match="needs its parent"):
        tm.Hierarchy(["/a", "/a/b/c"])
