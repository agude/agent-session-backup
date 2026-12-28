"""Tests for one backup pass."""

import json
import os
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from agent_session_backup import destination, runner
from agent_session_backup.config import Config, Sources
from agent_session_backup.lock import run_lock
from agent_session_backup.runner import configure_logging, run_pass
from tests.conftest import READ_DENIAL

HOST = "dirac"
T0 = datetime(2026, 10, 26, 18, 0, 0, tzinfo=UTC)
STAMP = "2026-10-26T18:00:00Z"
ORIGINAL = b'{"n": 1}\n' * 3
RECORD_KEYS = {
    "host",
    "version",
    "started",
    "finished",
    "status",
    "last_success",
    "counts",
    "bytes_copied",
    "errors",
}
CLAUDE_FILES = (
    "projects/a/s1.jsonl",
    "projects/a/s1/subagents/t.jsonl",
    "projects/a/memory/MEMORY.md",
    "history.jsonl",
)
CODEX_FILES = ("sessions/2026/10/26/rollout-x.jsonl", "session_index.jsonl")
EXPECTED = sorted(
    [f"claude/{name}" for name in CLAUDE_FILES] + [f"codex/{name}" for name in CODEX_FILES]
)


def _write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


@dataclass(frozen=True)
class World:
    config: Config
    state: Path
    claude: Path
    dest: Path

    @property
    def host_dir(self) -> Path:
        return self.dest / HOST


@pytest.fixture
def world(tmp_path: Path) -> World:
    claude = tmp_path / "claude"
    codex = tmp_path / "codex"
    for name in CLAUDE_FILES:
        _write(claude / name, ORIGINAL)
    for name in CODEX_FILES:
        _write(codex / name, ORIGINAL)
    dest = tmp_path / "nas"
    _write(dest / destination.SENTINEL_NAME, b"{}\n")
    config = Config(
        gemini_home=tmp_path / "absent-gemini",
        t3_home=tmp_path / "absent-t3",
        host=HOST,
        dest_root=dest,
        claude_home=claude,
        codex_home=codex,
        sources=Sources(),
    )
    return World(config=config, state=tmp_path / "state", claude=claude, dest=dest)


def _run(world: World, *, when: datetime = T0, strict: bool = False, verbose: bool = False) -> int:
    configure_logging(world.state, verbose=verbose)
    return run_pass(world.config, world.state, strict=strict, now=lambda: when)


def _record(world: World) -> Any:
    return json.loads((world.host_dir / ".last-run.json").read_text(encoding="utf-8"))


def _copied(world: World) -> list[str]:
    if not world.host_dir.exists():
        return []
    return sorted(
        path.relative_to(world.host_dir).as_posix()
        for path in world.host_dir.rglob("*")
        if path.is_file() and path.name != ".last-run.json"
    )


def _log(world: World) -> str:
    return (world.state / "backup.log").read_text(encoding="utf-8")


def test_first_run_copies_every_allowlisted_file(world: World) -> None:
    assert _run(world) == 0
    assert _copied(world) == EXPECTED


def test_second_run_copies_nothing_and_skips_everything(world: World) -> None:
    _run(world)
    assert _run(world) == 0
    assert _record(world)["counts"] == {
        "copied": 0,
        "preserved": 0,
        "skipped": len(EXPECTED),
        "errors": 0,
    }


def test_appended_source_is_copied_exactly_once(world: World) -> None:
    _run(world)
    with (world.claude / "history.jsonl").open("ab") as handle:
        handle.write(b'{"n": 2}\n')
    _run(world)
    assert _record(world)["counts"]["copied"] == 1


def test_deleted_source_leaves_the_copy_in_place(world: World) -> None:
    _run(world)
    (world.claude / "history.jsonl").unlink()
    assert _run(world) == 0
    assert (world.host_dir / "claude" / "history.jsonl").read_bytes() == ORIGINAL


def test_truncated_source_keeps_the_old_copy_as_a_backup(world: World) -> None:
    _run(world)
    (world.claude / "history.jsonl").write_bytes(b"x")
    assert _run(world, when=T0 + timedelta(hours=1)) == 0
    assert _record(world)["counts"]["preserved"] == 1
    backup = world.host_dir / "claude" / "history.jsonl.20261026T190000Z.bak"
    assert backup.read_bytes() == ORIGINAL
    assert (world.host_dir / "claude" / "history.jsonl").read_bytes() == b"x"


@READ_DENIAL
def test_unreadable_source_makes_the_run_partial(world: World) -> None:
    locked = world.claude / "history.jsonl"
    locked.chmod(0)
    try:
        status = _run(world)
    finally:
        locked.chmod(0o600)
    assert status == 1
    record = _record(world)
    assert record["status"] == "partial"
    assert [entry["path"] for entry in record["errors"]] == [str(locked)]
    assert _copied(world) == [name for name in EXPECTED if name != "claude/history.jsonl"]


def test_missing_sentinel_exits_zero_writes_nothing_and_logs_the_reason(world: World) -> None:
    (world.dest / destination.SENTINEL_NAME).unlink()
    assert _run(world) == 0
    assert list(world.dest.iterdir()) == []
    assert "destination unavailable: sentinel missing" in _log(world)


def test_missing_sentinel_exits_three_with_strict(world: World) -> None:
    (world.dest / destination.SENTINEL_NAME).unlink()
    assert _run(world, strict=True) == 3


def test_held_lock_exits_zero_and_copies_nothing(world: World) -> None:
    configure_logging(world.state, verbose=False)
    with run_lock(world.state):
        assert run_pass(world.config, world.state, now=lambda: T0) == 0
    assert _copied(world) == []


def test_successful_run_writes_nothing_to_stderr(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run(world) == 0
    assert capsys.readouterr().err == ""


def test_last_run_record_has_the_documented_keys(world: World) -> None:
    _run(world)
    record = _record(world)
    assert set(record) == RECORD_KEYS
    assert set(record["counts"]) == {"copied", "preserved", "skipped", "errors"}
    assert record["host"] == HOST
    assert record["status"] == "ok"
    assert record["started"] == record["finished"] == record["last_success"] == STAMP
    assert record["errors"] == []


@READ_DENIAL
def test_last_success_survives_a_partial_run(world: World) -> None:
    _run(world)
    locked = world.claude / "projects" / "a" / "memory"
    locked.chmod(0)
    try:
        assert _run(world, when=T0 + timedelta(hours=2)) == 1
    finally:
        locked.chmod(0o700)
    record = _record(world)
    assert record["status"] == "partial"
    assert record["finished"] == "2026-10-26T20:00:00Z"
    assert record["last_success"] == STAMP


@READ_DENIAL
@pytest.mark.parametrize("previous", ["not json", "[]"])
def test_partial_run_without_a_usable_previous_record_has_null_last_success(
    world: World, previous: str
) -> None:
    _write(world.host_dir / ".last-run.json", previous.encode("utf-8"))
    locked = world.claude / "history.jsonl"
    locked.chmod(0)
    try:
        assert _run(world) == 1
    finally:
        locked.chmod(0o600)
    assert _record(world)["last_success"] is None


def test_same_size_destination_newer_than_tolerance_is_preserved(world: World) -> None:
    _run(world)
    source = world.claude / "history.jsonl"
    target = world.host_dir / "claude" / "history.jsonl"
    old = b"o" * len(ORIGINAL)
    target.write_bytes(old)
    stamp = source.stat().st_mtime
    os.utime(target, (stamp + 2.1, stamp + 2.1))
    assert _run(world, when=T0 + timedelta(hours=1)) == 0
    record = _record(world)
    assert record["status"] == "ok"
    assert record["counts"]["preserved"] == 1
    backups = sorted(path.name for path in target.parent.glob("*.bak"))
    assert backups == ["history.jsonl.20261026T190000Z.bak"]
    assert (target.parent / backups[0]).read_bytes() == old
    assert target.read_bytes() == ORIGINAL


@READ_DENIAL
def test_unreadable_directory_makes_the_run_partial(world: World) -> None:
    locked = world.claude / "projects" / "a" / "memory"
    locked.chmod(0)
    try:
        status = _run(world)
    finally:
        locked.chmod(0o700)
    assert status == 1
    assert [entry["path"] for entry in _record(world)["errors"]] == [str(locked)]


def test_run_summary_is_logged_at_info(world: World) -> None:
    _run(world)
    assert f"run ok: copied={len(EXPECTED)} preserved=0 skipped=0 errors=0" in _log(world)


def test_verbose_logs_one_debug_line_per_copy(world: World) -> None:
    _run(world, verbose=True)
    assert _log(world).count(" DEBUG copy ") == len(EXPECTED)


def test_without_verbose_the_log_has_no_debug_lines(world: World) -> None:
    _run(world)
    assert "DEBUG" not in _log(world)


def test_failed_last_run_write_leaves_no_temporary_file(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _run(world)
    unlinked: list[str] = []
    real_unlink = os.unlink
    real_remove = os.remove
    real_path_unlink = Path.unlink

    def spy_unlink(path: Any, *args: Any, **kwargs: Any) -> None:
        unlinked.append(os.fspath(path))
        real_unlink(path, *args, **kwargs)

    def spy_remove(path: Any, *args: Any, **kwargs: Any) -> None:
        unlinked.append(os.fspath(path))
        real_remove(path, *args, **kwargs)

    def spy_path_unlink(self: Path, missing_ok: bool = False) -> None:
        unlinked.append(str(self))
        real_path_unlink(self, missing_ok=missing_ok)

    def failing_fsync(fd: int) -> None:
        raise OSError("simulated fsync failure")

    monkeypatch.setattr(os, "unlink", spy_unlink)
    monkeypatch.setattr(os, "remove", spy_remove)
    monkeypatch.setattr(Path, "unlink", spy_path_unlink)
    # The second pass skips every file, so the record write is the only fsync in it.
    monkeypatch.setattr(os, "fsync", failing_fsync)
    assert _run(world, when=T0 + timedelta(hours=1)) == 1
    assert "run failed: simulated fsync failure" in _log(world)
    assert list(world.host_dir.glob(".last-run.json.*.tmp")) == []
    assert unlinked
    assert all(path.endswith(".tmp") for path in unlinked)


def test_identical_destination_newer_than_tolerance_gets_the_source_mtime(world: World) -> None:
    _run(world)
    source = world.claude / "history.jsonl"
    target = world.host_dir / "claude" / "history.jsonl"
    stamp = source.stat().st_mtime
    os.utime(target, (stamp + 3600, stamp + 3600))
    assert _run(world, when=T0 + timedelta(hours=1)) == 0
    record = _record(world)
    assert record["counts"]["preserved"] == 0
    assert record["counts"]["skipped"] == len(EXPECTED)
    assert list(target.parent.glob("*.bak")) == []
    assert target.stat().st_mtime_ns == source.stat().st_mtime_ns


def test_destination_that_ignores_mtime_keeps_no_backups_across_runs(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    hour_ago = T0.timestamp() - 3600
    for home in (world.config.claude_home, world.config.codex_home):
        for path in home.rglob("*"):
            if path.is_file():
                os.utime(path, (hour_ago, hour_ago))
    monkeypatch.setattr(os, "utime", lambda *args, **kwargs: None)
    for hour in range(3):
        assert _run(world, when=T0 + timedelta(hours=hour)) == 1
        assert _record(world)["counts"]["preserved"] == 0
    assert list(world.host_dir.rglob("*.bak")) == []
    assert "did not keep the mtime" in _log(world)


def test_lock_that_cannot_be_opened_is_logged_and_exits_one(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def failing_lock(state_dir: Path) -> Any:
        raise PermissionError("simulated lock failure")

    monkeypatch.setattr(runner, "run_lock", failing_lock)
    assert _run(world) == 1
    assert "run failed: simulated lock failure" in _log(world)
    assert _copied(world) == []


def test_last_run_record_has_lf_line_endings(world: World) -> None:
    _run(world)
    assert b"\r\n" not in (world.host_dir / ".last-run.json").read_bytes()
