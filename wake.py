#!/usr/bin/env python3
"""Headless Falix wake helper for GitHub Actions.

No browser, WinForms, PowerShell or Edge UI automation is used.
State and power actions go through the official Falix Public API v2.
Set FALIX_API_KEY in the environment (GitHub Actions secret), never in this file.
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import struct
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone

API_BASE = os.getenv("FALIX_API_BASE", "https://client.falixnodes.net/api/v2").rstrip("/")
SERVER_ID = os.getenv("FALIX_SERVER_ID", "3638132")
API_KEY = os.getenv("FALIX_API_KEY", "").strip()
STATUS_HOST = os.getenv("FALIX_STATUS_HOST", "eu17-free.falixserver.net")
STATUS_PORT = int(os.getenv("FALIX_STATUS_PORT", "28219"))
MC_PROTOCOL = int(os.getenv("FALIX_MC_PROTOCOL", "763"))
USER_AGENT = "falix-wake-actions/1.0"


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def log(message: str) -> None:
    print(f"[{utcnow()}] {message}", flush=True)


def write_summary(markdown: str) -> None:
    path = os.getenv("GITHUB_STEP_SUMMARY")
    if path:
        try:
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(markdown.rstrip() + "\n\n")
        except OSError as exc:
            log(f"WARNING: could not write job summary: {exc}")


def set_outcome(outcome: str) -> None:
    out = os.getenv("GITHUB_OUTPUT")
    if out:
        try:
            with open(out, "a", encoding="utf-8") as fh:
                fh.write(f"outcome={outcome}\n")
        except OSError:
            pass


def api_request(method: str, path: str, body=None, idempotency_key=None, max_attempts=3):
    """Call Falix API v2. Returns (status, headers, parsed_json_or_text). Never logs the key."""
    if not API_KEY:
        raise RuntimeError("FALIX_API_KEY is not set. Store the Falix API key as a GitHub Actions secret.")
    data = None
    headers = {
        "Authorization": "Bearer " + API_KEY,
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
    }
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    url = API_BASE + path

    for attempt in range(1, max_attempts + 1):
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read().decode("utf-8", "replace")
                status = resp.status
                hdrs = {k.lower(): v for k, v in resp.headers.items()}
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            status = exc.code
            hdrs = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if attempt < max_attempts:
                delay = 2 ** attempt
                log(f"API transport error on attempt {attempt}/{max_attempts}: {type(exc).__name__}; retry in {delay}s")
                time.sleep(delay)
                continue
            raise RuntimeError(f"Falix API unreachable: {type(exc).__name__}") from exc

        try:
            parsed = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            parsed = {"_raw": raw[:500]}

        if status == 429 and attempt < max_attempts:
            retry_after = hdrs.get("retry-after", "5")
            try:
                delay = max(1, min(60, int(float(retry_after))))
            except ValueError:
                delay = 5
            log(f"API rate limited (429); retry in {delay}s")
            time.sleep(delay)
            continue
        if status >= 500 and attempt < max_attempts:
            delay = 2 ** attempt
            log(f"Falix API {status}; retry in {delay}s")
            time.sleep(delay)
            continue
        return status, hdrs, parsed
    raise RuntimeError("Falix API failed after retries")


def error_info(parsed):
    err = parsed.get("error", {}) if isinstance(parsed, dict) else {}
    return str(err.get("code", "unknown")), str(err.get("message", "")), str(err.get("action_url", ""))


def encode_varint(value: int) -> bytes:
    value &= 0xFFFFFFFF
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def decode_varint(data: bytes, offset: int = 0):
    result = 0
    shift = 0
    for i in range(5):
        if offset + i >= len(data):
            raise ValueError("truncated varint")
        byte = data[offset + i]
        result |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            return result, offset + i + 1
        shift += 7
    raise ValueError("varint too long")


def recv_exact(sock: socket.socket, count: int) -> bytes:
    buf = bytearray()
    while len(buf) < count:
        chunk = sock.recv(count - len(buf))
        if not chunk:
            raise EOFError("socket closed")
        buf.extend(chunk)
    return bytes(buf)


def recv_varint(sock: socket.socket) -> int:
    value = 0
    for i in range(5):
        b = recv_exact(sock, 1)[0]
        value |= (b & 0x7F) << (7 * i)
        if not (b & 0x80):
            return value
    raise ValueError("varint too long")


def minecraft_status(timeout: float = 6.0):
    """Return the Minecraft status JSON object, or None when not ready/reachable."""
    host = STATUS_HOST
    port = STATUS_PORT
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            sock.settimeout(timeout)
            host_bytes = host.encode("utf-8")
            handshake = (
                encode_varint(0)
                + encode_varint(MC_PROTOCOL)
                + encode_varint(len(host_bytes))
                + host_bytes
                + struct.pack(">H", port)
                + encode_varint(1)
            )
            sock.sendall(encode_varint(len(handshake)) + handshake)
            sock.sendall(encode_varint(1) + b"\x00")
            packet_length = recv_varint(sock)
            if packet_length <= 0 or packet_length > 2_097_152:
                return None
            payload = recv_exact(sock, packet_length)
            packet_id, pos = decode_varint(payload, 0)
            if packet_id != 0:
                return None
            str_len, pos = decode_varint(payload, pos)
            raw = payload[pos:pos + str_len]
            return json.loads(raw.decode("utf-8", "replace"))
    except (OSError, EOFError, ValueError, json.JSONDecodeError):
        return None


def get_console_status():
    status, _hdrs, parsed = api_request("GET", f"/servers/{SERVER_ID}/console/status")
    if status != 200:
        code, msg, _url = error_info(parsed)
        raise RuntimeError(f"GET console/status failed: HTTP {status} {code}: {msg}")
    return parsed.get("data", {})


def get_queue_status():
    status, _hdrs, parsed = api_request("GET", f"/servers/{SERVER_ID}/console/queue-status")
    if status != 200:
        code, msg, _url = error_info(parsed)
        log(f"WARNING: queue-status failed: HTTP {status} {code}: {msg}")
        return {}
    return parsed.get("data", {})


def send_keepalive(command: str) -> bool:
    """Send one harmless single-line console command. Only call while the server is running."""
    if not command or "\n" in command or "\r" in command:
        log("KEEPALIVE_SKIPPED: empty or multi-line command")
        return False
    idem = "falix-keepalive-" + uuid.uuid4().hex
    status, _hdrs, parsed = api_request("POST", f"/servers/{SERVER_ID}/commands", {"command": command}, idempotency_key=idem)
    if status == 202:
        accepted = (parsed.get("data") or {}).get("accepted")
        log(f"KEEPALIVE_SENT: command={command!r} accepted={accepted}")
        return True
    code, message, _url = error_info(parsed)
    log(f"KEEPALIVE_NOT_SENT: HTTP {status} {code}: {message}")
    return False


def describe(data: dict, queue: dict) -> str:
    resources = data.get("resources") or {}
    mem_bytes = resources.get("memory")
    mem = f"{round(mem_bytes / 1048576)} MiB" if isinstance(mem_bytes, (int, float)) and mem_bytes > 0 else "n/a"
    parts = [
        f"Falix state={data.get('status', '?')}",
        f"node_ready={data.get('node_ready')}",
        f"memory={mem}",
    ]
    if queue.get("queued"):
        parts.append(f"queued={queue.get('status')} position={queue.get('position')}/{queue.get('queue_length')}")
    else:
        parts.append("queued=false")
    return " | ".join(parts)


def wait_for_ready(seconds: int):
    """Poll after an accepted start signal until running, or timeout."""
    deadline = time.monotonic() + max(0, seconds)
    offline_seen = 0
    while time.monotonic() < deadline:
        time.sleep(10)
        data = get_console_status()
        queue = get_queue_status()
        state = str(data.get("status", "")).lower()
        log("WAITING " + describe(data, queue))
        if state == "running":
            mc = minecraft_status()
            if mc is not None:
                version = (mc.get("version") or {}).get("name")
                players = mc.get("players") or {}
                log(f"AWAKE: Minecraft {version} answered; players={players.get('online', '?')}/{players.get('max', '?')}")
                set_outcome("awake")
                write_summary(f"## OK - asteroid-mc is awake\n\n- Minecraft: **{version}** answered\n- Players: **{players.get('online', 0)}/{players.get('max', 0)}**\n- Time (UTC): {utcnow()}")
                return 0
            log("API says running, Minecraft status probe not ready yet (still booting)")
        if state in ("offline", "stopped"):
            offline_seen += 1
            if offline_seen >= 3 and time.monotonic() + 15 < deadline:
                log("Server is still offline after wait; stopping wait so the next run can try again.")
                break
        else:
            offline_seen = 0
    set_outcome("wait_timeout")
    log("WAIT_TIMEOUT: server did not become ready within the wait window")
    write_summary(f"## Wait window ended; server not confirmed ready\n\n- Time (UTC): {utcnow()}\n- See the log above for the last Falix API state.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Headless Falix wake helper (official API v2)")
    parser.add_argument("--signal", default=os.getenv("FALIX_WAKE_SIGNAL", "start"), choices=["start", "restart"])
    parser.add_argument("--wait-seconds", type=int, default=int(os.getenv("FALIX_WAIT_SECONDS", "0")), help="After accepted/verification, poll or retry for this many seconds (0 = one pass)")
    parser.add_argument("--dry-run", action="store_true", help="Read status only; never send a power signal")
    parser.add_argument("--keepalive-command", default=os.getenv("FALIX_KEEPALIVE_COMMAND", ""), help="Harmless console command sent when running with 0 players (e.g. list)")
    args = parser.parse_args()
    wait_seconds = max(0, args.wait_seconds)

    if not API_KEY:
        log("ERROR: FALIX_API_KEY secret is missing. Add it in repository Settings -> Secrets and variables -> Actions.")
        set_outcome("error_missing_secret")
        write_summary("## ERROR - FALIX_API_KEY secret missing\n\nAdd a repository Actions secret named FALIX_API_KEY with a Falix API key that has servers:read and servers:power.")
        return 1

    log(f"Checking server {SERVER_ID} through official Falix API (no browser UI)")
    data = get_console_status()
    queue = get_queue_status()
    state = str(data.get("status", "")).lower()
    log(describe(data, queue))

    if state == "running":
        mc = minecraft_status()
        if mc is not None:
            version = (mc.get("version") or {}).get("name")
            players = mc.get("players") or {}
            log(f"AWAKE: no action needed. Minecraft {version}; players={players.get('online', '?')}/{players.get('max', '?')}")
            if args.keepalive_command:
                try:
                    online = int(players.get("online", 0) or 0)
                except (TypeError, ValueError):
                    online = 0
                if online == 0:
                    send_keepalive(args.keepalive_command)
                else:
                    log("KEEPALIVE_SKIPPED: players are online; no need for console keepalive")
            set_outcome("already_awake")
            write_summary(f"## OK - Already awake, no action needed\n\n- Minecraft: **{version}**\n- Players: **{players.get('online', 0)}/{players.get('max', 0)}**\n- Time (UTC): {utcnow()}")
            return 0
        log("API says running, but Minecraft status probe is not ready yet; not sending another power signal.")
        set_outcome("running_not_ready")
        write_summary("## Server is running but Minecraft is not answering status yet\n\nNo power action was sent; the next run will re-check.")
        return 0

    if queue.get("queued") or state in ("starting", "stopping", "restarting", "queued", "installing", "transferring", "restoring_backup"):
        log(f"TRANSITION: server is busy ({state}); not sending another power signal")
        set_outcome("transition")
        write_summary(f"## Server is already in transition\n\n- Falix state: **{state}**\n- Queued: **{queue.get('queued')}**\n- Time (UTC): {utcnow()}")
        return 0

    if state not in ("offline", "stopped", "sleeping"):
        log(f"UNKNOWN_STATE: '{state}' is not a known wakeable state; no action taken")
        set_outcome("unknown_state")
        write_summary(f"## Unknown Falix state {state}\n\nNo power signal was sent.")
        return 1

    if args.dry_run:
        log(f"DRY_RUN: state is {state}; would send power signal '{args.signal}', but --dry-run is set")
        set_outcome("dry_run")
        return 0

    deadline = time.monotonic() + wait_seconds
    verify_link_reported = ""
    attempt = 0
    wrote_verify_summary = False
    while True:
        attempt += 1
        idem = "falix-wake-" + uuid.uuid4().hex
        status, hdrs, parsed = api_request("POST", f"/servers/{SERVER_ID}/power", {"signal": args.signal}, idempotency_key=idem)
        if status == 202:
            result = parsed.get("data", {})
            q = result.get("queue")
            log(f"POWER_ACCEPTED: signal={result.get('signal', args.signal)} state={result.get('state')} queue={q}")
            set_outcome("accepted")
            if wait_seconds > 0:
                write_summary(f"## Wake signal accepted\n\n- Signal: **{args.signal}**\n- Result: **{result.get('state')}**\n- Queue: **{q}**\n- Waiting up to {wait_seconds}s for readiness...\n- Time (UTC): {utcnow()}")
                return wait_for_ready(max(0, int(deadline - time.monotonic())))
            write_summary(f"## Wake signal accepted\n\n- Signal: **{args.signal}**\n- Result: **{result.get('state')}**\n- Queue: **{q}**\n- Next scheduled run will check readiness.\n- Time (UTC): {utcnow()}")
            return 0

        code, message, action_url = error_info(parsed)
        if status == 403 and code == "verification_required":
            if action_url and action_url != verify_link_reported:
                verify_link_reported = action_url
                log("VERIFICATION_REQUIRED: Falix requires the account owner to complete a quick browser verification for free-plan starts.")
                log(f"VERIFY_LINK: {action_url}")
                log("Open that link in a browser, complete the verification, then retry within 5 minutes. The link is short-lived; do not share it.")
                if not wrote_verify_summary:
                    wrote_verify_summary = True
                    write_summary(
                        "## Falix free-plan verification required\n\n"
                        "Falix requires a quick browser verification (Cloudflare Turnstile) from the account owner before a free-plan server can start.\n\n"
                        f"1. Open this short-lived link (valid about 5 minutes): [{action_url}]({action_url})\n"
                        "2. Complete the verification in your browser.\n"
                        "3. Retry within 5 minutes: re-run this workflow, or keep a manual run waiting with wait_seconds > 0 so it auto-retries every 10s.\n\n"
                        "GitHub Actions cannot complete this captcha unattended. Never commit the API key, cookies or password to the repository."
                    )
            log(f"Verification still required; attempt {attempt}.")
            if wait_seconds <= 0:
                set_outcome("verification_required")
                return 0
            remaining = deadline - time.monotonic()
            if remaining <= 5:
                log("WAIT_TIMEOUT: verification was not completed before the wait window ended.")
                set_outcome("verification_timeout")
                return 0
            sleep_for = min(10, remaining - 1)
            log(f"Waiting for verification; retrying start in {int(sleep_for)}s (remaining ~{int(remaining)}s)...")
            time.sleep(sleep_for)
            continue

        if status == 409:
            log(f"CONFLICT: server state conflict or action already in progress ({code}: {message}); no retry needed.")
            set_outcome("conflict")
            write_summary(f"## Power action already in progress\n\nFalix answered HTTP 409 ({code}). The next run will re-check.\n\n- Time (UTC): {utcnow()}")
            return 0

        log(f"ERROR: power signal failed: HTTP {status} {code}: {message}")
        set_outcome("error")
        write_summary(f"## Power request failed\n\n- HTTP: **{status}**\n- Code: **{code}**\n- Message: {message}\n- Time (UTC): {utcnow()}")
        return 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        msg = str(exc).replace(API_KEY, "[REDACTED]") if API_KEY else str(exc)
        log(f"FATAL: {type(exc).__name__}: {msg}")
        set_outcome("error")
        write_summary(f"## Falix wake helper error\n\n**{type(exc).__name__}**: {msg}")
        sys.exit(1)
