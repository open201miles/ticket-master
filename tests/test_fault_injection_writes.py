"""Fault injection for the write paths that carry ticket data (T-20261208-625953701).

A write that breaks half way (disk full, I/O error, replace refused) must not lose the target,
must not report success, must not leave a temporary file and must not leave a cut-off new file
behind that later blocks the queue, the lease cache or the companion dispatch.

Covered: ticket_note, routing_contract (atomic rewrite, exclusive rewrite-move), ticket_mover.move_ticket,
ticket_writer.create (+ queue marker), bach_lease state cache, ticket_bundles registry,
messages_line exclusive ledgers, companion claim / ack / dispatch attempt.
"""
from __future__ import annotations

import builtins
import errno
import hashlib
import os
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import bach_lease  # noqa: E402
import companion_dispatch as dispatch  # noqa: E402
import messages_line  # noqa: E402
import routing_contract  # noqa: E402
import session_boot  # noqa: E402
import ticket_bundles  # noqa: E402
import ticket_mover  # noqa: E402
import ticket_note  # noqa: E402
import ticket_writer  # noqa: E402
from queue_helpers import verified_queue  # noqa: E402
from test_companion_dispatch import _admission, _file, _fixture  # noqa: E402
from test_ticket_note import SAMPLE_TICKET_LF  # noqa: E402

REWRITE_FAULTS = ["write-enospc", "fsync-eio", "replace-denied"]


class _FailingWrite:
    """Proxy for a file object: the first `after` characters go through, then write() raises.

    `on_fail` runs after the file is closed and before the error is raised (another writer got in)."""

    def __init__(self, real, error: OSError, after: int = 0, on_fail=None):
        self._real, self._error, self._after, self._on_fail = real, error, after, on_fail

    def write(self, data):
        if self._after:
            self._real.write(data[: self._after])
            self._real.flush()
        if self._on_fail:
            self._real.close()
            self._on_fail()
        raise self._error

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return self._real.__exit__(*exc)

    def __getattr__(self, name):
        return getattr(self._real, name)


def _refuse(error):
    def raiser(*args, **kwargs):
        raise error
    return raiser


@contextmanager
def broken(monkeypatch, fault: str, after: int = 12, on_fail=None):
    """Break writes the way a full disk (ENOSPC), a dying disk (EIO) or a lock (EACCES) does, inside the block."""
    with monkeypatch.context() as patch:
        if fault == "write-enospc":
            error = OSError(errno.ENOSPC, "No space left on device")
            real_fdopen, real_open, real_builtin_open = os.fdopen, Path.open, builtins.open

            def fdopen(fd, mode="r", *args, **kwargs):
                handle = real_fdopen(fd, mode, *args, **kwargs)
                return _FailingWrite(handle, error, after, on_fail) if mode in ("w", "wb") else handle

            def path_open(self, mode="r", *args, **kwargs):
                handle = real_open(self, mode, *args, **kwargs)
                return _FailingWrite(handle, error, after, on_fail) if mode in ("x", "w", "wb") else handle

            def builtin_open(file, mode="r", *args, **kwargs):
                handle = real_builtin_open(file, mode, *args, **kwargs)
                return _FailingWrite(handle, error, after, on_fail) if mode in ("x", "w", "wb") else handle

            patch.setattr(builtins, "open", builtin_open)
            patch.setattr(os, "fdopen", fdopen)
            patch.setattr(Path, "open", path_open)
        elif fault == "fsync-eio":
            patch.setattr(os, "fsync", _refuse(OSError(errno.EIO, "Input/output error")))
        elif fault == "replace-denied":
            patch.setattr(os, "replace", _refuse(PermissionError(errno.EACCES, "Permission denied")))
        else:  # pragma: no cover
            raise AssertionError(fault)
        yield


def _tmp_files(root: Path) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.name.endswith(".tmp") or ".tmp." in p.name)


def _queue(tmp_path: Path) -> Path:
    return verified_queue(tmp_path / "queue")


def _ticket(queue: Path, folder: str = "ACTIONABLE") -> Path:
    path = queue / folder / "T-20260906-123456789.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(SAMPLE_TICKET_LF, encoding="utf-8", newline="\n")
    return path


# --- rewrite in place: temporary file + replace -------------------------------------------------

@pytest.mark.parametrize("fault", REWRITE_FAULTS)
def test_ticket_note_failure_keeps_ticket(tmp_path, monkeypatch, fault):
    queue = _queue(tmp_path)
    ticket = _ticket(queue)
    before = ticket.read_bytes()
    with broken(monkeypatch, fault), pytest.raises(OSError):
        ticket_note.update_ticket_note(ticket, verlauf="a new entry")
    assert ticket.read_bytes() == before
    assert _tmp_files(queue) == []


@pytest.mark.parametrize("fault", REWRITE_FAULTS)
def test_atomic_rewrite_failure_keeps_ticket(tmp_path, monkeypatch, fault):
    queue = _queue(tmp_path)
    ticket = _ticket(queue)
    before = ticket.read_bytes()
    _, digest = routing_contract.read_for_update(ticket)
    with broken(monkeypatch, fault), pytest.raises(OSError):
        routing_contract.atomic_rewrite_if_unchanged(ticket, before.decode() + "more\n", digest)
    assert ticket.read_bytes() == before
    assert _tmp_files(queue) == []


@pytest.mark.parametrize("fault", ["write-enospc", "replace-denied"])
def test_lease_state_cache_failure_keeps_cache(tmp_path, monkeypatch, fault):
    cfg = {"state_file": str(tmp_path / "lease" / "state.json")}
    bach_lease.save_state(cfg, {"T-1": {"task_id": "a"}})
    path = bach_lease.state_path(cfg)
    before = path.read_bytes()
    with broken(monkeypatch, fault), pytest.raises(OSError):
        bach_lease._write_state(cfg, {"T-1": {"task_id": "b"}})
    assert path.read_bytes() == before
    assert _tmp_files(tmp_path) == []


@pytest.mark.parametrize("fault", ["write-enospc", "replace-denied"])
def test_bundles_registry_failure_keeps_registry(tmp_path, monkeypatch, fault):
    reg = ticket_bundles.BundlesRegistry(tmp_path / "bundles-reg.json")
    registry, _ = reg.load()
    reg._save_atomic(registry)
    before = reg.registry_path.read_bytes()
    with broken(monkeypatch, fault, after=5), pytest.raises(OSError):
        reg._save_atomic({**registry, "updated_at": "2030-01-01T00:00:00Z"})
    assert reg.registry_path.read_bytes() == before
    assert _tmp_files(tmp_path) == []


# --- move: exclusive target, readback, then delete the source -----------------------------------

@pytest.mark.parametrize("fault", ["write-enospc", "fsync-eio"])
def test_move_ticket_failure_keeps_source_and_leaves_no_target(tmp_path, monkeypatch, fault):
    queue = _queue(tmp_path)
    source = _ticket(queue)
    before = source.read_bytes()
    with broken(monkeypatch, fault), pytest.raises(OSError):
        ticket_mover.move_ticket(source, queue / "SOLVED")
    assert source.read_bytes() == before
    assert not (queue / "SOLVED" / source.name).exists()
    assert _tmp_files(queue) == []


@pytest.mark.parametrize("fault", ["write-enospc", "fsync-eio"])
def test_exclusive_rewrite_move_failure_keeps_source_and_leaves_no_target(tmp_path, monkeypatch, fault):
    queue = _queue(tmp_path)
    source = _ticket(queue)
    before = source.read_bytes()
    target = queue / "ACTIONABLE" / "T-20260906-123456789.HOST-A.txt"
    with broken(monkeypatch, fault), pytest.raises(OSError):
        routing_contract._exclusive_rewrite_move(source, target, before.decode() + "more\n")
    assert source.read_bytes() == before
    assert not target.exists()


# --- exclusive create of a new file: a cut-off file must not stay behind ------------------------

def test_create_ticket_failure_leaves_no_ticket(tmp_path, monkeypatch):
    queue = _queue(tmp_path)
    with broken(monkeypatch, "write-enospc"), pytest.raises(OSError):
        ticket_writer.create("title", "body", tickets_dir=queue)
    assert list((queue / "INBOX").iterdir()) == []


def test_queue_marker_failure_leaves_no_marker(tmp_path, monkeypatch):
    queue = tmp_path / "newqueue"
    with broken(monkeypatch, "write-enospc"), pytest.raises(OSError):
        ticket_writer.init_queue(queue)
    assert not (queue / ".ticket-master-queue").exists()


def test_messages_ledger_failure_leaves_no_file(tmp_path, monkeypatch):
    target = tmp_path / "ledger.json"
    with broken(monkeypatch, "write-enospc"), pytest.raises(OSError):
        messages_line.MessagesLine._write_exclusive(target, {"schema": "x", "value": "a" * 40})
    assert not target.exists()


def test_failed_exclusive_create_never_deletes_foreign_content(tmp_path, monkeypatch):
    """Only content that is a prefix of what this call wrote counts as ours."""
    target = tmp_path / "T-20261208-111111111.txt"
    foreign = "someone else wrote this\n"
    def swap():  # raw descriptor: the patched open() would call this hook again
        fd = os.open(target, os.O_WRONLY | os.O_TRUNC | getattr(os, "O_BINARY", 0))
        os.write(fd, foreign.encode())
        os.close(fd)

    with broken(monkeypatch, "write-enospc", on_fail=swap), pytest.raises(OSError):
        ticket_writer.write_new_file(target, "ticket text\n")
    assert target.read_text(encoding="utf-8") == foreign


# --- companion ledger: a cut-off claim or attempt record blocks every later dispatch ------------

def test_companion_claim_failure_leaves_no_claim(tmp_path, monkeypatch):
    _, _, config = _fixture(tmp_path, monkeypatch)
    own = tmp_path / ".ticket-master-companion" / "test-session.json"
    own.unlink()
    with broken(monkeypatch, "write-enospc"), pytest.raises(OSError):
        session_boot.companion_claim("test-session", config=config)
    assert not own.exists()


@pytest.mark.parametrize("fault", ["write-enospc", "replace-denied"])
def test_companion_ack_failure_keeps_claim_and_leaves_no_temp(tmp_path, monkeypatch, fault):
    _, _, config = _fixture(tmp_path, monkeypatch)
    own = tmp_path / ".ticket-master-companion" / "test-session.json"
    before = own.read_bytes()
    monkeypatch.setattr(session_boot, "_verified_launcher_dispatch", lambda *a, **k: {"pid": 1})
    with broken(monkeypatch, fault), pytest.raises(OSError):
        session_boot.companion_ack("test-session", "agent-launcher:x", config=config)
    assert own.read_bytes() == before
    assert _tmp_files(tmp_path) == []


def test_dispatch_attempt_failure_does_not_block_the_next_dispatch(tmp_path, monkeypatch):
    claim, calls, config = _fixture(tmp_path, monkeypatch)
    admission = _file(tmp_path, _admission(claim))
    monkeypatch.setattr(session_boot, "companion_ack",
                        lambda sid, receipt, *, config: {"acceptance_evidence": {"pid": 1}})
    with broken(monkeypatch, "write-enospc"), pytest.raises(OSError):
        dispatch.dispatch_companion("test-session", admission, config=config)
    assert not (tmp_path / ".ticket-master-companion" / "test-session.dispatch-attempt").exists()
    assert calls == []
    assert dispatch.dispatch_companion("test-session", admission, config=config)["status"] == "accepted"


@pytest.mark.parametrize("fault", ["write-enospc", "replace-denied"])
def test_dispatch_attempt_update_failure_keeps_record_and_leaves_no_temp(tmp_path, monkeypatch, fault):
    attempt = tmp_path / "s.dispatch-attempt"
    attempt.write_text('{"status": "invoked-unknown"}\n', encoding="utf-8")
    before = attempt.read_bytes()
    with broken(monkeypatch, fault), pytest.raises(OSError):
        dispatch._update_attempt(attempt, status="accepted")
    assert attempt.read_bytes() == before
    assert _tmp_files(tmp_path) == []


# --- ticket rewritten in place with write_text: the bytes must stay as they were, but atomically -----

def _call_bundle_pointer(ticket):
    ticket_bundles._write_ticket_bundle_pointer(
        ticket, bundle_id="B-20261208-123456789", peer_ids=["T-20261208-111111111"],
        expected_sha256=hashlib.sha256(ticket.read_bytes()).hexdigest())
    return ticket


def _call_mark_delegated(ticket):
    ticket_mover.mark_delegated(ticket, "codex", session="s-fault")
    return ticket


def _call_readback_move(ticket):
    """Moving into USER writes the decision-readback line into the SOURCE first (ticket_mover, readback_line)."""
    return ticket_mover.move_ticket(ticket, ticket.parent.parent / "USER")


IN_PLACE_SITES = [_call_bundle_pointer, _call_mark_delegated, _call_readback_move]
SITE_IDS = ["bundle-pointer", "mark-delegated", "move-readback-line"]


def _old_write_text(path, text):
    Path(path).write_text(text, encoding="utf-8")


@pytest.fixture
def readback_line(monkeypatch):
    monkeypatch.setattr(ticket_mover, "_decision_readback_gate",
                        lambda *a, **k: "2026-12-08  readback line for the fault test")


@pytest.mark.parametrize("site", IN_PLACE_SITES, ids=SITE_IDS)
def test_in_place_ticket_rewrite_failure_keeps_ticket(tmp_path, monkeypatch, readback_line, site):
    queue = _queue(tmp_path)
    ticket = _ticket(queue)
    before = ticket.read_bytes()
    with broken(monkeypatch, "write-enospc", after=10), pytest.raises(OSError):
        site(ticket)
    assert ticket.read_bytes() == before
    assert not (queue / "USER").exists() or list((queue / "USER").iterdir()) == []
    assert _tmp_files(queue) == []


# The bundle pointer keeps the line endings of the ticket instead (tests/test_ticket_bundles.py).
@pytest.mark.parametrize("site", IN_PLACE_SITES[1:], ids=SITE_IDS[1:])
def test_in_place_ticket_rewrite_writes_the_same_bytes_as_write_text(tmp_path, monkeypatch, readback_line, site):
    new_dir, old_dir = tmp_path / "new", tmp_path / "old"
    written_new = site(_ticket(_queue(new_dir))).read_bytes()
    monkeypatch.setattr(ticket_mover, "atomic_write_text", _old_write_text)
    written_old = site(_ticket(_queue(old_dir))).read_bytes()
    assert written_new == written_old
    assert written_new != SAMPLE_TICKET_LF.encode()  # the call really changed the ticket


@pytest.mark.parametrize("text", ["a\nb\n", "a\r\nb\r\n", "", "ä\n"])
def test_atomic_write_text_is_write_text(tmp_path, text):
    queue = _queue(tmp_path)
    atomic, plain = queue / "atomic.txt", queue / "plain.txt"
    atomic.write_bytes(b"old")
    routing_contract.atomic_write_text(atomic, text)
    plain.write_text(text, encoding="utf-8")
    assert atomic.read_bytes() == plain.read_bytes()
