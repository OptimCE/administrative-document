"""``python -m tests.parallel``: every test runs once, in one of the processes."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.conftest import pytest_collection_modifyitems
from tests.engine import correction_space as space
from tests.parallel import failed, gather, missing, whole_matrix


def _items(*names: str) -> list[Any]:
    return [SimpleNamespace(path=Path(name), n=i) for i, name in enumerate(names)]


@pytest.mark.parametrize("processes", [1, 3, 12])
def test_each_test_goes_to_one_process_the_migrations_to_the_first(monkeypatch, processes):
    names = ["test_a.py"] * 7 + ["test_migration_0003.py"] * 4 + ["test_b.py"] * 6
    seen: list[int] = []
    for k in range(processes):
        monkeypatch.setenv("TEST_SHARD", f"{k}/{processes}")
        items = _items(*names)
        pytest_collection_modifyitems(items)
        seen += [item.n for item in items]
        assert k == 0 or all("migration" not in item.path.name for item in items)

    assert sorted(seen) == list(range(len(names)))


def test_alone_every_test_runs(monkeypatch):
    monkeypatch.delenv("TEST_SHARD", raising=False)
    items = _items("test_a.py", "test_migration_0003.py")

    pytest_collection_modifyitems(items)

    assert len(items) == 2


def test_the_logs_are_put_together(tmp_path):
    logs = [tmp_path / f"{k}.tsv" for k in range(3)]
    logs[0].write_text("a\tok\nb\tok\n", encoding="utf-8", newline="")
    logs[2].write_text("c\tdéfaut\n", encoding="utf-8", newline="")  # the second ran none

    gather(logs, tmp_path / "all.tsv")

    assert (tmp_path / "all.tsv").read_text(encoding="utf-8") == "a\tok\nb\tok\nc\tdéfaut\n"


@pytest.mark.parametrize(
    ("arguments", "whole"),
    [
        ([], True),
        (["-q", "--tb=short"], True),
        (["tests/engine/test_correction_matrix.py", "-q"], True),
        (["tests/engine", "tests/test_parallel.py"], True),
        (["tests/test_parallel.py"], False),
        (["tests/engine/test_correction_matrix.py", "-k", "size"], False),
        (["tests/engine/test_correction_matrix.py::test_the_size_of_the_space"], False),
        (["--ignore=tests/engine/test_correction_matrix.py"], False),
        (["tests/engine/test_correction_matrix.py", "-x"], False),
    ],
)
def test_is_the_whole_matrix_to_be_played(arguments, whole):
    assert whole_matrix(arguments) is whole


def test_a_process_without_a_test_fails_unless_tests_were_chosen():
    assert not failed([0, 0], some=False)
    assert failed([0, 5], some=False)
    assert not failed([0, 5], some=True)
    assert failed([5, 5], some=True)
    assert failed([0, 1], some=True)


def test_a_log_that_lacks_a_shape_is_told(monkeypatch, tmp_path):
    monkeypatch.setenv("MATRIX_ONLY", "in_SS_del")
    names = [str(shape) for _setting, shapes in space.sample() for shape in shapes]
    log = tmp_path / "all.tsv"

    def played(*shapes: str) -> list[str]:
        log.write_text("".join(f"{shape}\tok\n" for shape in shapes), encoding="utf-8")
        return missing(log)

    assert played(*names) == []
    assert played(*names[1:]) == [f"matrix: 1 shapes not played: {names[0]}"]
    assert played(*names, names[0]) == [f"matrix: 1 shapes played twice, or unknown: {names[0]}"]
