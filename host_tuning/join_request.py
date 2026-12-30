"""Guest join requests: JOINREQ / JOINPENDING / JOINACK / JOINSTATUS, and the PIN grant.

Order of a guest join (SphereShare):

1. The host's app mints an invite (owner-signed INVITE) and shares the link.
2. The guest's app sends JOINREQ with the invite token. Nothing is paired yet.
3. The host sees it (owner-signed JOINPENDING) and accepts it (owner-signed JOINACK).
4. Only then may that guest send one JOINPIN, from the same address, within
   JOIN_TTL_SECONDS; the Companion enters its PIN into Sunshine (invite.submit_pin).

An invite token alone never pairs anything and is never auto-accepted. A home-only
invite (scope "lan") refuses requests that don't come from the PC's home network.
Requests without a token must be signed by a paired device: the owner's own devices
are accepted at once, a trusted guest still waits for the host.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import threading
import time
from typing import Any, Dict, List, Optional

from host_tuning.config import config_dir
from host_tuning import client_input
from host_tuning import invite as guest_invite

JOIN_TTL_SECONDS = 120
_lock = threading.Lock()


def _path() -> str:
    return os.path.join(config_dir(), "join_requests.json")


def _trusted_path() -> str:
    return os.path.join(config_dir(), "trusted_clients.json")


def _load() -> Dict[str, Any]:
    path = _path()
    if not os.path.isfile(path):
        return {"requests": []}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and isinstance(data.get("requests"), list):
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return {"requests": []}


def _save(data: Dict[str, Any]) -> None:
    from host_tuning.json_store import write_json_atomic

    write_json_atomic(_path(), data)


def _load_trusted() -> List[str]:
    path = _trusted_path()
    if not os.path.isfile(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and isinstance(data.get("uuids"), list):
            return [str(u) for u in data["uuids"] if u]
        if isinstance(data, list):
            return [str(u) for u in data if u]
    except (OSError, json.JSONDecodeError):
        pass
    return []


def _save_trusted(uuids: List[str]) -> None:
    from host_tuning.json_store import write_json_atomic

    # Dedupe, keep recent
    seen = []
    for u in uuids:
        if u and u not in seen:
            seen.append(u)
    write_json_atomic(_trusted_path(), {"uuids": seen[-64:]})


def mark_trusted(uuid: str) -> Dict[str, Any]:
    uuid = (uuid or "").strip()
    if not uuid:
        return {"ok": False, "error": "missing_uuid"}
    with _lock:
        uuids = _load_trusted()
        if uuid not in uuids:
            uuids.append(uuid)
            _save_trusted(uuids)
    return {"ok": True, "uuid": uuid}


def is_trusted(uuid: str) -> bool:
    if not uuid:
        return False
    return uuid in _load_trusted()


def trusted_uuids() -> List[str]:
    return _load_trusted()


def _find_active_request(
    data: Dict[str, Any], client_uuid: str, steam_id: str, now: float
) -> Optional[Dict[str, Any]]:
    """Return the newest non-expired pending/accepted row for this guest."""
    best: Optional[Dict[str, Any]] = None
    best_created = 0.0
    for row in data.get("requests") or []:
        if float(row.get("expires") or 0) < now:
            continue
        st = str(row.get("status") or "pending")
        if st not in ("pending", "accepted"):
            continue
        if client_uuid and str(row.get("uuid") or "") == client_uuid:
            created = float(row.get("created") or 0)
            if created >= best_created:
                best = row
                best_created = created
        elif steam_id and str(row.get("steamId") or "") == steam_id:
            created = float(row.get("created") or 0)
            if created >= best_created:
                best = row
                best_created = created
    return best


MAX_PENDING_PER_TOKEN = 6


def _ctx_owner(ctx: Any) -> bool:
    return True if ctx is None else bool(getattr(ctx, "owner", False))


def _ctx_home(ctx: Any) -> bool:
    return True if ctx is None else bool(getattr(ctx, "home", False))


def _ctx_peer(ctx: Any) -> str:
    return "" if ctx is None else str(getattr(ctx, "peer", "") or "")


def _token_scope(token: str) -> Optional[str]:
    """Scope of a live invite or Wanna-play session token, None when it is not live."""
    invite = guest_invite.live_invite(token)
    if invite is not None:
        return str(invite.get("scope") or guest_invite.SCOPE_HOME)
    try:
        from host_tuning import wanna_play

        session = wanna_play.current_session() or {}
        if token and str(session.get("sessionId") or "") == token:
            expires = float(session.get("expires") or 0)
            if not expires or time.time() <= expires:
                return str(session.get("scope") or guest_invite.SCOPE_HOME)
    except Exception:
        logging.exception("JOINREQ wanna_play session check")
    return None


def _should_auto_joinack(ctx: Any) -> bool:
    """Only the owner's own devices skip the host's Accept, plus signed Wanna-play
    preauth friends. An unsigned uuid claim or an invite token never does."""
    if ctx is not None and getattr(ctx, "loopback", False):
        return False
    if _ctx_owner(ctx) and ctx is not None and getattr(ctx, "signed", False):
        return True
    if ctx is not None and getattr(ctx, "signed", False) and getattr(ctx, "device_uuid", ""):
        try:
            from host_tuning import wanna_play

            return bool(wanna_play.is_preauthorized(uuid=str(ctx.device_uuid)))
        except Exception:
            logging.exception("JOINREQ wanna_play preauth check")
    return False


def create(payload: Dict[str, Any], ctx: Any = None) -> Dict[str, Any]:
    """Guest posts a join request. The host polls JOINPENDING and answers with JOINACK."""
    now = time.time()
    friend_name = str(payload.get("friendName") or payload.get("name") or "Friend").strip() or "Friend"
    friend_name = " ".join(friend_name.split())[:40]
    steam_id = str(payload.get("steamId") or "").strip()
    app_id = str(payload.get("appId") or "").strip()
    app_name = str(payload.get("appName") or "").strip()
    client_name = str(payload.get("clientName") or "").strip()[:40]
    host_id = str(payload.get("hostId") or "").strip()
    client_uuid = str(payload.get("uuid") or payload.get("guestUuid") or "").strip()
    token = str(
        payload.get("token")
        or payload.get("inviteToken")
        or payload.get("sessionId")
        or payload.get("session")
        or ""
    ).strip()
    lan_hint = guest_invite._strip_host_port(str(payload.get("lanHost") or "").strip())
    role = str(payload.get("role") or "guest").strip().lower()
    if role not in ("guest", "buddy"):
        role = "guest"
    peer = _ctx_peer(ctx)
    signed = ctx is None or bool(getattr(ctx, "signed", False)) or bool(getattr(ctx, "loopback", False))

    # A signed request from one of the owner's devices or a trusted guest needs no invite.
    signed_member = signed and not (
        ctx is not None
        and getattr(ctx, "device_is_guest", False)
        and str(getattr(ctx, "device_uuid", "")) not in trusted_uuids()
    )
    scope = _token_scope(token) if token else None
    if scope is None:
        if not signed_member:
            error = "invite_not_found" if token else "token_required"
            logging.info("JOINREQ refused %s peer=%s", error, peer or "-")
            return {"ok": False, "error": error}
        scope = guest_invite.SCOPE_REMOTE
    if scope == guest_invite.SCOPE_HOME and not _ctx_home(ctx):
        logging.info("JOINREQ refused home_network_required peer=%s", peer or "-")
        return {"ok": False, "error": "home_network_required"}

    req_id = ""
    with _lock:
        data = _load()
        existing = _find_active_request(data, client_uuid, steam_id, now)
        if existing and str(existing.get("peer") or "") != peer:
            # A uuid or Steam id is only a claim; never hand another address someone's request.
            existing = None
        if existing and str(existing.get("status") or "") == "accepted":
            ident = _identity_fields()
            grant = _ack_payload_from_row(existing, accept=True, ident=ident)
            grant["preauth"] = True
            logging.info(
                "JOINREQ idempotent accepted id=%s uuid=%s",
                existing.get("reqId"),
                client_uuid or "-",
            )
            return grant

        requests: List[Dict[str, Any]] = []
        for r in data.get("requests", []):
            if float(r.get("expires") or 0) < now:
                if r.get("status") == "pending":
                    r["status"] = "expired"
                continue
            requests.append(r)

        if token and not (existing and str(existing.get("status") or "") == "pending"):
            open_for_token = sum(
                1 for r in requests if r.get("status") == "pending" and str(r.get("token") or "") == token
            )
            if open_for_token >= MAX_PENDING_PER_TOKEN:
                return {"ok": False, "error": "too_many_requests"}

        if existing and str(existing.get("status") or "") == "pending":
            req = existing
            req_id = str(req.get("reqId") or "")
            req["friendName"] = friend_name
            if steam_id:
                req["steamId"] = steam_id
            if app_id:
                req["appId"] = app_id
            if app_name:
                req["appName"] = app_name
            if client_name:
                req["clientName"] = client_name
            if host_id:
                req["hostId"] = host_id
            if lan_hint:
                req["lanHost"] = lan_hint
            req["expires"] = now + JOIN_TTL_SECONDS
            data["requests"] = requests[-30:]
            _save(data)
            logging.info("JOINREQ idempotent pending id=%s uuid=%s", req_id, client_uuid or "-")
        else:
            req_id = secrets.token_urlsafe(10).replace("-", "")[:14]
            try:
                prefer_slot = int(payload.get("playerSlot") or 0)
            except (TypeError, ValueError):
                prefer_slot = 0
            if prefer_slot < 1 or prefer_slot > 3:
                prefer_slot = 0
            req = {
                "reqId": req_id,
                "created": now,
                "expires": now + JOIN_TTL_SECONDS,
                "friendName": friend_name,
                "steamId": steam_id,
                "appId": app_id,
                "appName": app_name,
                "clientName": client_name,
                "hostId": host_id,
                "uuid": client_uuid,
                "sessionId": token,
                "token": token,
                "scope": scope,
                "peer": peer,
                "home": _ctx_home(ctx),
                "signedBy": str(getattr(ctx, "device_uuid", "") or "") if ctx is not None else "",
                "lanHost": lan_hint or guest_invite._local_lan_ip(),
                "httpsPort": client_input.safe_port(payload.get("httpsPort")),
                "role": role,
                "status": "pending",
                "playerSlot": prefer_slot,
            }
            requests.append(req)
            data["requests"] = requests[-30:]
            _save(data)
    logging.info(
        "JOINREQ id=%s friend=%s app=%s scope=%s home=%s",
        req_id,
        friend_name,
        app_name or app_id,
        scope,
        _ctx_home(ctx),
    )
    try:
        if _should_auto_joinack(ctx):
            auto = ack(
                {
                    "reqId": req_id,
                    "accept": True,
                    "appId": app_id,
                    "appName": app_name,
                    "httpsPort": client_input.safe_port(req.get("httpsPort")),
                    "hostId": host_id,
                    "lanHost": req.get("lanHost") or guest_invite._local_lan_ip(),
                }
            )
            if auto.get("ok") and str(auto.get("status") or "") == "accepted":
                auto["preauth"] = True
                auto["reqId"] = req_id
                logging.info("JOINREQ auto-JOINACK id=%s (signed by %s)", req_id, ctx.describe())
                return auto
    except Exception:
        logging.exception("JOINREQ auto-accept")
    return {"ok": True, "reqId": req_id, "expiresIn": JOIN_TTL_SECONDS, "preauth": False}


def pending() -> Dict[str, Any]:
    """Host polls while streaming."""
    now = time.time()
    out: List[Dict[str, Any]] = []
    with _lock:
        data = _load()
        changed = False
        for r in data.get("requests", []):
            if r.get("status") == "pending" and float(r.get("expires") or 0) < now:
                r["status"] = "expired"
                changed = True
            if r.get("status") == "pending":
                out.append(
                    {
                        "reqId": r.get("reqId"),
                        "friendName": r.get("friendName"),
                        "steamId": r.get("steamId"),
                        "appId": r.get("appId"),
                        "appName": r.get("appName"),
                        "clientName": r.get("clientName"),
                        "role": r.get("role") or "guest",
                        "expiresIn": max(0, int(float(r.get("expires") or 0) - now)),
                        "network": "home" if r.get("home") else "internet",
                        "scope": r.get("scope") or guest_invite.SCOPE_HOME,
                    }
                )
        if changed:
            _save(data)
    return {"ok": True, "requests": out}


def _identity_fields() -> Dict[str, Any]:
    """Cache-only — JOINREQ/JOINACK must return before STUN / Steam XML / pad sync."""
    ident: Dict[str, Any] = {}
    try:
        from host_tuning import host_identity

        ident = host_identity.cached_snapshot() or {}
    except Exception:
        ident = {}
    lan = guest_invite._local_lan_ip()
    wan = ""
    try:
        from host_tuning import wan_setup

        hosts = wan_setup.cached_hosts()
        wan = str(hosts.get("wanHost") or "")
        lan = str(hosts.get("lanHost") or "") or lan
    except Exception:
        pass
    zt = ""
    try:
        from host_tuning import wan_setup

        zt = str((wan_setup.cached_hosts() or {}).get("zerotierHost") or "")
    except Exception:
        zt = ""
    return {
        "hostSteamId": ident.get("hostSteamId") or "",
        "hostPersona": ident.get("hostPersona") or "",
        "hostAvatarUrl": ident.get("hostAvatarUrl") or "",
        "wanHost": wan,
        "lanHost": lan,
        "zerotierHost": zt,
        "maxPlayers": 4,
    }


def _schedule_couch_coop(
    req_id: str, name: str, role: str = "guest", uuid: str = "", slot: int = -1
) -> None:
    def _run() -> None:
        try:
            from host_tuning import couch_coop

            couch_coop.on_join_accepted(
                client_id=req_id, name=name, role=role, uuid=uuid, slot=slot
            )
        except Exception:
            logging.exception("couch_coop after JOINACK")

    threading.Thread(target=_run, daemon=True, name="gs-joinack-coop").start()


def _ack_payload_from_row(row: Dict[str, Any], *, accept: bool, ident: Dict[str, Any]) -> Dict[str, Any]:
    lan = str(row.get("lanHost") or ident.get("lanHost") or "")
    result = {
        "ok": True,
        "reqId": row.get("reqId") or "",
        "accept": accept,
        "status": row.get("status") or ("accepted" if accept else "declined"),
        "appId": row.get("appId") or "",
        "appName": row.get("appName") or "",
        "lanHost": lan,
        "httpsPort": int(row.get("httpsPort") or 47984),
        "hostId": row.get("hostId") or "",
        "playerSlot": int(row.get("playerSlot") or 0),
        "role": row.get("role") or "guest",
        "friendName": row.get("friendName") or "",
        "wanHost": ident.get("wanHost") or "",
        "zerotierHost": ident.get("zerotierHost") or "",
        "maxPlayers": 4,
        "hostSteamId": ident.get("hostSteamId") or "",
        "hostPersona": ident.get("hostPersona") or "",
        "hostAvatarUrl": ident.get("hostAvatarUrl") or "",
        "scope": row.get("scope") or guest_invite.SCOPE_HOME,
    }
    if result["scope"] == guest_invite.SCOPE_HOME:
        result["wanHost"] = ""
        result["zerotierHost"] = ""
    return result


def ack(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Host Accept/Decline."""
    req_id = str(payload.get("reqId") or "").strip()
    accept = bool(payload.get("accept"))
    app_id = str(payload.get("appId") or "").strip()
    app_name = str(payload.get("appName") or "").strip()
    https_port = client_input.safe_port(payload.get("httpsPort"))
    host_id = str(payload.get("hostId") or "").strip()
    lan_host = guest_invite._strip_host_port(str(payload.get("lanHost") or "").strip())
    if not lan_host:
        lan_host = guest_invite._local_lan_ip()
    if not req_id:
        return {"ok": False, "error": "missing_reqId"}
    role_override = str(payload.get("role") or "").strip().lower()
    if role_override not in ("guest", "buddy"):
        role_override = ""
    now = time.time()
    ident = _identity_fields()
    schedule_coop = False
    coop_name = "Guest"
    coop_role = "guest"
    coop_uuid = ""
    coop_slot = -1
    with _lock:
        data = _load()
        found = None
        for r in data.get("requests", []):
            if r.get("reqId") == req_id:
                found = r
                break
        if not found:
            return {"ok": False, "error": "not_found"}
        current = str(found.get("status") or "pending")
        if current != "pending":
            if accept and current == "accepted":
                # Idempotent Accept / auto-JOINACK race with host JOINACK.
                logging.info("JOINACK id=%s already accepted — returning grant", req_id)
                return _ack_payload_from_row(found, accept=True, ident=ident)
            return {"ok": False, "error": "already_" + current}
        if float(found.get("expires") or 0) < now:
            found["status"] = "expired"
            _save(data)
            return {"ok": False, "error": "expired"}
        found["status"] = "accepted" if accept else "declined"
        if accept:
            if app_id:
                found["appId"] = app_id
            if app_name:
                found["appName"] = app_name
            found["httpsPort"] = https_port
            if host_id:
                found["hostId"] = host_id
            if lan_host:
                found["lanHost"] = lan_host
            # Give friend a bit more time to poll + resume
            found["expires"] = now + JOIN_TTL_SECONDS
            # Accepting is what allows this guest's one JOINPIN.
            found["pinUntil"] = now + JOIN_TTL_SECONDS
            found["pinUsed"] = False
            # Host decides the seat kind at Accept time ("Player 2" vs "Buddy"); falls back to what the guest asked for.
            if role_override:
                found["role"] = role_override
            found.setdefault("role", "guest")
            schedule_coop = True
            coop_name = str(found.get("friendName") or found.get("clientName") or "Guest")
            coop_role = str(found.get("role") or "guest")
            coop_uuid = str(found.get("uuid") or "")
            # Claim the seat now so the number we hand the guest is the one the
            # overlay uses; the background apply() reuses it instead of re-picking.
            try:
                from host_tuning import couch_coop

                try:
                    preferred = int(found.get("playerSlot") or 0)
                except (TypeError, ValueError):
                    preferred = 0
                coop_slot = couch_coop.reserve_slot(
                    client_id=req_id,
                    name=coop_name,
                    role=coop_role,
                    uuid=coop_uuid,
                    preferred=preferred,
                )
            except Exception:
                logging.exception("couch_coop reserve_slot at JOINACK")
                coop_slot = -1
            found["playerSlot"] = coop_slot if coop_slot > 0 else 0
        _save(data)
        result = _ack_payload_from_row(found, accept=accept, ident=ident)
    logging.info("JOINACK id=%s accept=%s role=%s", req_id, accept, coop_role)
    if schedule_coop:
        _schedule_couch_coop(req_id, coop_name, coop_role, coop_uuid, coop_slot)
    return result


def expire_for_uuid(uuid: str) -> int:
    """Host kick: drop pending join requests from a guest uuid."""
    uuid = (uuid or "").strip()
    if not uuid:
        return 0
    count = 0
    with _lock:
        data = _load()
        for row in data.get("requests") or []:
            if row.get("status") != "pending":
                continue
            if str(row.get("uuid") or row.get("guestUuid") or "") != uuid:
                continue
            row["status"] = "expired"
            row["reason"] = "kicked"
            count += 1
        if count:
            _save(data)
    # A kicked guest gives their player seat back.
    try:
        from host_tuning import couch_coop

        couch_coop.release_slot(uuid=uuid)
    except Exception:
        logging.debug("couch_coop release_slot on kick failed", exc_info=True)
    return count


def status(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Friend polls for Accept/Decline."""
    req_id = str(payload.get("reqId") or "").strip()
    if not req_id:
        return {"ok": False, "error": "missing_reqId"}
    now = time.time()
    row = None
    st_out = ""
    with _lock:
        data = _load()
        for r in data.get("requests", []):
            if r.get("reqId") != req_id:
                continue
            st = r.get("status") or "pending"
            if st == "pending" and float(r.get("expires") or 0) < now:
                r["status"] = "expired"
                st = "expired"
                _save(data)
            row = dict(r)
            st_out = st
            break
    if not row:
        return {"ok": False, "error": "not_found", "status": "not_found"}
    if st_out != "accepted":
        return {"ok": True, "reqId": req_id, "status": st_out}
    ident = _identity_fields()
    result = _ack_payload_from_row(row, accept=True, ident=ident)
    result["status"] = st_out
    return result


def take_pin_grant(req_id: str, ctx: Any = None) -> Dict[str, Any]:
    """Claim the single JOINPIN the host's Accept allows. Returns {"ok", "row"} or an error."""
    req_id = (req_id or "").strip()
    if not req_id:
        return {"ok": False, "error": "accept_required"}
    now = time.time()
    with _lock:
        data = _load()
        row = next((r for r in data.get("requests", []) if r.get("reqId") == req_id), None)
        if row is None:
            return {"ok": False, "error": "not_found"}
        status_now = str(row.get("status") or "pending")
        if status_now != "accepted":
            return {"ok": False, "error": "not_accepted", "status": status_now}
        if row.get("pinUsed"):
            return {"ok": False, "error": "pin_already_used"}
        if now > float(row.get("pinUntil") or 0):
            return {"ok": False, "error": "accept_expired"}
        scope = str(row.get("scope") or guest_invite.SCOPE_HOME)
        peer = _ctx_peer(ctx)
        if scope == guest_invite.SCOPE_HOME:
            if not _ctx_home(ctx):
                return {"ok": False, "error": "home_network_required"}
            if row.get("peer") and peer and str(row.get("peer")) != peer:
                return {"ok": False, "error": "peer_mismatch"}
        row["pinUsed"] = True
        _save(data)
        return {"ok": True, "row": dict(row)}


def release_pin_grant(req_id: str) -> None:
    """Sunshine refused the PIN, so nothing was paired: let the guest try again."""
    with _lock:
        data = _load()
        for row in data.get("requests", []):
            if row.get("reqId") == req_id and row.get("status") == "accepted":
                row["pinUsed"] = False
                _save(data)
                return
