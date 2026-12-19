# -*- coding: utf-8 -*-
"""Unit and regression tests for structured claim handoff (T-20261208-189997420)."""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import jsonschema
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

import bach_lease  # noqa: E402
import routing_contract as rc  # noqa: E402
import ticket_audit  # noqa: E402
import ticket_mover  # noqa: E402
import ticket_note  # noqa: E402
import ticket_writer  # noqa: E402
from queue_helpers import verified_queue  # noqa: E402


HANDOFF_SCHEMA_PATH = ROOT / "contracts" / "handoff" / "v1" / "ellmos.ticket.handoff.v1.schema.json"

REGISTRY = {
    "source": "fixture://systems",
    "checked_at": "2026-12-08T00:00:00Z",
    "systems": {
        "HOST-A": {"slot": "laptop", "host": "HOST-A", "active": True, "runners": ["claude", "codex"]},
        "HOST-B": {"slot": "workstation", "host": "HOST-B", "active": True, "runners": ["claude", "codex"]},
    },
}


class FixedRandom:
    def __init__(self, value: int = 123456789):
        self.value = value

    def randrange(self, *_args, **_kwargs) -> int:
        return self.value


def _make_self_slot(root: Path, *, slot: str, host: str) -> None:
    snapshots = root / "_config-state" / "snapshots"
    snapshots.mkdir(parents=True, exist_ok=True)
    (snapshots / f"{slot}.json").write_text(
        json.dumps({"host": host, "slot": slot}), encoding="utf-8"
    )
    slot_dir = root / slot
    slot_dir.mkdir(exist_ok=True)
    (slot_dir / "repos.json").write_text(
        json.dumps({"host": host, "slot": slot}), encoding="utf-8"
    )


def _make_v2_ticket(tmp_path: Path, *, folder: str = "ACTIONABLE") -> Path:
    verified_queue(tmp_path)
    path = Path(ticket_writer.create_routed_ticket(
        "Handoff contract",
        "Structured handoff regression test.",
        tickets_dir=tmp_path,
        registry_snapshot=REGISTRY,
        ticket_kind="normal",
        target_kind="grouped",
        targets=["HOST-A", "HOST-B"],
        today="2026-12-08",
        rng=FixedRandom(),
    ))
    dest = tmp_path / folder
    dest.mkdir(exist_ok=True)
    moved = dest / path.name
    path.rename(moved)
    return moved


def _make_legacy_ticket(
    tmp_path: Path,
    *,
    name: str = "T-20261208-222222222.HOST-A.txt",
    eol: str = "\n",
    bom: bool = False,
    extra_fields: str = "",
    verlauf_lines: tuple[str, ...] = ("2026-12-08 | worker@HOST-A | Step 1 complete",),
    include_delegation: bool = True,
) -> Path:
    verified_queue(tmp_path)
    actionable = tmp_path / "ACTIONABLE"
    actionable.mkdir(exist_ok=True)
    delegation = "DELEGIERT_AN: claude-code@HOST-A\n" if include_delegation else ""
    body_verlauf = "\n".join(verlauf_lines)
    text = (
        "==============================================================\n"
        "TICKET\n"
        "==============================================================\n"
        "ID:            T-20261208-222222222\n"
        "TITEL:         Legacy Handoff Test\n"
        "ERSTELLT:      2026-12-08\n"
        "STATUS:        ACTIONABLE (seit 2026-12-08)\n"
        "PRIORITAET:    high\n"
        f"{extra_fields}"
        "\n--------------------------------------------------------------\n"
        "VERLAUF / LOG\n"
        "--------------------------------------------------------------\n"
        f"{body_verlauf}\n"
        f"{delegation}"
        "\n--------------------------------------------------------------\n"
        "LOESUNG / ERGEBNIS\n"
        "--------------------------------------------------------------\n"
        "<Vor Verschieben nach SOLVED ausfuellen.>\n"
        "==============================================================\n"
    ).replace("\n", eol)
    raw = (b"\xef\xbb\xbf" if bom else b"") + text.encode("utf-8")
    path = actionable / name
    path.write_bytes(raw)
    return path


def test_handoff_schema_and_serialization_roundtrip():
    schema = json.loads(HANDOFF_SCHEMA_PATH.read_text(encoding="utf-8"))
    validator = jsonschema.Draft202012Validator(schema)

    full = rc.build_handoff(
        previous_holder="worker@HOST-A",
        reason="lease_expired",
        worktree="C:/_Local_DEV/TEMP/wt-demo",
        branch="feat/demo",
        last_note="2026-12-08 | worker@HOST-A | Waiting for review",
        recovered_at="2026-12-08T06:50:00Z",
    )
    validator.validate(full)
    encoded = rc.serialize_handoff(full)
    assert rc.parse_handoff(encoded) == full

    minimal = rc.build_handoff(
        previous_holder="HOST-A",
        reason="released",
        recovered_at="2026-12-08T06:55:00Z",
    )
    validator.validate(minimal)
    assert minimal["worktree"] is None
    assert minimal["branch"] is None
    assert minimal["last_note"] is None

    # Backwards-compatible mapping without explicit schema field normalizes cleanly.
    legacy_shape = dict(minimal)
    legacy_shape.pop("schema")
    assert rc.validate_handoff(legacy_shape) == minimal


@pytest.mark.parametrize("bad_payload", [
    "not-json",
    {"previous_holder": "", "reason": "lease_expired", "recovered_at_utc": "2026-12-08T06:50:00Z"},
    {"previous_holder": "HOST-A", "reason": " ", "recovered_at_utc": "2026-12-08T06:50:00Z"},
    {"previous_holder": "HOST-A", "reason": "lease_expired", "recovered_at_utc": "not-a-date"},
    {"schema": "ellmos.ticket.handoff.v99", "previous_holder": "HOST-A", "reason": "x", "recovered_at_utc": "2026-12-08T06:50:00Z"},
    {"previous_holder": "HOST-A", "reason": "x", "recovered_at_utc": "2026-12-08T06:50:00Z", "unexpected": 1},
])
def test_parse_and_validate_handoff_fail_closed(bad_payload):
    with pytest.raises(rc.RoutingContractError):
        rc.parse_handoff(bad_payload)


def test_extract_last_note_ignores_comments_rules_placeholders_and_solution():
    text = (
        "ID: T-20261208-111111111\n"
        "--------------------------------------------------------------\n"
        "HISTORY / LOG\n"
        "--------------------------------------------------------------\n"
        "# template comment\n"
        "YYYY-MM-DD | actor@host | Statement — Evidence / readback.\n"
        "2026-12-08 | worker@HOST-A | Prepared patch and ran unit tests\n"
        "--------------------------------------------------------------\n"
        "SOLUTION / RESULT\n"
        "--------------------------------------------------------------\n"
        "2026-12-08 | other | Should never be treated as last VERLAUF note\n"
    )
    assert rc.extract_last_note(text) == "2026-12-08 | worker@HOST-A | Prepared patch and ran unit tests"


def test_recover_expired_claim_records_handoff_and_preserves_until_completion(tmp_path):
    path = _make_v2_ticket(tmp_path)
    claimed = rc.claim_contract(
        path,
        host="HOST-A",
        actor="claude@HOST-A",
        now="2026-12-08T06:00:00Z",
        lease_seconds=60,
    )
    ticket_note.update_ticket_note(
        claimed,
        verlauf="2026-12-08 | claude@HOST-A | Implemented parser; pausing before push",
    )

    recovered = ticket_mover.recover_expired_claim(
        claimed,
        now="2026-12-08T06:05:00Z",
        reason="lease_expired",
        worktree="C:/_Local_DEV/TEMP/wt-tm-handoff",
        branch="feat/structured-claim-handoff",
    )

    assert ".claim-" not in recovered.name
    assert rc.contract_errors(recovered, now="2026-12-08T06:05:00Z") == []
    assert not [
        finding for finding in ticket_audit.commentary_lint(tmp_path)
        if "Handoff (" in str(finding.get("text", ""))
    ]

    handoff = ticket_mover.read_handoff(recovered)
    assert handoff == {
        "schema": ticket_mover.HANDOFF_SCHEMA,
        "previous_holder": "claude@HOST-A",
        "reason": "lease_expired",
        "worktree": "C:/_Local_DEV/TEMP/wt-tm-handoff",
        "branch": "feat/structured-claim-handoff",
        "last_note": "2026-12-08 | claude@HOST-A | Implemented parser; pausing before push",
        "recovered_at_utc": "2026-12-08T06:05:00Z",
    }

    # Next claim preserves HANDOFF for the incoming worker.
    reclaimed = rc.claim_contract(
        recovered,
        host="HOST-B",
        actor="codex",
        now="2026-12-08T06:06:00Z",
    )
    assert ticket_mover.read_handoff(reclaimed) == handoff

    # Clean completion clears active HANDOFF while keeping VERLAUF history.
    rc.record_receipt(
        reclaimed,
        host="HOST-B",
        receipt={
            "signature": "sig-b",
            "status": "done",
            "executed_by": "codex",
            "actual_provider": "openai",
            "actual_model": "gpt-6.2-sol",
            "occurred_at": "2026-12-08T06:10:00Z",
            "evidence": "pytest://ok",
        },
        now="2026-12-08T06:10:00Z",
    )
    rc.record_receipt(
        rc.claim_contract(
            rc.release_contract(reclaimed, host="HOST-B", now="2026-12-08T06:11:00Z"),
            host="HOST-A",
            actor="claude",
            now="2026-12-08T06:12:00Z",
        ),
        host="HOST-A",
        receipt={
            "signature": "sig-a",
            "status": "done",
            "executed_by": "claude",
            "actual_provider": "anthropic",
            "actual_model": "opus-5.5",
            "occurred_at": "2026-12-08T06:13:00Z",
            "evidence": "pytest://ok",
        },
        now="2026-12-08T06:13:00Z",
    )
    # After clean release_contract without handoff, HANDOFF is cleared.
    assert ticket_mover.read_handoff(list((tmp_path / "ACTIONABLE").glob("*.txt"))[0]) is None


def test_corrupted_handoff_is_reported_by_contract_errors(tmp_path):
    path = _make_v2_ticket(tmp_path)
    text = path.read_text(encoding="utf-8")
    path.write_text(rc.update_fields(text, {"HANDOFF": "{not-valid-json"}), encoding="utf-8")
    errors = rc.contract_errors(path)
    assert any("invalid HANDOFF" in err for err in errors)


def test_complete_contract_clears_handoff_field(tmp_path):
    verified_queue(tmp_path)
    path = Path(ticket_writer.create_routed_ticket(
        "Single exact",
        "Complete clears handoff.",
        tickets_dir=tmp_path,
        registry_snapshot=REGISTRY,
        ticket_kind="transfer",
        target_kind="exact",
        target="HOST-B",
        primary_ticket="T-20261208-100000000",
        original_owner="HOST-A",
        receipt_to="T-20261208-100000000",
        today="2026-12-08",
        rng=FixedRandom(987654321),
    ))
    claimed_once = rc.claim_contract(
        path, host="HOST-B", actor="worker-1", now="2026-12-08T06:00:00Z", lease_seconds=60,
    )
    recovered = rc.recover_expired_claim(claimed_once, now="2026-12-08T06:02:00Z")
    assert rc.read_handoff(recovered) is not None
    reclaimed = rc.claim_contract(
        recovered, host="HOST-B", actor="worker-2", now="2026-12-08T06:03:00Z",
    )
    rc.record_receipt(
        reclaimed,
        host="HOST-B",
        receipt={
            "signature": "sig-final",
            "status": "done",
            "executed_by": "codex",
            "actual_provider": "openai",
            "actual_model": "gpt-6.2-sol",
            "occurred_at": "2026-12-08T06:04:00Z",
            "evidence": "pytest://ok",
        },
        now="2026-12-08T06:04:00Z",
    )
    solved = rc.complete_contract(
        reclaimed, host="HOST-B", solved_dir=tmp_path / "SOLVED", now="2026-12-08T06:05:00Z",
    )
    assert rc.read_handoff(solved) is None
    assert rc.contract_errors(solved) == []


def test_claim_current_host_recover_expired_preserves_crlf_bom_and_writes_handoff(tmp_path, monkeypatch):
    monkeypatch.setattr(ticket_mover.socket, "gethostname", lambda: "HOST-B")
    _make_self_slot(tmp_path, slot="workstation", host="HOST-B")
    stale_ticket = _make_legacy_ticket(
        tmp_path,
        eol="\r\n",
        bom=True,
        extra_fields="WORKTREE:      C:/_Local_DEV/TEMP/wt-old\nBRANCH:        fix/old-branch\n",
        verlauf_lines=("2026-12-08 | claude-code@HOST-A | Checked root cause in parser",),
        include_delegation=True,
    )
    stale_epoch = datetime(2026, 12, 8, 0, 0, tzinfo=timezone.utc).timestamp()
    os.utime(stale_ticket, (stale_epoch, stale_epoch))

    # Default (recover_expired=False) stays strictly fail-closed.
    with pytest.raises(ticket_mover.HostIdentityError, match="already claimed"):
        ticket_mover.claim_current_host(stale_ticket, claim_host="HOST-B", sync_root=tmp_path)

    # Dry-run previews target without mutating source.
    preview = ticket_mover.claim_current_host(
        stale_ticket,
        claim_host="HOST-B",
        sync_root=tmp_path,
        dry_run=True,
        recover_expired=True,
        reason="pid_dead",
        now="2026-12-08T08:00:00Z",
    )
    assert preview.name == "T-20261208-222222222.HOST-B.txt"
    assert stale_ticket.exists()
    assert rc.read_handoff(stale_ticket) is None

    claimed = ticket_mover.claim_current_host(
        stale_ticket,
        claim_host="HOST-B",
        sync_root=tmp_path,
        recover_expired=True,
        reason="pid_dead",
        now="2026-12-08T08:00:00Z",
    )
    assert claimed.name == "T-20261208-222222222.HOST-B.txt"
    assert not stale_ticket.exists()
    raw = claimed.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")
    assert b"\r\n" in raw and b"\n" not in raw.replace(b"\r\n", b"")

    handoff = ticket_mover.read_handoff(claimed)
    assert handoff == {
        "schema": ticket_mover.HANDOFF_SCHEMA,
        "previous_holder": "claude-code@HOST-A",
        "reason": "pid_dead",
        "worktree": "C:/_Local_DEV/TEMP/wt-old",
        "branch": "fix/old-branch",
        "last_note": "2026-12-08 | claude-code@HOST-A | Checked root cause in parser",
        "recovered_at_utc": "2026-12-08T08:00:00Z",
    }
    text = claimed.read_text(encoding="utf-8-sig")
    assert "DELEGIERT_AN:" not in text
    assert "Handoff (pid_dead): previous_holder=claude-code@HOST-A" in text
    assert ticket_audit.commentary_lint(tmp_path) == []


def test_claim_current_host_refuses_takeover_when_actively_delegated_or_lease_conflict(tmp_path, monkeypatch):
    monkeypatch.setattr(ticket_mover.socket, "gethostname", lambda: "HOST-B")
    _make_self_slot(tmp_path, slot="workstation", host="HOST-B")
    active_ticket = _make_legacy_ticket(tmp_path, include_delegation=True)
    fresh_now = datetime(2026, 12, 8, 8, 0, tzinfo=timezone.utc)
    os.utime(active_ticket, (fresh_now.timestamp(), fresh_now.timestamp()))

    with pytest.raises(ticket_mover.HostIdentityError, match="actively delegated"):
        ticket_mover.claim_current_host(
            active_ticket,
            claim_host="HOST-B",
            sync_root=tmp_path,
            recover_expired=True,
            now=fresh_now,
        )
    assert active_ticket.exists()

    # Even when file marker is stale, a 409 BACH lease conflict fails closed.
    stale_epoch = datetime(2026, 12, 8, 0, 0, tzinfo=timezone.utc).timestamp()
    os.utime(active_ticket, (stale_epoch, stale_epoch))
    before = active_ticket.read_bytes()

    def raise_conflict(*_args, **_kwargs):
        raise bach_lease.LeaseConflictError("409 held by HOST-A", holder="ticket-master@HOST-A")

    monkeypatch.setattr(ticket_mover.bach_lease, "claim_lease_status", raise_conflict)
    with pytest.raises(bach_lease.LeaseConflictError):
        ticket_mover.claim_current_host(
            active_ticket,
            claim_host="HOST-B",
            sync_root=tmp_path,
            recover_expired=True,
            now=fresh_now,
        )
    assert active_ticket.read_bytes() == before


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("mtime", [0, 1796716800, 1796717100], ids=["unknown", "fresh", "future"])
def test_legacy_recovery_refuses_unproven_age_before_lease(tmp_path, monkeypatch, dry_run, mtime):
    monkeypatch.setattr(ticket_mover.socket, "gethostname", lambda: "HOST-B")
    _make_self_slot(tmp_path, slot="workstation", host="HOST-B")
    ticket = _make_legacy_ticket(tmp_path, include_delegation=False)
    os.utime(ticket, (mtime, mtime))
    before = ticket.read_bytes()
    monkeypatch.setattr(ticket_mover, "_lease_take", lambda *_: pytest.fail("fresh claim reached the lease"))
    with pytest.raises(ticket_mover.HostIdentityError, match="fresh|unverified"):
        ticket_mover.claim_current_host(ticket, claim_host="HOST-B", sync_root=tmp_path,
                                       recover_expired=True, now="2026-12-08T08:00:00Z", dry_run=dry_run)
    assert ticket.read_bytes() == before
    assert not ticket.with_name(ticket.name.replace("HOST-A", "HOST-B")).exists()


@pytest.mark.parametrize("modify_bytes", [False, True])
def test_legacy_recovery_refuses_source_changes_during_lease(tmp_path, monkeypatch, modify_bytes):
    monkeypatch.setattr(ticket_mover.socket, "gethostname", lambda: "HOST-B")
    _make_self_slot(tmp_path, slot="workstation", host="HOST-B")
    ticket = _make_legacy_ticket(tmp_path, include_delegation=False)
    stale = datetime(2026, 12, 8, 0, tzinfo=timezone.utc).timestamp()
    fresh = datetime(2026, 12, 8, 8, tzinfo=timezone.utc).timestamp()
    os.utime(ticket, (stale, stale))
    current = ticket.read_bytes()
    if modify_bytes:
        current += b"Resume was recorded while checking the lease.\n"
    released = []

    def renew_during_lease(source, *_):
        if modify_bytes:
            source.write_bytes(current)
        os.utime(source, (fresh, fresh))
        return True, None

    monkeypatch.setattr(ticket_mover, "_lease_take", renew_during_lease)
    monkeypatch.setattr(ticket_mover, "_lease_warn", lambda *args, **kwargs: released.append((args, kwargs)))
    with pytest.raises(ticket_mover.HostIdentityError, match="changed"):
        ticket_mover.claim_current_host(ticket, claim_host="HOST-B", sync_root=tmp_path,
                                       recover_expired=True, now="2026-12-08T08:00:00Z")
    assert released == [((ticket.name, "return"), {"reason_code": "ticket_claim_rollback"})]
    assert ticket.read_bytes() == current
    assert ticket.stat().st_mtime == fresh
    assert not ticket.with_name(ticket.name.replace("HOST-A", "HOST-B")).exists()


def test_legacy_recovery_checks_original_after_exclusive_target_write(tmp_path, monkeypatch):
    monkeypatch.setattr(ticket_mover.socket, "gethostname", lambda: "HOST-B")
    _make_self_slot(tmp_path, slot="workstation", host="HOST-B")
    source = _make_legacy_ticket(tmp_path, include_delegation=False)
    target = source.with_name(source.name.replace("HOST-A", "HOST-B"))
    stale = datetime(2026, 12, 8, 0, tzinfo=timezone.utc).timestamp()
    fresh = datetime(2026, 12, 8, 8, tzinfo=timezone.utc).timestamp()
    os.utime(source, (stale, stale))
    original = source.read_bytes()
    read_bytes = Path.read_bytes
    renewed = []

    def renew_on_target_verification(path):
        data = read_bytes(path)
        if path == target:
            assert read_bytes(source) == original
            os.utime(source, (fresh, fresh))
            renewed.append(True)
        return data

    monkeypatch.setattr(Path, "read_bytes", renew_on_target_verification)
    monkeypatch.setattr(ticket_mover, "_lease_take", lambda *_: (False, None))
    with pytest.raises(ticket_mover.HostIdentityError, match="changed"):
        ticket_mover.claim_current_host(source, claim_host="HOST-B", sync_root=tmp_path,
                                       recover_expired=True, now="2026-12-08T08:00:00Z")
    assert renewed == [True]
    assert source.read_bytes() == original
    assert source.stat().st_mtime == fresh
    assert not target.exists()


def test_claim_contract_current_host_recover_expired_and_cli_json(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(ticket_mover.socket, "gethostname", lambda: "HOST-B")
    _make_self_slot(tmp_path, slot="workstation", host="HOST-B")
    path = _make_v2_ticket(tmp_path)
    claimed_a = rc.claim_contract(
        path,
        host="HOST-A",
        actor="claude@HOST-A",
        now="2026-12-08T06:00:00Z",
        lease_seconds=60,
    )
    ticket_note.update_ticket_note(
        claimed_a,
        verlauf="2026-12-08 | claude@HOST-A | Paused after schema draft",
    )

    # Preview via recover_expired=True dry_run
    preview = ticket_mover.claim_contract_current_host(
        claimed_a,
        claim_host="HOST-B",
        sync_root=tmp_path,
        actor="codex@HOST-B",
        dry_run=True,
        recover_expired=True,
        now="2026-12-08T06:05:00Z",
    )
    assert preview.name.endswith(".claim-HOST-B.txt")
    assert claimed_a.exists()

    # CLI --recover-expired-claim --json
    code_rec = ticket_mover._cli([
        "--recover-expired-claim", str(claimed_a),
        "--reason", "lease_expired",
        "--worktree", "C:/_Local_DEV/TEMP/wt-a",
        "--branch", "feat/a",
        "--json",
    ])
    assert code_rec == 0
    rec_payload = json.loads(capsys.readouterr().out)
    recovered = Path(rec_payload["path"])
    assert rec_payload["operation"] == "recover_expired_claim"
    assert rec_payload["handoff"]["previous_holder"] == "claude@HOST-A"
    assert rec_payload["handoff"]["worktree"] == "C:/_Local_DEV/TEMP/wt-a"
    assert rec_payload["handoff"]["branch"] == "feat/a"
    assert rec_payload["handoff"]["last_note"] == "2026-12-08 | claude@HOST-A | Paused after schema draft"

    # CLI --claim-contract-current-host --json surfaces the preserved handoff.
    code_claim = ticket_mover._cli([
        "--claim-contract-current-host", str(recovered),
        "--host", "HOST-B",
        "--sync-root", str(tmp_path),
        "--agent", "codex@HOST-B",
        "--json",
    ])
    assert code_claim == 0
    claim_payload = json.loads(capsys.readouterr().out)
    assert Path(claim_payload["path"]).name.endswith(".claim-HOST-B.txt")
    assert claim_payload["handoff"] == rec_payload["handoff"]


def test_cli_claim_current_host_recover_expired_json(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(ticket_mover.socket, "gethostname", lambda: "HOST-B")
    _make_self_slot(tmp_path, slot="workstation", host="HOST-B")
    stale_ticket = _make_legacy_ticket(tmp_path, include_delegation=False)
    stale_epoch = stale_ticket.stat().st_mtime - (ticket_mover.DELEGATION_STALE_AFTER_HOURS + 1) * 3600
    os.utime(stale_ticket, (stale_epoch, stale_epoch))

    code = ticket_mover._cli([
        "--claim-current-host", str(stale_ticket),
        "--host", "HOST-B",
        "--sync-root", str(tmp_path),
        "--recover-expired",
        "--reason", "stale_claim",
        "--branch", "fix/legacy",
        "--json",
    ])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["operation"] == "claim_current_host"
    assert Path(payload["path"]).name == "T-20261208-222222222.HOST-B.txt"
    assert payload["handoff"]["previous_holder"] == "HOST-A"
    assert payload["handoff"]["reason"] == "stale_claim"
    assert payload["handoff"]["branch"] == "fix/legacy"
    assert payload["handoff"]["last_note"] == "2026-12-08 | worker@HOST-A | Step 1 complete"


def test_release_contract_with_explicit_reason_and_workspace_tokens(tmp_path):
    path = _make_v2_ticket(tmp_path)
    claimed = rc.claim_contract(
        path,
        host="HOST-A",
        actor="claude",
        now="2026-12-08T06:00:00Z",
        lease_seconds=3600,
    )
    ticket_note.update_ticket_note(
        claimed,
        verlauf='2026-12-08 | claude@HOST-A | Paused work worktree="C:/wt/a" branch=feat/token-hint',
    )
    released = rc.release_contract(
        claimed,
        host="HOST-A",
        now="2026-12-08T06:10:00Z",
        reason="released",
    )
    handoff = rc.read_handoff(released)
    assert handoff == {
        "schema": rc.HANDOFF_SCHEMA,
        "previous_holder": "claude@HOST-A",
        "reason": "released",
        "worktree": "C:/wt/a",
        "branch": "feat/token-hint",
        "last_note": '2026-12-08 | claude@HOST-A | Paused work worktree="C:/wt/a" branch=feat/token-hint',
        "recovered_at_utc": "2026-12-08T06:10:00Z",
    }


def test_claim_current_host_preserves_existing_handoff_on_unclaimed_ticket(tmp_path, monkeypatch):
    monkeypatch.setattr(ticket_mover.socket, "gethostname", lambda: "HOST-B")
    _make_self_slot(tmp_path, slot="workstation", host="HOST-B")
    handoff = rc.build_handoff(
        previous_holder="worker@HOST-A",
        reason="lease_expired",
        branch="feat/prev",
        recovered_at="2026-12-08T05:00:00Z",
    )
    unclaimed = _make_legacy_ticket(
        tmp_path,
        name="T-20261208-222222222.txt",
        extra_fields=f"HANDOFF:       {rc.serialize_handoff(handoff)}\n",
        include_delegation=False,
    )
    claimed = ticket_mover.claim_current_host(
        unclaimed, claim_host="HOST-B", sync_root=tmp_path
    )
    assert claimed.name == "T-20261208-222222222.HOST-B.txt"
    assert ticket_mover.read_handoff(claimed) == handoff


def test_cli_recover_expired_claim_refuses_non_expired_and_mutual_exclusion(tmp_path, capsys):
    path = _make_v2_ticket(tmp_path)
    claimed = rc.claim_contract(
        path,
        host="HOST-A",
        actor="worker@HOST-A",
        now="2099-01-01T00:00:00Z",
        lease_seconds=3600,
    )
    code = ticket_mover._cli([
        "--recover-expired-claim", str(claimed),
        "--json",
    ])
    assert code == 1
    err_payload = json.loads(capsys.readouterr().out)
    assert "not expired" in err_payload["error"]

    with pytest.raises(SystemExit) as excinfo:
        ticket_mover._cli([
            "--recover-expired-claim", str(claimed),
            "--claim-current-host", str(claimed),
            "--host", "HOST-A",
            "--sync-root", str(tmp_path),
        ])
    assert excinfo.value.code == 2
