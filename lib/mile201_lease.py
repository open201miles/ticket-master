"""Device-scoped mile201 ticket reservations. No task creation, redirects or file fallback."""
from __future__ import annotations

import hashlib
import http.client
import json
import math
import os
import re
import time

if __package__:
    from . import bach_lease as shared
else:  # Running lib/ticket_mover.py directly
    import bach_lease as shared

Unavailable = shared.LeaseUnavailableError
Conflict = shared.LeaseConflictError
_ENDPOINT = re.compile(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})/?")
_TICKET = re.compile(r"T-[0-9]{8}-[0-9]{1,20}")
_PROOF = re.compile(r"[0-9a-f]{32}")
_OWNER = re.compile(r"[0-9a-f]{12}")


def session_key() -> str:
    """A host can run several work sessions. Never publish their names or identifiers."""
    for name in ("TICKET_MASTER_LEASE_SESSION", "CODEX_THREAD_ID", "CLAUDE_CODE_SESSION_ID"):
        value = os.environ.get(name, "").strip()
        if value:
            return hashlib.sha256((name + "/" + value).encode()).hexdigest()
    raise Unavailable("set a stable TICKET_MASTER_LEASE_SESSION for this session")


def _number(value: object, minimum: int = 1, maximum: int = 2**53 - 1) -> bool:
    return type(value) is int and minimum <= value <= maximum


def _text(value: object, pattern: re.Pattern) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _object(pairs: list) -> dict:
    item = {}
    for key, value in pairs:
        if key in item:
            raise ValueError("ambiguous response")
        item[key] = value
    return item


def _post(port: int, path: str, token: str, payload: dict, timeout: float) -> tuple[int, dict]:
    # The standard URL opener may honor system proxies and follow redirects.
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request("POST", path, json.dumps(payload).encode(),
                     {"Authorization": "Bearer " + token, "Content-Type": "application/json"})
        response = conn.getresponse()
        if response.status != 200:
            return response.status, {}
        raw = response.read(4097)
        if len(raw) > 4096:
            raise Unavailable("oversized mile201 receipt")
        return response.status, json.loads(raw.decode("utf-8"), object_pairs_hook=_object)
    finally:
        conn.close()


class Mile201LeaseClient(shared.BachLeaseClient):
    """Only explicit claims may acquire a new generation. Renewals never take over."""

    def __init__(self, cfg: dict, *, transport=None, token_provider=None, host: str | None = None) -> None:
        match = _ENDPOINT.fullmatch(str(cfg.get("lead_url", "")))
        if not match or int(match[1]) > 65535:
            raise Unavailable("mile201 requires http://127.0.0.1:<port>")
        self.port = int(match[1])
        self.ttl = cfg.get("ttl_seconds", 1800)
        self.timeout = cfg.get("timeout_s", 20)
        if not _number(self.ttl, 60, 86400) or type(self.timeout) not in (int, float) or not 0 < self.timeout <= 60:
            raise Unavailable("invalid mile201 ttl_seconds or timeout_s")
        self.cfg = cfg
        self.host = shared._normalize_host(host)
        self.session = session_key()
        self._post = transport or _post
        self._token_provider = token_provider or (lambda h: shared._default_token(cfg, h))
        self.last_release_detail = None
        self.new_claim = False

    def _request(self, key: str, suffix: str, payload: dict) -> dict:
        if not _text(key, _TICKET):
            raise Unavailable("invalid mile201 ticket id")
        token = self._token_provider(self.host)
        if not token:
            raise Unavailable("mile201 device token unavailable")
        try:
            status, body = self._post(self.port, f"/api/tasks/{key}/lease{suffix}", token, payload, self.timeout)
        except (OSError, ValueError, http.client.HTTPException, RecursionError):
            raise Unavailable("mile201 lease response unavailable") from None
        if status == 409:
            raise Conflict(f"mile201 refused the lease for {key}")
        if (type(status) is not int or status != 200 or not isinstance(body, dict)
                or body.get("resource") != key or not _number(body.get("fence"))):
            raise Unavailable("mile201 did not confirm the reservation")
        return body


    def owns(self, entry: object) -> bool:
        return (isinstance(entry, dict) and entry.get("backend") == "mile201"
                and entry.get("port") == self.port and entry.get("session") == self.session
                and entry.get("worker_id") == self.worker_id)

    def _live(self, key: str, entry: dict) -> bool:
        if (not isinstance(entry, dict) or entry.get("backend") != "mile201" or entry.get("port") != self.port
                or entry.get("resource") != key or not _text(entry.get("lease_id"), _PROOF)
                or not _text(entry.get("owner"), _OWNER) or not _number(entry.get("fence"))
                or not _number(entry.get("issued_at")) or not _number(entry.get("expires_at"))
                or not _number(entry.get("ttl_seconds"), 60, 86400)
                or entry["expires_at"] - entry["issued_at"] < entry["ttl_seconds"]
                or not all(type(entry.get(k)) in (int, float) and 0 <= entry[k] <= 2**53
                           and math.isfinite(entry[k]) for k in ("wall", "clock"))):
            raise Unavailable("invalid or incompatible mile201 receipt")
        # A server timestamp is rounded down to seconds. Start both clocks *before*
        # the request and discard one second. A suspended process cannot gain time.
        valid_for = entry["ttl_seconds"] - 1
        return (0 <= time.time() - entry["wall"] < valid_for
                and 0 <= time.monotonic() - entry["clock"] < valid_for)

    def check_owner(self, key: str, entry: dict) -> None:
        if not self.owns(entry):
            raise Conflict("reservation belongs to another device or session")
        if not self._live(key, entry):
            raise Conflict("reservation expired; claim again explicitly")

    @staticmethod
    def _proof(entry: dict) -> dict:
        return {"lease_id": entry["lease_id"], "fence": entry["fence"]}

    def _store(self, key: str, prior: dict | None, entry: dict | None) -> None:
        try:
            if not shared._update_cache_entry(self.cfg, key, prior, entry):
                raise Unavailable("reservation changed during request")
        except OSError:
            raise Unavailable("could not save the mile201 receipt") from None

    def _reserve(self, key: str, prior: dict | None, *, renew: bool) -> dict:
        if renew:
            self.check_owner(key, prior)
            if prior.get("release_pending"):
                raise Conflict("reservation has a pending release and cannot be renewed")
            ttl, payload = prior["ttl_seconds"], self._proof(prior)
        else:
            ttl, payload = self.ttl, {"ttl_seconds": self.ttl}
        wall, clock = time.time(), time.monotonic()
        body = self._request(key, "/renew" if renew else "", payload)
        if (body.get("state") != "active" or body.get("mine") is not True
                or not _text(body.get("owner"), _OWNER) or not _text(body.get("lease_id"), _PROOF)
                or not all(_number(body.get(k)) for k in ("issued_at", "expires_at", "server_now"))
                or body["expires_at"] > 253402300799
                or body["issued_at"] > body["server_now"] or body["expires_at"] - body["server_now"] != ttl):
            raise Unavailable("invalid mile201 receipt")
        if renew:
            if any(body[k] != prior[k] for k in ("issued_at", "owner", "lease_id", "fence")):
                raise Unavailable("renewal does not match the held reservation")
        elif body["issued_at"] != body["server_now"] or (prior and body["fence"] <= prior["fence"]):
            raise Unavailable("claim did not establish a fresh generation")
        entry = {
            "backend": "mile201", "resource": key, "port": self.port, "session": self.session,
            "worker_id": self.worker_id, "owner": body["owner"], **self._proof(body),
            "issued_at": body["issued_at"], "expires_at": body["expires_at"],
            "ttl_seconds": ttl, "wall": wall, "clock": clock,
        }
        if not self._live(key, entry):
            raise Unavailable("mile201 receipt arrived too late")
        self._store(key, prior, entry)
        return entry

    def acquire(self, ticket_id: str, title: str) -> dict:
        state = shared.load_state(self.cfg)
        prior = state.get(ticket_id)
        renew = ticket_id in state and self._live(ticket_id, prior)
        result = self._reserve(ticket_id, prior, renew=renew)
        self.new_claim = not renew
        return result

    def renew(self, ticket_id: str) -> bool:
        entry = shared.load_state(self.cfg).get(ticket_id)
        if entry is None:
            return False
        self._reserve(ticket_id, entry, renew=True)
        return True

    def retire_expired_release(self, key: str, entry: dict) -> bool:
        """Only retire our own expired retry. This is not a confirmed remote release."""
        if (not self.owns(entry) or entry.get("release_pending") is not True
                or self._live(key, entry) or time.time() - entry["wall"] < entry["ttl_seconds"]
                or time.monotonic() - entry["clock"] < entry["ttl_seconds"]):
            return False
        self._store(key, entry, None)
        return True

    def release(self, ticket_id: str, outcome: str, result_ref: str = "", *,
                reason_code: str | None = None, reason_detail: str | None = None) -> bool:
        entry = shared.load_state(self.cfg).get(ticket_id)
        if entry is None:
            return False
        self.check_owner(ticket_id, entry)
        if not entry.get("release_pending"):
            pending = {**entry, "release_pending": True}
            self._store(ticket_id, entry, pending)
            entry = pending
        body = self._request(ticket_id, "/release", self._proof(entry))
        if body.get("state") != "released" or body["fence"] != entry["fence"]:
            raise Unavailable("mile201 release not confirmed")
        self._store(ticket_id, entry, None)
        return True
