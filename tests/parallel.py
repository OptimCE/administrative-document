"""The tests in several processes at once, each on a database of its own.

    python -m tests.parallel [-n PROCESSES] [--out FOLDER] [pytest arguments]

One test in ``n`` goes to each process (``TEST_SHARD``, read by ``conftest.py``
with ``TEST_DB_NAME``), all on the Postgres of ``docker-compose.test.yml``,
started here and removed at the end. The migration tests, which make databases
of their own, all go to the first one. Each process writes its report in
``--out``; the failures and the totals are printed, and the exit code is 1 when
anything failed.

What it is for: the whole correction matrix (``MATRIX=full``), ten hours in one
process, two and a half in twelve:

    MATRIX=full MATRIX_LOG=matrix.tsv python -m tests.parallel -n 12 \\
        tests/engine/test_correction_matrix.py

Each process keeps a log of its own, put together at the end: on Windows, several
appending to one file lose lines. When nothing narrows the matrix down but
``MATRIX_ONLY``, the log must have every shape once, and a process that ran no
test is a failure: a proof that lost a part of itself does not pass.

In CI (``CI`` set) the Postgres of the job is used as it is.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

import asyncpg

ROOT = Path(__file__).resolve().parent.parent
SERVER = "postgresql://postgres:postgres@localhost:5433"
COMPOSE = (
    *("docker", "compose", "-f", str(ROOT / "tests" / "docker-compose.test.yml")),
    *("-p", "administrative-document-test"),
)
_TOTAL = re.compile(r"^(=+ )?(\d+ \w+(, )?)+ in [\d.]+s")


def _listening() -> bool:
    with socket.socket() as probe:
        probe.settimeout(2)
        return probe.connect_ex(("127.0.0.1", 5433)) == 0


async def _databases(names: list[str]) -> None:
    for _attempt in range(60):
        try:
            admin = await asyncpg.connect(f"{SERVER}/postgres")
            break
        except (OSError, asyncpg.PostgresError):
            await asyncio.sleep(0.5)
    else:
        raise SystemExit("Postgres does not answer on port 5433")
    try:
        for name in names:
            await admin.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
            await admin.execute(f"CREATE DATABASE {name}")
    finally:
        await admin.close()


def gather(logs: list[Path], log: Path) -> None:
    """One log of several, those that a process wrote."""
    log.write_bytes(b"".join(part.read_bytes() for part in logs if part.exists()))


def _paths(arguments: list[str]) -> list[Path]:
    """The files and folders to test, among the arguments of pytest."""
    named = [ROOT / a.partition("::")[0] for a in arguments if not a.startswith("-")]
    return [path.resolve() for path in named if path.exists()]


def _narrowed(arguments: list[str]) -> bool:
    """Do they leave out tests of the files they name?"""
    options = ("-k", "-m", "-x", "--lf", "--last-failed", "--ignore", "--deselect", "--maxfail")
    return any("::" in a or a.startswith(options) for a in arguments)


def whole_matrix(arguments: list[str]) -> bool:
    paths = _paths(arguments)
    matrix = ROOT / "tests" / "engine" / "test_correction_matrix.py"
    named = not paths or any(matrix.is_relative_to(path) for path in paths)
    return named and not _narrowed(arguments)


def missing(log: Path) -> list[str]:
    """What the log of the whole matrix lacks, or has too much, in words."""
    from tests.engine import correction_space as space

    wanted = Counter(str(shape) for _setting, shapes in space.sample() for shape in shapes)
    with log.open(encoding="utf-8") as lines:
        got = Counter(line.partition("\t")[0] for line in lines)
    print(f"matrix: {got.total()} shapes in the log, {wanted.total()} to play")
    faults = {"not played": wanted - got, "played twice, or unknown": got - wanted}
    return [
        f"matrix: {shapes.total()} shapes {fault}: {', '.join(list(shapes)[:5])}"
        for fault, shapes in faults.items()
        if shapes
    ]


def failed(codes: list[int], *, some: bool) -> bool:
    """Of the exit codes. ``some``: tests were chosen, and there may be fewer
    than processes: one that has none (5) is fine, unless they all are."""
    allowed = (0, 5) if some else (0,)
    return any(code not in allowed for code in codes) or all(code == 5 for code in codes)


def run(processes: int, out: Path, arguments: list[str]) -> int:
    """The exit code: 1 when a process failed, or the matrix is not whole."""
    everything = whole_matrix(arguments)
    names = [f"test_db_be_{k}" for k in range(processes)]
    asyncio.run(_databases(names))
    out.mkdir(parents=True, exist_ok=True)
    reports = [out / f"{k}.txt" for k in range(processes)]
    log = os.getenv("MATRIX_LOG")
    logs = [out / f"{k}.tsv" for k in range(processes)] if log else []
    for part in logs:
        part.unlink(missing_ok=True)
    running = []
    try:
        for k, report in enumerate(reports):
            environment = {
                **os.environ,
                "CI": "1",  # the Postgres is there: pytest-docker starts none
                "ENV": "test",
                "TEST_DB_NAME": names[k],
                "TEST_SHARD": f"{k}/{processes}",
                **({"MATRIX_LOG": str(logs[k])} if logs else {}),
            }
            command = [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", *arguments]
            with report.open("wb") as written:
                running.append(
                    subprocess.Popen(  # noqa: S603 — this very interpreter
                        command,
                        cwd=ROOT,
                        env=environment,
                        stdout=written,
                        stderr=subprocess.STDOUT,
                    )
                )
        codes = [process.wait() for process in running]
    finally:
        for process in running:
            if process.poll() is None:
                process.kill()
                process.wait()
        if log:
            gather(logs, Path(log))
    for report in reports:
        lines = report.read_text(encoding="utf-8", errors="replace").splitlines()
        for line in lines:
            if line.startswith(("FAILED ", "ERROR ")) or _TOTAL.match(line):
                print(f"{report.stem}: {line[:300]}")
    faults = missing(Path(log)) if log and everything else []
    for fault in faults:
        print(fault)
    # A few shapes (MATRIX_ONLY) may well be fewer than processes.
    some = not everything or bool(os.getenv("MATRIX_ONLY"))
    return int(failed(codes, some=some) or bool(faults))


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="python -m tests.parallel", description="The tests, in several processes."
    )
    parser.add_argument("-n", type=int, default=max(1, (os.cpu_count() or 2) * 3 // 4))
    parser.add_argument("--out", type=Path, help="where each process writes its report")
    chosen, arguments = parser.parse_known_args()
    out = chosen.out or Path(tempfile.mkdtemp(prefix="administrative-document-tests-"))
    started = time.monotonic()
    ours = not os.getenv("CI")
    if ours and _listening():
        raise SystemExit("port 5433 is taken: are other tests running?")
    try:
        if ours:
            subprocess.run([*COMPOSE, "up", "-d", "--wait"], check=True)  # noqa: S603
        code = run(chosen.n, out.resolve(), arguments)
    finally:
        if ours:
            subprocess.run([*COMPOSE, "down", "-v"], check=False)  # noqa: S603
    print(f"{chosen.n} processes, {time.monotonic() - started:.0f} s; reports in {out}")
    return code


if __name__ == "__main__":
    sys.exit(main())
