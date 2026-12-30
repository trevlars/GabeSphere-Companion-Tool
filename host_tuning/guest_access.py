"""Guest pairings last only as long as the host's stream.

Every Sunshine client the Companion pairs for a guest (JOINPIN) is recorded in
guests.json and named "GabeSphere guest …" in Sunshine. Those clients are unpaired when:

* the host app ends the invite (INVITEEND, sent at stream teardown);
* the host's session has been stopped for GRACE_SECONDS. A host app that crashed, was
  killed or lost its network never sends INVITEEND;
* the sweep finds no session running (every SWEEP_SECONDS), or the daemon starts with no
  session running;
* the pairing is MAX_PAIRING_SECONDS old, even if a session still looks active.

Guests the owner marked trusted (owner-signed TRUSTED, Internal builds only) are kept.
A recorded guest never counts as an owner device, even while it is still paired: a paired
Sunshine client can already control the PC, so the time limit is what bounds a guest.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from typing import Any, Callable, Dict, Iterable, List, Optional

from host_tuning.config import config_dir

GRACE_SECONDS = 120.0
SWEEP_SECONDS = 60.0
# Hard limit on any guest pairing, whatever the session state says. "Stream active" counts open
# stream sockets, and a game left running in Sunshine can keep it true after everybody left;
# a host app that crashed never sends INVITEEND either.
MAX_PAIRING_SECONDS = 6 * 3600.0
GUEST_NAME_PREFIX = "GabeSphere guest"

_lock = threading.RLock()
_timer: Optional[threading.Timer] = None
_sweeper: Optional[threading.Thread] = None
_sweeper_stop = threading.Event()
_last_active = 0.0  # time.monotonic() when a host session was last seen running
_swept_idle = False  # a full sweep already ran since the last session ended
_stream_active_fn: Optional[Callable[[], bool]] = None


def _path() -> str:
    return os.path.join(config_dir(), "guests.json")


def _load() -> Dict[str, Any]:
    path = _path()
    if not os.path.isfile(path):
        return {"guests": []}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and isinstance(data.get("guests"), list):
            data["guests"] = [g for g in data["guests"] if isinstance(g, dict) and g.get("uuid")]
            return data
    except (OSError, json.JSONDecodeError):
        logging.warning("guests.json unreadable; treating every guest-named client as a guest")
    return {"guests": []}


def _save(data: Dict[str, Any]) -> None:
    from host_tuning.json_store import write_json_atomic

    write_json_atomic(_path(), data)


def is_guest_name(name: str) -> bool:
    return (name or "").strip().lower().startswith(GUEST_NAME_PREFIX.lower())


def guest_device_name(friend_name: str, req_id: str) -> str:
    """Sunshine name for a guest pairing. The reqId suffix lets us find its uuid afterwards."""
    friend = " ".join(str(friend_name or "").split())[:24] or "Friend"
    return f"{GUEST_NAME_PREFIX} {friend} {str(req_id or '')[:6]}".strip()


def record(uuid: str, *, name: str, req_id: str, token: str, scope: str, friend_name: str = "") -> None:
    uuid = (uuid or "").strip()
    if not uuid:
        return
    with _lock:
        data = _load()
        guests = [g for g in data["guests"] if g.get("uuid") != uuid]
        guests.append(
            {
                "uuid": uuid,
                "name": name,
                "reqId": req_id,
                "token": token,
                "scope": scope,
                "friendName": friend_name,
                "pairedAt": time.time(),
            }
        )
        data["guests"] = guests[-64:]
        _save(data)
    logging.info("guest paired uuid=%s req=%s scope=%s", uuid, req_id or "-", scope or "-")


def registered() -> List[Dict[str, Any]]:
    with _lock:
        return list(_load()["guests"])


def is_registered_guest(uuid: str) -> bool:
    uuid = (uuid or "").strip()
    if not uuid:
        return False
    return any(g.get("uuid") == uuid for g in registered())


def unpair_guests(
    reason: str,
    *,
    tokens: Optional[Iterable[str]] = None,
    uuids: Optional[Iterable[str]] = None,
) -> Dict[str, Any]:
    """Unpair recorded guests (all, or those paired through `tokens`), except trusted ones.

    An entry leaves guests.json only once Sunshine no longer lists that client, so a
    failed unpair (no Sunshine login, Sunshine down) is retried by the next sweep and the
    client keeps counting as a guest meanwhile.
    """
    from host_tuning import join_request
    from host_tuning import sunshine_admin

    token_set = None if tokens is None else {str(t) for t in tokens if t}
    uuid_set = None if uuids is None else {str(u) for u in uuids if u}
    trusted = set(join_request.trusted_uuids())
    with _lock:
        candidates = [
            g
            for g in _load()["guests"]
            if (token_set is None or str(g.get("token") or "") in token_set)
            and (uuid_set is None or str(g.get("uuid")) in uuid_set)
            and str(g.get("uuid")) not in trusted
        ]
    listed_ok, rows = sunshine_admin.list_clients_checked()
    if token_set is None and uuid_set is None and listed_ok:
        # Guest-named clients the registry missed (a lost guests.json, a JOINPIN whose
        # uuid was never found) go too.
        known = {str(g.get("uuid")) for g in candidates}
        for row in rows:
            uuid = str(row.get("uuid") or "")
            if uuid and uuid not in known and uuid not in trusted and is_guest_name(str(row.get("name") or "")):
                candidates.append({"uuid": uuid, "name": row.get("name")})
                known.add(uuid)
    if not candidates:
        return {"ok": True, "unpaired": [], "failed": [], "reason": reason}

    still_paired = {r.get("uuid") for r in rows} if listed_ok else None
    unpaired: List[str] = []
    gone: List[str] = []
    failed: List[str] = []
    for guest in candidates:
        uuid = str(guest.get("uuid"))
        if still_paired is not None and uuid not in still_paired:
            gone.append(uuid)
            continue
        if sunshine_admin.unpair(uuid):
            unpaired.append(uuid)
        else:
            failed.append(uuid)
    drop = set(unpaired) | set(gone)
    if drop:
        with _lock:
            data = _load()
            data["guests"] = [g for g in data["guests"] if str(g.get("uuid")) not in drop]
            _save(data)
    logging.info(
        "guest unpair reason=%s unpaired=%d already_gone=%d failed=%d",
        reason,
        len(unpaired),
        len(gone),
        len(failed),
    )
    return {"ok": not failed, "unpaired": unpaired, "failed": failed, "reason": reason}


# ── Host session lifecycle ────────────────────────────────────────────────────────────


def configure(stream_active_fn: Optional[Callable[[], bool]]) -> None:
    global _stream_active_fn
    _stream_active_fn = stream_active_fn


def _stream_active() -> bool:
    fn = _stream_active_fn
    if fn is None:
        return False
    try:
        return bool(fn())
    except Exception:
        # Unknown state: keep guests rather than drop someone mid-game.
        logging.debug("guest_access stream_active check failed", exc_info=True)
        return True


def on_host_session_start() -> None:
    global _last_active, _timer, _swept_idle
    with _lock:
        _last_active = time.monotonic()
        _swept_idle = False
        if _timer is not None:
            _timer.cancel()
            _timer = None


def on_host_session_stop() -> None:
    """Start the grace timer. A session that starts again within it cancels the unpair."""
    global _timer, _last_active, _swept_idle
    with _lock:
        _last_active = time.monotonic()
        _swept_idle = False
        if _timer is not None:
            _timer.cancel()
        _timer = threading.Timer(GRACE_SECONDS, _grace_expired)
        _timer.daemon = True
        _timer.name = "gs-guest-grace"
        _timer.start()


def _grace_expired() -> None:
    global _timer, _swept_idle
    with _lock:
        _timer = None
    if _stream_active():
        return
    result = unpair_guests("host session ended")
    with _lock:
        _swept_idle = bool(result.get("ok"))


def tick(now: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """One sweep step: unpair guests once no session has run for GRACE_SECONDS.

    Recorded guests are retried every sweep until they are gone. The check for
    guest-named clients the registry missed asks Sunshine once per idle period.
    """
    global _last_active, _swept_idle
    now = time.monotonic() if now is None else now
    expire_overdue()
    if _stream_active():
        with _lock:
            _last_active = now
            _swept_idle = False
        return None
    with _lock:
        idle = now - _last_active
        swept = _swept_idle
    if idle < GRACE_SECONDS or (swept and not registered()):
        return None
    result = unpair_guests("sweep")
    with _lock:
        _swept_idle = bool(result.get("ok"))
    return result


def expire_overdue(wall_now: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """Unpair guests paired more than MAX_PAIRING_SECONDS ago (not trusted ones)."""
    from host_tuning import join_request

    wall_now = time.time() if wall_now is None else wall_now
    trusted = set(join_request.trusted_uuids())
    overdue = [
        str(g.get("uuid"))
        for g in registered()
        if str(g.get("uuid")) not in trusted
        and wall_now - float(g.get("pairedAt") or 0) > MAX_PAIRING_SECONDS
    ]
    if not overdue:
        return None
    return unpair_guests("pairing too old", uuids=overdue)


def _sweep_loop() -> None:
    while not _sweeper_stop.wait(SWEEP_SECONDS):
        try:
            tick()
        except Exception:
            logging.exception("guest sweep failed")


def start(stream_active_fn: Optional[Callable[[], bool]]) -> None:
    """Daemon start: unpair leftovers if nothing is streaming, then sweep periodically."""
    global _sweeper
    configure(stream_active_fn)
    try:
        if not _stream_active():
            unpair_guests("daemon start")
    except Exception:
        logging.exception("guest startup sweep failed")
    with _lock:
        if _sweeper is not None and _sweeper.is_alive():
            return
        _sweeper_stop.clear()
        _sweeper = threading.Thread(target=_sweep_loop, name="gs-guest-sweep", daemon=True)
        _sweeper.start()


def stop() -> None:
    global _timer
    _sweeper_stop.set()
    with _lock:
        if _timer is not None:
            _timer.cancel()
            _timer = None


def _reset_for_tests() -> None:
    global _last_active, _stream_active_fn, _swept_idle
    stop()
    with _lock:
        _last_active = 0.0
        _swept_idle = False
        _stream_active_fn = None
