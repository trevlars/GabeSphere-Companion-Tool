"""Temporary GabeSphere guest invites: mint token, enter the accepted guest's PIN, unpair.

INVITE is owner-only (bridge). A token lets a guest ask to join (JOINREQ); it pairs
nothing by itself. JOINPIN needs the host's Accept for that request (join_request), and
the guest pairing it creates is recorded and later removed by guest_access.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import socket
import threading
import time
import urllib.request
from typing import Any, Dict, List, Optional
from urllib.parse import quote

from host_tuning.config import config_dir
from host_tuning import client_input
from host_tuning import guest_access
from host_tuning import sunshine_admin

INVITE_TTL_SECONDS = 15 * 60

# INVITE / JOINPIN / INVITEEND arrive on separate bridge threads. Without this,
# two read-modify-write cycles could interleave and drop a guest UUID or an
# "ended" flag (last writer wins).
_lock = threading.RLock()


def _invites_path() -> str:
    return os.path.join(config_dir(), "invites.json")


def _load() -> Dict[str, Any]:
    path = _invites_path()
    if not os.path.isfile(path):
        return {"invites": []}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and isinstance(data.get("invites"), list):
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return {"invites": []}


def _save(data: Dict[str, Any]) -> None:
    from host_tuning.json_store import write_json_atomic

    write_json_atomic(_invites_path(), data)


def _public_ip() -> str:
    try:
        from host_tuning import wan_setup

        ip = wan_setup.public_ip()
        if ip:
            return ip
    except Exception:
        pass
    try:
        with urllib.request.urlopen("https://api.ipify.org", timeout=2.5) as resp:
            ip = resp.read().decode("utf-8", errors="replace").strip()
            if ip and len(ip) < 64:
                return ip
    except Exception:
        pass
    return ""


def _strip_host_port(raw: str) -> str:
    """Moonlight often sends host:47989 — bridge/JOINPIN need the IP only."""
    value = (raw or "").strip()
    if not value:
        return ""
    if value.startswith("[") and "]" in value:
        return value[1 : value.index("]")]
    if value.count(":") == 1:
        host, maybe_port = value.rsplit(":", 1)
        if maybe_port.isdigit():
            return host
    return value


def _is_private_ipv4(ip: str) -> bool:
    parts = ip.split(".")
    if len(parts) != 4:
        return False
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return False
    if nums[0] == 10:
        return True
    if nums[0] == 192 and nums[1] == 168:
        return True
    if nums[0] == 172 and 16 <= nums[1] <= 31:
        return True
    return False


def _local_lan_ip() -> str:
    """Best-effort LAN IPv4 for same-network guest joins (skip Tailscale 100.x / CGNAT)."""
    candidates: List[str] = []
    try:
        hostname = socket.gethostname()
        for info in socket.getaddrinfo(hostname, None, socket.AF_INET, socket.SOCK_STREAM):
            ip = info[4][0]
            if ip and not ip.startswith("127.") and _is_private_ipv4(ip):
                candidates.append(ip)
    except OSError:
        pass
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        probe.connect(("8.8.8.8", 80))
        ip = probe.getsockname()[0]
        probe.close()
        if ip and not ip.startswith("127.") and _is_private_ipv4(ip):
            candidates.insert(0, ip)
    except OSError:
        pass
    # Prefer wired-style 10.x / 192.168 over Tailscale-ish ranges already filtered.
    for ip in candidates:
        if ip.startswith("10.") or ip.startswith("192.168."):
            return ip
    return candidates[0] if candidates else ""


SCOPE_HOME = "lan"
SCOPE_REMOTE = "remote"


def mint(payload: Dict[str, Any], ctx: Any = None) -> Dict[str, Any]:
    """Owner-only (the bridge checks). scope "lan" (default) = guests must be on the PC's
    home network; "remote" = guests may join over the internet (Internal builds)."""
    scope = str(payload.get("scope") or SCOPE_HOME).strip().lower()
    if scope not in (SCOPE_HOME, SCOPE_REMOTE):
        scope = SCOPE_HOME
    if not sunshine_admin.has_credentials():
        return {
            "ok": False,
            "error": "missing_sunshine_credentials",
            "hint": "Set sunshine_username and sunshine_password in host_tuning.json (Sunshine web UI login).",
        }
    token = secrets.token_urlsafe(16)
    now = time.time()
    lan_host = _strip_host_port(str(payload.get("lanHost") or payload.get("host") or "").strip())
    if not lan_host or not _is_private_ipv4(lan_host):
        detected = _local_lan_ip()
        if detected:
            lan_host = detected
    https_port = client_input.safe_port(payload.get("httpsPort"))
    app_id = str(payload.get("appId") or "")
    app_name = str(payload.get("appName") or "")
    host_id = str(payload.get("hostId") or "")
    wan_ready = False
    wan_status = ""
    zt_host = ""
    wan_host = ""
    if scope == SCOPE_REMOTE:
        try:
            from host_tuning import wan_setup

            mapped = wan_setup.hosts_for_join(reason="invite")
            wan_host = str(mapped.get("wanHost") or "") or _public_ip()
            wan_ready = bool(mapped.get("wanReady"))
            wan_status = str(mapped.get("status") or "")
            zt_host = str(mapped.get("zerotierHost") or "")
        except Exception:
            wan_host = _public_ip()
    clients_before = [c["uuid"] for c in sunshine_admin.list_clients()]
    invite = {
        "token": token,
        "created": now,
        "expires": now + INVITE_TTL_SECONDS,
        "appId": app_id,
        "appName": app_name,
        "hostId": host_id,
        "lanHost": lan_host,
        "wanHost": wan_host,
        "httpsPort": https_port,
        "clientsBefore": clients_before,
        "guestUuids": [],
        "ended": False,
        "scope": scope,
        "mintedBy": getattr(ctx, "device_uuid", "") or ("loopback" if getattr(ctx, "loopback", False) else ""),
    }
    with _lock:
        data = _load()
        invites: List[Dict[str, Any]] = [
            i for i in data.get("invites", []) if not i.get("ended") and i.get("expires", 0) > now
        ]
        invites.append(invite)
        data["invites"] = invites[-20:]
        _save(data)

    # Prefer LAN in host= so same-house iPads stream even if they ignore lan=.
    # Remote guests still get wan= for fallback. Never put only the public IP in host=
    # when a LAN address exists — hairpin NAT from LAN to public IP usually fails.
    join_host = lan_host or wan_host
    query = (
        f"token={token}&host={join_host}&httpsPort={https_port}"
        f"&appId={_q(app_id)}&hostId={_q(host_id)}&name={_q(app_name)}"
    )
    if lan_host:
        query += f"&lan={_q(lan_host)}"
    if wan_host:
        query += f"&wan={_q(wan_host)}"
    if zt_host:
        query += f"&zt={_q(zt_host)}"
    ident = {}
    try:
        from host_tuning import host_identity

        ident = host_identity.snapshot()
    except Exception:
        ident = {}
    logging.info(
        "INVITE minted scope=%s lan=%s wan=%s zt=%s ready=%s app=%s by=%s",
        scope,
        lan_host,
        wan_host or "-",
        zt_host or "-",
        wan_ready,
        app_name,
        getattr(ctx, "describe", lambda: "-")(),
    )
    return {
        "ok": True,
        "token": token,
        "expiresIn": INVITE_TTL_SECONDS,
        "lanHost": lan_host,
        "wanHost": wan_host,
        "zerotierHost": zt_host,
        "wanReady": wan_ready,
        "wanStatus": wan_status,
        "httpsPort": https_port,
        "joinURL": f"gamesphere://join?{query}",
        "hostSteamId": ident.get("hostSteamId") or "",
        "hostPersona": ident.get("hostPersona") or "",
        "hostAvatarUrl": ident.get("hostAvatarUrl") or "",
        "maxPlayers": 4,
        "scope": scope,
    }


def _q(value: str) -> str:
    return quote(value or "", safe="")


_pin_lock = threading.Lock()


def submit_pin(payload: Dict[str, Any], ctx: Any = None) -> Dict[str, Any]:
    """JOINPIN {reqId, pin}: enter an accepted guest's PIN into Sunshine, once."""
    from host_tuning import join_request

    req_id = str(payload.get("reqId") or "").strip()
    pin = str(payload.get("pin") or "").strip()
    if not req_id:
        # Old flow (token, then PIN, then Accept): the token alone no longer pairs anything.
        logging.info("JOINPIN refused accept_required (no reqId)")
        return {"ok": False, "error": "accept_required"}
    grant = join_request.take_pin_grant(req_id, ctx)
    if not grant.get("ok"):
        logging.info("JOINPIN refused %s req=%s", grant.get("error"), req_id)
        return {"ok": False, "error": grant.get("error"), "status": grant.get("status")}
    row = grant["row"]
    token = str(row.get("token") or "")
    scope = str(row.get("scope") or SCOPE_HOME)
    if token and guest_invite_ended(token):
        join_request.release_pin_grant(req_id)
        return {"ok": False, "error": "invite_ended"}
    name = guest_access.guest_device_name(str(row.get("friendName") or ""), req_id)
    address = str(getattr(ctx, "peer", "") or "") or _strip_host_port(str(payload.get("address") or ""))
    # One guest pairing at a time, so the new Sunshine entry is unambiguous.
    with _pin_lock:
        ok, message = sunshine_admin.submit_pin(pin, name, address)
    if not ok:
        join_request.release_pin_grant(req_id)
        return {"ok": False, "error": "pin_rejected", "detail": message}

    # Reply as soon as Sunshine accepts the PIN (the iOS JOINPIN timeout is short) and
    # record the new client in the background. Its name carries the reqId, so it is found
    # by name; the sweep also unpairs guest-named clients if this ever misses.
    threading.Thread(
        target=_record_guest,
        args=(name, req_id, token, scope, str(row.get("friendName") or "")),
        name="gs-invite-guest-uuid",
        daemon=True,
    ).start()
    logging.info("JOINPIN paired guest req=%s scope=%s", req_id, scope)
    return {"ok": True, "guestUuid": ""}


def _record_guest(name: str, req_id: str, token: str, scope: str, friend_name: str) -> None:
    for _ in range(25):
        time.sleep(0.4)
        try:
            for client in sunshine_admin.list_clients():
                if client.get("name") == name and client.get("uuid"):
                    uuid = client["uuid"]
                    guest_access.record(
                        uuid, name=name, req_id=req_id, token=token, scope=scope, friend_name=friend_name
                    )
                    if token:
                        invite = _find(token)
                        if invite is not None and uuid not in (invite.get("guestUuids") or []):
                            invite.setdefault("guestUuids", []).append(uuid)
                            _replace(invite)
                    return
        except Exception as exc:
            logging.debug("invite record guest: %s", exc)
    logging.warning("JOINPIN: could not find the guest pairing %r; the sweep will unpair it by name", name)


def guest_invite_ended(token: str) -> bool:
    invite = _find(token)
    return bool(invite and invite.get("ended"))


def end_invite(token: str = "") -> Dict[str, Any]:
    """INVITEEND: end one invite (or all) and unpair the guests it let in (not trusted ones).

    Anyone may send it: ending access is never an escalation, and the host app sends it at
    stream teardown. Expired invites are ended at the same time.
    """
    from host_tuning import join_request as join_req

    trusted = set(join_req.trusted_uuids())
    now = time.time()
    ended_tokens: List[str] = []
    legacy_uuids: List[str] = []
    skipped_trusted: List[str] = []
    with _lock:
        data = _load()
        remaining = []
        for invite in data.get("invites", []):
            match = (not token) or invite.get("token") == token
            if match or float(invite.get("expires", 0) or 0) < now:
                ended_tokens.append(str(invite.get("token") or ""))
                for uuid in invite.get("guestUuids") or []:
                    if uuid in trusted:
                        skipped_trusted.append(uuid)
                    else:
                        legacy_uuids.append(uuid)
                invite["ended"] = True
            remaining.append(invite)
        data["invites"] = remaining[-20:]
        _save(data)
    result = guest_access.unpair_guests("invite ended", tokens=ended_tokens)
    unpaired = list(result.get("unpaired") or [])
    # Guests recorded before guests.json existed only live in invites.json.
    registered = {g.get("uuid") for g in guest_access.registered()}
    for uuid in legacy_uuids:
        if uuid in unpaired or uuid in registered:
            continue
        if sunshine_admin.unpair(uuid):
            unpaired.append(uuid)
    return {"ok": True, "unpaired": unpaired, "keptTrusted": skipped_trusted}


def on_session_stop() -> None:
    """Host stream ended — clear Wanna-play session; keep invite tokens until TTL / INVITEEND.

    Ending every invite on Sunshine log stop made P2 JOINPIN fail with invite_not_found
    when the host shared a link then briefly stopped the stream (or Sunshine flickered).
    Explicit INVITEEND from the host app still unpairs guests and ends invites, and
    guest_access unpairs every guest once the session has stayed stopped for its grace
    period (a host app that crashed never sends INVITEEND).
    """
    try:
        guest_access.on_host_session_stop()
    except Exception as exc:
        logging.debug("guest_access on_session_stop: %s", exc)
    try:
        from host_tuning import wanna_play

        wanna_play.end_session()
    except Exception as exc:
        logging.debug("wanna_play on_session_stop: %s", exc)
    try:
        from host_tuning import couch_coop

        couch_coop.clear_stream_active()
    except Exception as exc:
        logging.debug("couch_coop clear_stream_active: %s", exc)
    try:
        from host_tuning import wan_setup

        wan_setup.on_session_stop()
    except Exception as exc:
        logging.debug("wan_setup on_session_stop: %s", exc)


def on_session_start() -> None:
    try:
        guest_access.on_host_session_start()
    except Exception as exc:
        logging.debug("guest_access on_session_start: %s", exc)


def live_invite(token: str) -> Optional[Dict[str, Any]]:
    """The invite for a live token (not ended, within TTL), else None."""
    invite = _find((token or "").strip())
    if not invite or invite.get("ended"):
        return None
    if time.time() > float(invite.get("expires") or 0):
        return None
    return invite


def is_active_invite_token(token: str) -> bool:
    """True for a live gamesphere://join token (not ended, still within INVITE TTL)."""
    return live_invite(token) is not None


def _find(token: str) -> Optional[Dict[str, Any]]:
    if not token:
        return None
    for invite in _load().get("invites", []):
        if invite.get("token") == token:
            return invite
    return None


def _replace(updated: Dict[str, Any]) -> None:
    with _lock:
        data = _load()
        invites = []
        for invite in data.get("invites", []):
            if invite.get("token") == updated.get("token"):
                invites.append(updated)
            else:
                invites.append(invite)
        data["invites"] = invites
        _save(data)
