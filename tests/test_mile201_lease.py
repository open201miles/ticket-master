"""Synthetic device and ticket fixtures for the opt-in local mile201 adapter."""

from __future__ import annotations

import json
import sys
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

import bach_lease as lease  # noqa: E402
import mile201_lease as local  # noqa: E402
import routing_contract as routing  # noqa: E402
import ticket_mover as mover  # noqa: E402
import ticket_note  # noqa: E402
from queue_helpers import verified_queue  # noqa: E402

KEY = "T-20261201-777"
TOKEN = "fixture-device-only"
SESSION = "TICKET_MASTER_LEASE_SESSION"


def receipt(key=KEY, **changes):
    return {
        "resource": key, "state": "active", "mine": True, "owner": "ab" * 6, "fence": 3,
        "lease_id": "bc" * 16, "issued_at": 2000, "server_now": 2000, "expires_at": 2060,
        **changes,
    }


class Host:
    def __init__(self):
        self.calls = []
        self.reply = None
        self.fence = 3
        self.now = self.issued = 1796113800
        self.ttl = 60

    def __call__(self, port, path, token, payload, timeout):
        assert port == 9123 and token == TOKEN
        key = path.split("/")[3]
        self.calls.append((path, payload))
        if self.reply is not None:
            return self.reply
        if path.endswith("/release"):
            return 200, {"resource": key, "state": "released", "fence": self.fence}
        if not path.endswith("/renew"):
            self.issued, self.ttl = self.now, payload["ttl_seconds"]
        return 200, receipt(key, fence=self.fence, issued_at=self.issued, server_now=self.now,
                            expires_at=self.now + self.ttl)


def settings(tmp_path):
    return {"bach_lease": {
        "enabled": True, "backend": "mile201", "lead_url": "http://127.0.0.1:9123",
        "fail_open": True, "ttl_seconds": 60, "state_file": str(tmp_path / "cache.json"),
    }}


@pytest.fixture
def native(monkeypatch, tmp_path):
    data = settings(tmp_path)
    host = Host()
    monkeypatch.setattr(lease, "load_config", lambda config=None, orig=lease.load_config:
                        orig(data if config is None else config))
    monkeypatch.setattr(lease, "_urllib_transport", lambda *args: pytest.fail("unexpected legacy request"))
    monkeypatch.setattr(mover.socket, "gethostname", lambda: "HOST-A")
    monkeypatch.setenv("TICKET_MASTER_MILE201_TOKEN", TOKEN)
    monkeypatch.setenv(SESSION, "first local session")
    monkeypatch.setattr(local, "_post", host)
    queue = verified_queue(tmp_path / "tickets")
    monkeypatch.setenv("TICKET_MASTER_TICKETS_DIR", str(queue))
    (queue / "ACTIONABLE").mkdir(exist_ok=True)
    (queue / "SOLVED").mkdir(exist_ok=True)
    ticket = queue / "ACTIONABLE" / f"{KEY}.txt"
    ticket.write_text("TICKET\nTITEL: Keep this private\nSTATUS: ACTIONABLE\n", encoding="utf-8")
    for record in ("_config-state/snapshots/laptop.json", "laptop/repos.json"):
        path = tmp_path / record
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"host": "HOST-A", "slot": "laptop"}), encoding="utf-8")
    return SimpleNamespace(
        cfg=lease.load_config(), lead=host, path=ticket, queue=queue, root=tmp_path, data=data,
        claim=lambda path=ticket, **kw: mover.claim_current_host(path, claim_host="HOST-A", sync_root=tmp_path, **kw),
    )


def test_claim_renew_complete_minimal_wire_contract(native):
    n = native
    assert n.claim(dry_run=True).name.endswith(".HOST-A.txt") and not n.lead.calls
    owned = n.claim()
    assert n.lead.calls[0] == (f"/api/tasks/{KEY}/lease", {"ttl_seconds": 60})
    cached = lease.load_state(n.cfg)[KEY]
    assert lease.has_lease_capability(cached)
    assert all(term not in json.dumps(cached) for term in (TOKEN, "first local session", "Keep this private"))
    assert n.claim(owned) == owned
    ticket_note.update_ticket_note(owned, verlauf="Progress with private details")
    assert mover._cli(["--renew-leases", "--host", "HOST-A", "--tickets-dir", str(n.queue)]) == 0
    assert n.lead.calls[-1] == (f"/api/tasks/{KEY}/lease/renew", {"lease_id": "bc" * 16, "fence": 3})
    target = mover.move_ticket(owned, n.queue / "SOLVED", release_claim=True)
    assert target.is_file() and "private details" in target.read_text(encoding="utf-8")
    assert n.lead.calls[-1] == (f"/api/tasks/{KEY}/lease/release", {"lease_id": "bc" * 16, "fence": 3})
    assert not lease.load_state(n.cfg)
    assert all(set(body) == {"lease_id", "fence"} for _, body in n.lead.calls[1:])
    assert "bc" * 16 not in target.read_text(encoding="utf-8")


@pytest.mark.parametrize("endpoint", [
    "https://127.0.0.1:8123/", "http://localhost:8123", "http://[::1]:8123",
    "http://127.0.0.1:8123/foo", "http://127.0.0.1:99999", "http://127.0.0.1:80@host.invalid",
    "http://0.0.0.0:8123", "http://127.0.0.2:8123", "http://127.0.0.1:8123?k=x",
])
def test_local_address_is_exact(native, endpoint):
    native.data["bach_lease"]["lead_url"] = endpoint
    with pytest.raises(lease.LeaseUnavailableError):
        native.claim()
    assert native.path.is_file() and not native.lead.calls


@pytest.mark.parametrize("status", [307, 401, 403, 404, 409, 422, 503])
def test_no_fallback_or_echo_on_failure(native, status, capsys):
    native.lead.reply = status, {"detail": TOKEN}
    with pytest.raises(lease.LeaseConflictError if status == 409 else lease.LeaseUnavailableError) as err:
        native.claim()
    assert TOKEN not in str(err.value) + str(capsys.readouterr())
    assert native.path.is_file() and not lease.load_state(native.cfg)


def test_no_legacy_credentials_and_explicit_session_required(native, monkeypatch):
    cfg = lease.load_config({"bach_lease": {**lease.DEFAULT_CONFIG, "enabled": True,
                                           "backend": "mile201", "keyring_service": "old"}})
    assert not cfg["keyring_service"] and not cfg["fail_open"]
    assert cfg["token_env"] == "TICKET_MASTER_MILE201_TOKEN"
    assert cfg["state_file"] != lease.DEFAULT_CONFIG["state_file"]
    monkeypatch.delenv("TICKET_MASTER_MILE201_TOKEN")
    monkeypatch.setenv("TICKET_MASTER_BACH_TOKEN", TOKEN)
    with pytest.raises(lease.LeaseUnavailableError, match="token"):
        native.claim()
    for name in (SESSION, "CODEX_THREAD_ID", "CLAUDE_CODE_SESSION_ID"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(lease.LeaseUnavailableError, match=SESSION):
        native.claim()
    assert not native.lead.calls and native.path.is_file()


def test_second_session_cannot_renew_edit_move_release_or_backfill(native, monkeypatch):
    owned = native.claim()
    before = owned.read_bytes()
    count = len(native.lead.calls)
    monkeypatch.setenv(SESSION, "second session, same device")
    for action in (lambda: native.claim(owned), lambda: mover.release_claim(owned),
                   lambda: mover.move_ticket(owned, native.queue / "SOLVED"),
                   lambda: ticket_note.update_ticket_note(owned, verlauf="unrelated"),
                   lambda: mover.mark_delegated(owned, "other")):
        with pytest.raises(lease.LeaseConflictError):
            action()
    assert lease.renew_leases(only=KEY)[0][1] is False
    assert lease.renew_leases() == []
    assert lease.release_lease(owned.name, "return") is not None
    assert mover.maintain_lease_cache(native.queue, host="HOST-A") == []
    assert mover.backfill_leases(native.queue, host="HOST-A")[0][1] == "FAILED"
    assert len(native.lead.calls) == count
    assert owned.read_bytes() == before and KEY in lease.load_state(native.cfg)


@pytest.mark.parametrize("axis", ["time", "monotonic"])
@pytest.mark.parametrize("delta", [-2, 60])
def test_clock_limit_never_reacquires(native, monkeypatch, axis, delta):
    owned = native.claim()
    count = len(native.lead.calls)
    now = getattr(local.time, axis)()
    monkeypatch.setattr(local, "time", SimpleNamespace(**{
        key: (lambda: now + delta) if key == axis else getattr(local.time, key)
        for key in ("time", "monotonic")
    }))
    assert not lease.renew_leases(only=KEY)[0][1]
    with pytest.raises(lease.LeaseConflictError):
        mover.release_claim(owned)
    assert owned.is_file() and len(native.lead.calls) == count
    native.lead.fence += 1
    assert native.claim(owned) == owned
    assert lease.load_state(native.cfg)[KEY]["fence"] == 4


def test_offline_or_lost_lease_blocks_work_before_a_note_or_rename(native):
    owned = native.claim()
    before = owned.read_bytes()
    for response in ((503, {}), (409, {})):
        native.lead.reply = response
        with pytest.raises(lease.LeaseError):
            ticket_note.update_ticket_note(owned, verlauf="new line")
        with pytest.raises(lease.LeaseError):
            mover.release_claim(owned)
        assert owned.read_bytes() == before
    assert all(path.endswith("renew") for path, _ in native.lead.calls[1:])


@pytest.mark.parametrize("changes", [
    {"fence": True}, {"mine": 1}, {"resource": KEY + "1"}, {"state": "expired"},
    {"issued_at": 2001}, {"server_now": "2000"}, {"expires_at": 2061},
    {"lease_id": "not-a-proof"}, {"owner": "wrong"},
])
def test_bad_claim_reply_never_renames_or_saves(native, changes):
    native.lead.reply = 200, receipt(**changes)
    with pytest.raises(lease.LeaseUnavailableError):
        native.claim()
    assert native.path.is_file() and not lease.load_state(native.cfg)


def test_late_changed_renewal_or_unconfirmed_release_retains_original(native):
    owned = native.claim()
    original = lease.load_state(native.cfg)
    native.lead.reply = 200, receipt(lease_id="dd" * 16)
    assert not lease.renew_leases(only=KEY)[0][1]
    native.lead.reply = 200, {"resource": KEY, "state": "released", "fence": 99}
    assert lease.release_lease(owned.name, "return") is not None
    assert lease.clean_inactive_lease(KEY, "done")[0] == "error"
    assert lease.load_state(native.cfg) == {KEY: {**original[KEY], "release_pending": True}}
    native.lead.reply = None
    assert lease.clean_inactive_lease(KEY, "done")[0] == "released"
    assert not lease.load_state(native.cfg)


def test_legacy_or_corrupt_cache_is_preserved(native):
    path = Path(native.cfg["state_file"])
    for content in ("[]", "{", json.dumps({KEY: {"task_id": 41}})):
        path.write_text(content, encoding="utf-8")
        with pytest.raises(lease.LeaseUnavailableError):
            native.claim()
        assert path.read_text(encoding="utf-8") == content
    assert not native.lead.calls


def test_stale_cache_operation_does_not_replace_a_newer_renewal(native):
    native.claim()
    old = lease.load_state(native.cfg)[KEY]
    assert lease.renew_leases(only=KEY)[0][1]
    assert not lease._update_cache_entry(native.cfg, KEY, old, None)
    assert KEY in lease.load_state(native.cfg)


def test_rollback_releases_only_a_new_claim(native, monkeypatch):
    def fail(*args, **kwargs):
        raise mover.TicketCollisionError("collision")

    monkeypatch.setattr(mover, "move_ticket", fail)
    with pytest.raises(mover.TicketCollisionError):
        native.claim()
    assert native.path.exists() and not lease.load_state(native.cfg)
    assert native.lead.calls[-1][0].endswith("/release")
    assert lease.claim_lease(native.path, host="HOST-A")
    with pytest.raises(mover.TicketCollisionError):
        native.claim()
    assert native.lead.calls[-1][0].endswith("/renew")
    assert KEY in lease.load_state(native.cfg)


def v2_ticket(native):
    import ticket_writer

    registry = {"source": "fixture://systems", "checked_at": "2026-12-01T00:00:00Z", "systems": {
        "HOST-A": {"slot": "laptop", "host": "HOST-A", "active": True, "runners": ["codex"]},
        "HOST-B": {"slot": "other", "host": "HOST-B", "active": True, "runners": ["codex"]},
    }}
    original = Path(ticket_writer.create_routed_ticket(
        "Sort records", "Synthetic ticket", tickets_dir=native.queue, registry_snapshot=registry,
        ticket_kind="normal", target_kind="grouped", targets=["HOST-A", "HOST-B"], today="2026-12-01",
    ))
    return original.rename(native.queue / "ACTIONABLE" / original.name)


def test_refusal_precedes_recovery_of_expired_v2_ticket(native, monkeypatch):
    ticket = v2_ticket(native)
    with monkeypatch.context() as old:
        old.setattr(lease, "load_config", lambda *args: {"enabled": False})
        foreign = routing.claim_contract(ticket, host="HOST-B", actor="codex@HOST-B",
                                         now="2026-12-01T06:00:00Z", lease_seconds=60)
    before = foreign.read_bytes()
    options = dict(claim_host="HOST-A", actor="codex@HOST-A", sync_root=native.root,
                   now="2026-12-01T08:30:00Z", recover_expired=True)
    native.lead.reply = 409, {}
    with pytest.raises(lease.LeaseConflictError):
        mover.claim_contract_current_host(foreign, **options)
    assert foreign.read_bytes() == before and not ticket.exists()
    native.lead.reply = None
    own = mover.claim_contract_current_host(foreign, **options)
    assert mover.claim_suffix(own.name) == "HOST-A"
    assert mover.release_claim(own).exists()
    assert not lease.load_state(native.cfg)


@pytest.mark.parametrize("kind", ["ok", "redirect", "duplicate", "oversize", "not-json"])
def test_real_local_http_transport(tmp_path, monkeypatch, kind):
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            data = self.rfile.read(int(self.headers["Content-Length"]))
            seen.append((self.path, self.headers.get("Authorization"), json.loads(data)))
            self.send_response(307 if kind == "redirect" else 200)
            if kind == "redirect":
                self.send_header("Location", "/elsewhere")
            self.end_headers()
            doc = json.dumps(receipt())
            if kind == "duplicate":
                doc = '{"fence": 3,' + doc[1:]
            if kind == "oversize":
                doc = doc + " " * 4097
            self.wfile.write(b"!" if kind == "not-json" else doc.encode())

        def log_message(self, *args):
            pass

    monkeypatch.setenv(SESSION, "local test")
    cfg = lease.load_config(settings(tmp_path))
    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        cfg["lead_url"] = f"http://127.0.0.1:{server.server_port}/"
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        try:
            client = local.Mile201LeaseClient(cfg, host="HOST-A", token_provider=lambda host: TOKEN)
            if kind == "ok":
                assert client.acquire(KEY, "example")["fence"] == 3
            else:
                with pytest.raises(lease.LeaseUnavailableError):
                    client.acquire(KEY, "example")
                assert not lease.load_state(cfg)
        finally:
            server.shutdown()
            thread.join(timeout=5)
    assert seen == [(f"/api/tasks/{KEY}/lease", "Bearer " + TOKEN, {"ttl_seconds": 60})]


def claim_v2(native, source):
    return mover.claim_contract_current_host(source, claim_host="HOST-A", actor="codex@HOST-A",
                                            sync_root=native.root, now="2026-12-01T08:30:00Z")


@pytest.mark.parametrize("cut", [1, 2])
def test_v2_contact_failure_cannot_leave_a_half_claim(native, monkeypatch, cut):
    path = v2_ticket(native)
    before = path.read_bytes()
    renewals = 0

    def fail_once(port, endpoint, *args):
        nonlocal renewals
        if endpoint.endswith("/renew"):
            renewals += 1
            if renewals == cut:
                return 503, {}
        return native.lead(port, endpoint, *args)

    monkeypatch.setattr(local, "_post", fail_once)
    try:
        owned = claim_v2(native, path)
    except lease.LeaseError:
        assert path.exists() and path.read_bytes() == before
        assert not lease.load_state(native.cfg)
    else:
        assert not path.exists()
        assert routing.load_contract(owned).fields["CLAIMED_BY_HOST"] == "HOST-A"
        assert lease.ticket_id_of(owned.name) in lease.load_state(native.cfg)
    assert len(list(path.parent.glob(path.name.split(".")[0] + ".*"))) == 1


@pytest.mark.parametrize("folder", ["BLOCKED", "WAITING", "PARKED", "USER"])
def test_historical_suffix_does_not_block_reactivation(native, folder, monkeypatch):
    monkeypatch.setattr(mover, "_decision_readback_gate", lambda *args: None)
    owned = native.claim()
    parked = mover.move_ticket(owned, native.queue / folder)
    assert mover.claim_suffix(parked.name) == "HOST-A" and not lease.load_state(native.cfg)
    count = len(native.lead.calls)
    assert mover.move_ticket(parked, native.queue / "ACTIONABLE") == native.path
    assert native.path.is_file() and len(native.lead.calls) == count


def test_released_file_is_never_renewed_after_failed_release(native, monkeypatch):
    owned = native.claim()

    def fail_release(port, endpoint, *args):
        if endpoint.endswith("/release"):
            return 503, {}
        return native.lead(port, endpoint, *args)

    monkeypatch.setattr(local, "_post", fail_release)
    assert mover.release_claim(owned) == native.path
    assert KEY in lease.load_state(native.cfg)
    monkeypatch.setattr(local, "_post", native.lead)
    native.lead.calls.clear()
    lease.renew_leases(only=KEY)
    mover._cli(["--renew-leases", "--host", "HOST-A", "--tickets-dir", str(native.queue)])
    assert [endpoint.rsplit("/", 1)[1] for endpoint, _ in native.lead.calls] == ["release"]
    assert not lease.load_state(native.cfg)


def clocked_v2(native, monkeypatch):
    native.data["bach_lease"]["ttl_seconds"] = 1800
    now = lambda: datetime.fromtimestamp(native.lead.now, timezone.utc)  # noqa: E731
    original = routing._utc
    monkeypatch.setattr(routing, "_utc", lambda v=None: original(v or now()))
    monkeypatch.setattr(mover, "_utc", routing._utc)
    monkeypatch.setattr(local, "time", SimpleNamespace(time=lambda: native.lead.now, monotonic=lambda: native.lead.now))
    ticket = v2_ticket(native)
    owned = claim_v2(native, ticket)
    return ticket, owned


def deadline(path):
    return int(routing._utc(routing.load_contract(path).fields["CLAIM_LEASE_UNTIL"]).timestamp())


@pytest.mark.parametrize("delay", [1801, 3601])
def test_expired_v2_can_be_recovered_only_through_a_fresh_claim(native, monkeypatch, delay):
    ticket, owned = clocked_v2(native, monkeypatch)
    native.lead.now += delay
    before = owned.read_bytes()
    with pytest.raises(lease.LeaseError):
        mover.release_claim(owned)
    native.lead.reply = 409, {}
    assert mover._cli(["--recover-expired-claim", str(owned)]) == 1
    assert owned.read_bytes() == before
    native.lead.reply = None
    native.lead.fence += 1
    assert mover._cli(["--recover-expired-claim", str(owned)]) == 0
    assert ticket.exists() and not owned.exists()
    assert native.lead.calls[-1][0].endswith("/release")
    assert not lease.load_state(native.cfg)


def test_confirmed_heartbeat_keeps_api_and_v2_deadlines_together(native, monkeypatch):
    ticket, owned = clocked_v2(native, monkeypatch)
    assert deadline(owned) == native.lead.now + 1800
    native.lead.now += 1200
    ticket_note.update_ticket_note(owned, verlauf="Checkpoint")
    assert deadline(owned) == native.lead.now + 1800
    native.lead.now += 1200
    assert mover._cli(["--renew-leases", "--host", "HOST-A", "--tickets-dir", str(native.queue)]) == 0
    assert deadline(owned) == native.lead.now + 1800
    native.lead.now += 1201
    assert routing.record_receipt(owned, host="HOST-A", receipt={
        "signature": "fixture", "status": "done", "executed_by": "codex",
        "actual_provider": "stub", "actual_model": "local", "occurred_at": routing.utc_text(),
        "evidence": "tested",
    })
    assert mover.release_claim(owned) == ticket
    assert not lease.load_state(native.cfg)


@pytest.mark.parametrize("spelling", ["host-a", "Host-A"])
def test_claim_renew_release_with_local_hostname_spelling(native, monkeypatch, spelling):
    monkeypatch.setattr(mover.socket, "gethostname", lambda: spelling + ".local")
    snapshot = native.root / "_config-state/snapshots/laptop.json"
    snapshot.write_text(json.dumps({"host": spelling, "slot": "laptop"}), encoding="utf-8")
    owned = native.claim()
    assert mover.claim_suffix(owned.name) == spelling
    assert lease.load_state(native.cfg)[KEY]["worker_id"] == "ticket-master@HOST-A"
    native.lead.now += 3
    assert mover._cli(["--renew-leases", "--host", "HOST-A", "--sync-root", str(native.root),
                       "--tickets-dir", str(native.queue)]) == 0
    assert native.lead.calls[-1][0].endswith("/renew")
    assert lease.load_state(native.cfg)[KEY]["expires_at"] == native.lead.now + 60
    assert mover._cli(["--release-session", "--host", spelling, "--tickets-dir", str(native.queue)]) == 0
    assert native.path.is_file() and not lease.load_state(native.cfg)


def test_same_session_receipt_cannot_renew_a_different_file_claim(native):
    claimed = native.claim()
    moved = claimed.rename(claimed.with_name(f"{KEY}.HOST-B.txt"))
    count = len(native.lead.calls)
    assert mover._cli(["--renew-leases", "--host", "HOST-A", "--tickets-dir", str(native.queue)]) == 1
    assert moved.is_file() and len(native.lead.calls) == count


@pytest.mark.parametrize("operation", ["delegate", "move", "release", "rewrite", "note"])
@pytest.mark.parametrize("v2", [False, True])
def test_concurrent_write_during_contact_is_not_lost(native, monkeypatch, v2, operation):
    owned = claim_v2(native, v2_ticket(native)) if v2 else native.claim()
    before = owned.read_bytes()
    text, digest = routing.read_for_update(owned)
    concurrent = before + b"\nExternal writer during contact\n"

    def interleave(port, path, *args):
        if path.endswith("/renew"):
            owned.write_bytes(concurrent)
        return native.lead(port, path, *args)

    monkeypatch.setattr(local, "_post", interleave)
    with pytest.raises(routing.StaleContentError):
        if operation == "delegate":
            mover.mark_delegated(owned, "reviewer")
        elif operation == "move":
            mover.move_ticket(owned, native.queue / "SOLVED", expected_hash=digest)
        elif operation == "release":
            mover.release_claim(owned)
        elif operation == "note":
            ticket_note.update_ticket_note(owned, verlauf="Checkpoint")
        else:
            routing.atomic_rewrite_if_unchanged(owned, text + "own write\n", digest)
    assert owned.read_bytes() == concurrent
    assert not list((native.queue / "SOLVED").glob("T-*.txt"))
    assert not any(path.endswith("/release") for path, _ in native.lead.calls)


@pytest.mark.parametrize("problem", ["suffix", "contract", "duplicate", "missing-suffix"])
@pytest.mark.parametrize("operation", ["delegate", "note", "release", "move", "rewrite", "renew"])
def test_verify_file_owner_and_unique_location_before_each_write(native, problem, operation):
    owned = claim_v2(native, v2_ticket(native)) if problem == "contract" else native.claim()
    if problem == "contract":
        text = routing.update_fields(owned.read_text(encoding="utf-8"), {"CLAIMED_BY_HOST": "HOST-B"})
        owned.write_text(text, encoding="utf-8")
    elif problem == "duplicate":
        (native.queue / "SOLVED" / (KEY + ".HOST-B.txt")).write_bytes(owned.read_bytes())
    else:
        suffix = ".HOST-B.txt" if problem == "suffix" else ".txt"
        owned = owned.rename(owned.with_name(KEY + suffix))
    before = owned.read_bytes()
    count = len(native.lead.calls)
    if operation == "renew":
        assert mover._cli(["--renew-leases", "--host", "HOST-A", "--tickets-dir", str(native.queue)]) == 1
    elif operation == "release" and problem == "missing-suffix":
        assert mover.release_claim(owned) == owned  # already unclaimed, no side effects
    else:
        with pytest.raises((lease.LeaseConflictError, routing.ClaimDeniedError, mover.TicketCollisionError)):
            if operation == "delegate":
                mover.mark_delegated(owned, "reviewer")
            elif operation == "note":
                ticket_note.update_ticket_note(owned, verlauf="Checkpoint")
            elif operation == "move":
                mover.move_ticket(owned, native.queue / "SOLVED")
            elif operation == "release":
                mover.release_claim(owned)
            else:
                text, digest = routing.read_for_update(owned)
                routing.atomic_rewrite_if_unchanged(owned, text + "change\n", digest)
    assert len(native.lead.calls) == count
    assert owned.read_bytes() == before


@pytest.mark.parametrize("operation", ["delegate", "queued", "rewrite", "note"])
def test_active_contract_uses_post_contact_deadline(native, operation):
    owned = claim_v2(native, v2_ticket(native))
    key = lease.ticket_id_of(owned.name)
    first = deadline(owned)
    native.lead.now += 45
    if operation == "delegate":
        mover.mark_delegated(owned, "reviewer")
    elif operation == "queued":
        owned = mover.move_ticket(owned, native.queue / "QUEUED")
    elif operation == "note":
        ticket_note.update_ticket_note(owned, verlauf="Checkpoint")
    else:
        text, digest = routing.read_for_update(owned)
        routing.atomic_rewrite_if_unchanged(owned, text + "change\n", digest)
    assert deadline(owned) == first + 45 == lease.load_state(native.cfg)[key]["expires_at"]


@pytest.mark.parametrize("response", [503, 409])
def test_expired_pending_release_is_retired_without_claim_or_renewal(native, monkeypatch, response, capsys):
    monkeypatch.setattr(local, "time", SimpleNamespace(time=lambda: native.lead.now, monotonic=lambda: native.lead.now))
    owned = native.claim()

    def lost(port, path, *args):
        result = native.lead(port, path, *args)
        if path.endswith("/release"):
            return response, {}
        return result

    monkeypatch.setattr(local, "_post", lost)
    assert mover.release_claim(owned) == native.path
    entry = lease.load_state(native.cfg)[KEY]
    assert entry["release_pending"]
    args = ["--renew-leases", "--host", "HOST-A", "--tickets-dir", str(native.queue)]
    native.lead.now += 30
    assert mover._cli(args) == 1
    assert lease.load_state(native.cfg)[KEY] == entry
    assert native.lead.calls[-1][0].endswith("/release")
    capsys.readouterr()
    native.lead.calls.clear()
    native.lead.now += 30
    assert mover._cli(args) == 0
    assert not lease.load_state(native.cfg)
    assert "REMOVED" in capsys.readouterr().out
    assert mover._cli(args) == 0
    assert not native.lead.calls and native.path.is_file()


def test_duplicate_appearing_during_contact_aborts_the_write(native, monkeypatch):
    owned = native.claim()
    before = owned.read_bytes()

    def interleave(port, path, *args):
        if path.endswith("/renew"):
            (native.queue / "SOLVED" / (KEY + ".txt")).write_bytes(before)
        return native.lead(port, path, *args)

    monkeypatch.setattr(local, "_post", interleave)
    with pytest.raises(lease.LeaseConflictError):
        ticket_note.update_ticket_note(owned, verlauf="checkpoint")
    assert owned.read_bytes() == before


@pytest.mark.parametrize("kind", ["mismatch", "repeated", "missing"])
def test_claim_header_must_be_unambiguous_before_renewal(native, kind):
    ticket = claim_v2(native, v2_ticket(native))
    data = ticket.read_text(encoding="utf-8")
    line = "CLAIMED_BY_HOST: HOST-A"
    assert line in data
    changed = {"repeated": line + "\n" + line, "missing": "", "mismatch": "CLAIMED_BY_HOST: HOST-B"}
    ticket.write_text(data.replace(line, changed[kind]), encoding="utf-8")
    before = ticket.read_bytes()
    calls = len(native.lead.calls)
    with pytest.raises(lease.LeaseConflictError):
        mover.mark_delegated(ticket, "other")
    assert mover._cli(["--renew-leases", "--host", "HOST-A", "--tickets-dir", str(native.queue)]) == 1
    assert ticket.read_bytes() == before and len(native.lead.calls) == calls


def test_a_release_response_cannot_clear_a_newer_generation(native, monkeypatch):
    native.claim()

    def take_later(port, path, *args):
        pending = lease.load_state(native.cfg)[KEY]
        assert pending["release_pending"]
        replacement = dict(pending, fence=4, lease_id="ca" * 16)
        replacement.pop("release_pending")
        assert lease._update_cache_entry(native.cfg, KEY, pending, replacement)
        return native.lead(port, path, *args)

    monkeypatch.setattr(local, "_post", take_later)
    assert lease.release_lease(native.path.name, "return") is not None
    assert lease.load_state(native.cfg)[KEY]["fence"] == 4


def test_unconfirmed_release_retirement_needs_both_clocks_and_the_same_session(native, monkeypatch):
    now = [native.lead.now, 500.0]
    monkeypatch.setattr(local, "time", SimpleNamespace(time=lambda: now[0], monotonic=lambda: now[1]))
    owned = native.claim()
    real = native.lead

    def fail(port, path, *args):
        return (503, {}) if path.endswith("/release") else real(port, path, *args)

    monkeypatch.setattr(local, "_post", fail)
    mover.release_claim(owned)
    entry = lease.load_state(native.cfg)[KEY]
    now[0] += 65
    assert lease.clean_inactive_lease(KEY, "return")[0] == "error"
    now[1] += 65
    monkeypatch.setenv(SESSION, "different")
    assert lease.clean_inactive_lease(KEY, "return")[0] == "error"
    assert lease.load_state(native.cfg)[KEY] == entry
    monkeypatch.setenv(SESSION, "first local session")
    assert lease.clean_inactive_lease(KEY, "return")[0] == "removed"
    assert not lease.load_state(native.cfg)


def test_contract_release_does_not_expose_an_intermediate_file(native, monkeypatch):
    source = v2_ticket(native)
    owned = claim_v2(native, source)
    previous = owned.read_bytes()
    history = []

    def observe(port, path, *args):
        if path.endswith("/renew"):
            history.append((owned.read_bytes(), source.exists()))
        return native.lead(port, path, *args)

    monkeypatch.setattr(local, "_post", observe)
    assert mover.release_claim(owned) == source
    assert history == [(previous, False)]
    assert not routing.load_contract(source).fields["CLAIMED_BY_HOST"]
    assert not lease.load_state(native.cfg)
