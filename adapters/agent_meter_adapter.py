"""Credential-safe local adapters for Agent Meter.

The programs emit one normalized ProviderState JSON document to stdout. They
never write an upstream response to disk and deliberately omit tokens, account
IDs, project IDs, and reset-credit IDs.
"""

from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import json
import math
import os
import pty
import selectors
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import time
import urllib.parse
from typing import Any


REASON_CLI_NOT_INSTALLED = "cli_not_installed"
REASON_SOURCE_FAILED = "source_failed"
REASON_TIMEOUT = "timeout"


def _cli_installed(command: str) -> bool:
    """True when ``command`` is an executable the adapter can start."""
    if os.path.sep in command:
        return os.path.isfile(command) and os.access(command, os.X_OK)
    return shutil.which(command) is not None


def _cli_not_installed(identifier: str, label: str, icon: str, detail: str) -> dict[str, Any]:
    """Unknown usage because the provider CLI is not installed on this host."""
    return {
        "id": identifier,
        "label": label,
        "icon": icon,
        "windows": [
            {
                "id": "availability",
                "label": "Availability",
                "remaining_percent": None,
            }
        ],
        "status": "stale",
        "detail": detail,
        "reason": REASON_CLI_NOT_INSTALLED,
    }


def unavailable(
    identifier: str,
    label: str,
    icon: str,
    detail: str,
    reason: str = REASON_SOURCE_FAILED,
) -> dict[str, Any]:
    return {
        "id": identifier,
        "label": label,
        "icon": icon,
        "windows": [
            {
                "id": "availability",
                "label": "Availability",
                "reset_label": "unavailable",
            }
        ],
        "status": "unavailable",
        "detail": detail,
        "reason": reason,
    }


def _epoch_reset(value: int | float | str) -> dt.datetime | None:
    """Parse an epoch reset in seconds or milliseconds.

    Bools, non-finite numbers, and non-positive epochs are "no reset"
    sentinels, not real instants in 1970, so they return None.
    """
    val = float(value)
    if not math.isfinite(val) or val <= 0:
        return None
    if val > 1e11:
        val /= 1000.0
    return dt.datetime.fromtimestamp(val, tz=dt.UTC)


def reset_label(timestamp: int | float | str | None) -> tuple[str | None, str | None]:
    if timestamp is None or isinstance(timestamp, bool):
        return None, None
    try:
        parsed: dt.datetime | None
        if isinstance(timestamp, str):
            try:
                parsed = dt.datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
            except ValueError:
                parsed = _epoch_reset(timestamp)
        else:
            parsed = _epoch_reset(timestamp)
    except (TypeError, ValueError, OverflowError, OSError):
        return None, None
    if parsed is None:
        return None, None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.UTC)
    local = parsed.astimezone()
    return parsed.astimezone(dt.UTC).isoformat().replace("+00:00", "Z"), local.strftime("%a, %b %-d, %Y · %-I:%M %p %Z")


def codex_window(name: str, payload: dict[str, Any]) -> dict[str, Any]:
    duration = payload.get("windowDurationMins")
    labels = {300: "5 hours", 10_080: "Weekly"}
    label = labels.get(duration, f"{duration} min" if isinstance(duration, int) else name.title())
    used = payload.get("usedPercent")
    if not isinstance(used, (int, float)) or isinstance(used, bool) or not math.isfinite(used):
        raise ValueError(f"Codex {name} window has no usable percentage")
    reset_at, label_text = reset_label(payload.get("resetsAt"))
    result: dict[str, Any] = {
        "id": "five_hour" if duration == 300 else "weekly" if duration == 10_080 else name,
        "label": label,
        "remaining_percent": max(0.0, min(100.0, 100.0 - float(used))),
    }
    if reset_at:
        result["resets_at"] = reset_at
    if label_text:
        result["reset_label"] = label_text
    return result


def normalize_codex(result: dict[str, Any]) -> dict[str, Any]:
    buckets = result.get("rateLimitsByLimitId")
    snapshot = buckets.get("codex") if isinstance(buckets, dict) else None
    if not isinstance(snapshot, dict):
        snapshot = result.get("rateLimits")
    if not isinstance(snapshot, dict):
        raise ValueError("Codex returned no rate-limit snapshot")
    windows = [
        codex_window(name, payload)
        for name in ("primary", "secondary")
        if isinstance((payload := snapshot.get(name)), dict)
    ]
    if not windows:
        raise ValueError("Codex returned no rate-limit windows")
    plan = snapshot.get("planType")
    detail = f"Plan: {plan}" if isinstance(plan, str) else None
    return {
        "id": "codex",
        "label": "Codex",
        "icon": "codex",
        "windows": windows,
        "status": "fresh",
        "detail": detail,
        "usage_url": "https://chatgpt.com/#settings/usage",
    }


def _read_lines_with_deadline(
    stream: Any,
    deadline: float,
    timeout_message: str = "Codex app server timed out",
):
    sel = selectors.DefaultSelector()
    sel.register(stream, selectors.EVENT_READ)
    buffer = bytearray()
    try:
        while True:
            newline_idx = buffer.find(b"\n")
            if newline_idx != -1:
                line = buffer[:newline_idx].decode("utf-8", errors="replace")
                del buffer[:newline_idx + 1]
                yield line
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(timeout_message)
            events = sel.select(timeout=max(0.0, remaining))
            if not events:
                raise TimeoutError(timeout_message)
            chunk = os.read(stream.fileno(), 4096)
            if not chunk:
                if buffer:
                    yield buffer.decode("utf-8", errors="replace")
                    buffer.clear()
                break
            buffer.extend(chunk)
    finally:
        sel.close()


def codex(timeout: float | None = None) -> dict[str, Any]:
    command = os.environ.get("AGENT_METER_CODEX_BIN", "codex")
    if not _cli_installed(command):
        return _cli_not_installed(
            "codex",
            "Codex",
            "codex",
            f"{command} is not installed; install Codex and sign in to see usage.",
        )
    if timeout is None:
        timeout = float(os.environ.get("AGENT_METER_CODEX_TIMEOUT", "30"))
    deadline = time.monotonic() + timeout
    try:
        child = subprocess.Popen(
            [command, "app-server", "--stdio"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        assert child.stdin is not None and child.stdout is not None
        child.stdin.write(json.dumps({
            "id": 1,
            "method": "initialize",
            "params": {"clientInfo": {"name": "agent-meter", "version": "0.1.0"}},
        }).encode("utf-8") + b"\n")
        child.stdin.flush()
        lines = _read_lines_with_deadline(child.stdout, deadline)
        # Receive the initialization response before issuing account requests.
        initialized = False
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if msg.get("id") == 1:
                initialized = True
                break
        if not initialized:
            raise RuntimeError("Codex app server ended before returning initialization response")
        child.stdin.write(json.dumps({"method": "initialized"}).encode("utf-8") + b"\n")
        child.stdin.write(json.dumps({"id": 2, "method": "account/rateLimits/read", "params": None}).encode("utf-8") + b"\n")
        child.stdin.flush()
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                continue
            if message.get("id") == 2:
                if "error" in message:
                    raise RuntimeError("Codex did not authorize a rate-limit read")
                return normalize_codex(message["result"])
        raise RuntimeError("Codex app server ended before returning rate limits")
    except FileNotFoundError:
        return _cli_not_installed(
            "codex",
            "Codex",
            "codex",
            f"{command} is not installed; install Codex and sign in to see usage.",
        )
    except TimeoutError as error:
        return unavailable(
            "codex", "Codex", "codex",
            f"Codex usage unavailable: {error}",
            reason=REASON_TIMEOUT,
        )
    except (OSError, ValueError, KeyError, RuntimeError, json.JSONDecodeError) as error:
        return unavailable(
            "codex", "Codex", "codex",
            f"Codex usage unavailable: {error}",
            reason=REASON_SOURCE_FAILED,
        )
    finally:
        if "child" in locals():
            if child.poll() is None:
                child.kill()
            child.wait()


# ---------------------------------------------------------------------------
# Antigravity (agy) Quota Source Architecture:
#
# Antigravity retrieves quota from Google's Cloud Code Prediction Service RPC:
#   PredictionService.RetrieveUserQuotaSummary
#   (https://daily-cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary)
#
# Key source findings:
# 1. ~/.gemini/antigravity* storage: Holds SQLite conversation metadata, keyring
#    tokens, and settings; it does not persist offline per-pool quota balances.
# 2. Agent Client Protocol (ACP): ACP handles interactive agent sessions and
#    tool execution (google3/third_party/jetski/cli/acp), but delegates quota
#    inspection to the language server.
# 3. CLI collector: Because the agy CLI does not expose an offline `usage`
#    subcommand, the adapter executes `agy -p /usage --output-format json`,
#    which triggers the /usage slash command that queries the language server's
#    cached RetrieveUserQuotaSummary response.
#
# Quota pools returned by agy:
# - "Gemini Models": General Gemini pool covering Gemini Flash (e.g. Gemini 3.8
#   Flash High/Medium/Low) and Gemini Pro. Windows: `gemini-models-weekly`,
#   `gemini-models-5h`.
# - "Claude and GPT models": 3P pool covering Claude Opus 5.5, Claude Sonnet 5.5,
#   and GPT-OSS. Windows: `claude-models-weekly`, `claude-models-5h`.
# - "Gemini 4 Argon": Dedicated Argon quota pool on Google AI Pro / Ultra plans.
#   Windows: `gemini-argon-weekly` (plus a 5-hour window if present).
# ---------------------------------------------------------------------------


def _agy_pool_prefix(group: str) -> str:
    lower = group.lower()
    if "argon" in lower:
        return "gemini-argon"
    if "claude" in lower:
        return "claude-models"
    if "gemini" in lower:
        return "gemini-models"
    return lower.replace(" ", "-")


def _agy_window_suffix(bucket: dict[str, Any]) -> str:
    raw = bucket.get("window") or bucket.get("display_name") or bucket.get("name") or "quota"
    s = str(raw).strip().lower()
    if "5h" in s or "five-hour" in s or "five hour" in s or "5-hour" in s or "5 hour" in s:
        return "5h"
    if "weekly" in s or "week" in s:
        return "weekly"
    return s.replace(" ", "-")


def agy_window(group: str, bucket: dict[str, Any]) -> dict[str, Any] | None:
    remaining = _number(bucket.get("remaining_pct"))
    if remaining is None:
        fraction = _number(bucket.get("remaining_fraction"))
        if fraction is not None:
            remaining = fraction * 100.0
    if remaining is None or not math.isfinite(remaining):
        return None
    raw_window = bucket.get("window") or bucket.get("display_name") or bucket.get("name") or "Quota"
    window_suffix = _agy_window_suffix(bucket)
    window_display = bucket.get("window") or ("5h" if window_suffix == "5h" else "weekly" if window_suffix == "weekly" else str(raw_window))
    prefix = _agy_pool_prefix(group)
    reset_at, label = reset_label(bucket.get("reset_time"))
    result: dict[str, Any] = {
        "id": f"{prefix}-{window_suffix}",
        "label": f"{window_display} · {group}",
        "remaining_percent": max(0.0, min(100.0, float(remaining))),
    }
    if reset_at:
        result["resets_at"] = reset_at
    if label:
        result["reset_label"] = label
    return result


def _agy_target_group(groups: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Retained for backward compatibility when AGENT_METER_AGY_GROUP is used."""
    if len(groups) <= 1:
        return groups[0] if groups else None

    override = os.environ.get("AGENT_METER_AGY_GROUP")
    if override:
        for group in groups:
            name = str(group.get("name") or group.get("display_name") or "")
            if override.lower() in name.lower():
                return group

    return groups[0]


def normalize_agy(result: dict[str, Any]) -> dict[str, Any]:
    command = result.get("command")
    if isinstance(command, dict) and command.get("name") == "usage":
        summary = command.get("data")
    else:
        summary = result.get("quota_summary")
    if not isinstance(summary, dict):
        raise ValueError(result.get("quota_summary_error") or "agy-usage returned no quota summary")
    raw_groups = [g for g in summary.get("groups", []) if isinstance(g, dict)]

    override = os.environ.get("AGENT_METER_AGY_GROUP")
    if override:
        matched = [
            g for g in raw_groups
            if override.lower() in str(g.get("name") or g.get("display_name") or "").lower()
        ]
        groups = matched if matched else raw_groups
    else:
        # Report all pools by default: Gemini Models, Claude models, and Gemini 4 Argon.
        groups = raw_groups

    windows: list[dict[str, Any]] = []
    for group in groups:
        if not isinstance(group, dict):
            continue
        group_name = str(group.get("name") or group.get("display_name") or "Antigravity")
        for bucket in group.get("buckets", []):
            if isinstance(bucket, dict) and not bucket.get("disabled"):
                window = agy_window(group_name, bucket)
                if window:
                    windows.append(window)
    if not windows:
        raise ValueError("agy-usage returned no remaining quota windows")
    return {
        "id": "antigravity",
        "label": "Antigravity",
        "icon": "antigravity",
        "windows": windows,
        "status": "fresh",
        "detail": "Antigravity CLI /usage quota",
    }


def claude() -> dict[str, Any]:
    state_home = os.environ.get("XDG_STATE_HOME", os.path.expanduser("~/.local/state"))
    path = os.path.join(state_home, "agent-meter", "claude.json")
    claude_cmd = os.environ.get("AGENT_METER_CLAUDE_BIN", "claude")
    missing_reason = (
        REASON_SOURCE_FAILED if _cli_installed(claude_cmd) else REASON_CLI_NOT_INSTALLED
    )
    if not os.path.exists(path):
        return unavailable(
            "claude", "Claude Code", "claude",
            "No Claude Code status-line data received yet. "
            "Configure Claude Code statusLine command to ~/.local/bin/agent-meter-claude-statusline",
            reason=missing_reason,
        )
    try:
        with open(path, encoding="utf-8") as f:
            payload = json.load(f)
        # Saved state is already normalized (written by claude_statusline()).
        if isinstance(payload, dict) and payload.get("id") == "claude" and "windows" in payload:
            state = payload
        else:
            # Re-normalize raw status-line JSON that ended up in the file.
            state = normalize_claude(payload)

        if state.get("status") in ("unavailable", "error") and all(
            isinstance(w, dict) and w.get("id") == "availability"
            for w in state.get("windows", [])
        ):
            return unavailable(
                "claude",
                "Claude Code",
                "claude",
                str(state.get("detail") or "No Claude Code status-line data received yet."),
                reason=str(state.get("reason") or missing_reason),
            )

        age_seconds = max(0.0, dt.datetime.now().timestamp() - os.path.getmtime(path))
        now = dt.datetime.now(dt.UTC)
        expired = False
        for window in state.get("windows", []):
            reset_at = window.get("resets_at") if isinstance(window, dict) else None
            if isinstance(window, dict):
                _, label = reset_label(reset_at)
                window["reset_label"] = label or "Reset unknown"
            try:
                parsed = dt.datetime.fromisoformat(str(reset_at).replace("Z", "+00:00"))
                expired = expired or parsed <= now
            except (TypeError, ValueError):
                pass
        if age_seconds > 1800 or expired:
            state = dict(state)
            state["status"] = "stale"
            state["detail"] = "Claude usage is cached; run Claude Code once to refresh its status line."
        return state
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as error:
        return unavailable(
            "claude", "Claude Code", "claude",
            f"Claude Code state unreadable: {error}",
            reason=REASON_SOURCE_FAILED,
        )


def _agy_reconnect_marker() -> str:
    state_home = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    return os.path.join(state_home, "agent-meter", "agy-reconnect-required")


# A timeout latch expires. The first probe timeout waits 30 minutes and each
# consecutive timeout doubles that wait, up to 6 hours. login_required does not
# expire. A legacy plain-text file has no timestamp, so its age is the mtime
# and it expires after the base backoff. That keeps a pre-fix timeout file from
# pausing a headless host forever, and one later probe upgrades a real sign-in
# failure to a login_required latch.
_AGY_TIMEOUT_BACKOFF_BASE_SECONDS = 30 * 60
_AGY_TIMEOUT_BACKOFF_CAP_SECONDS = 6 * 60 * 60
_AGY_LEGACY_LATCH_SECONDS = _AGY_TIMEOUT_BACKOFF_BASE_SECONDS
_AGY_LATCH_KINDS = ("timeout", "login_required")


def _agy_timeout_backoff_seconds(attempts: int) -> float:
    try:
        count = int(attempts)
    except (TypeError, ValueError):
        count = 1
    if count < 1:
        count = 1
    delay = _AGY_TIMEOUT_BACKOFF_BASE_SECONDS * (2 ** min(count - 1, 16))
    return float(min(delay, _AGY_TIMEOUT_BACKOFF_CAP_SECONDS))


def _agy_epoch_iso(epoch: float) -> str:
    try:
        parsed = dt.datetime.fromtimestamp(float(epoch), tz=dt.UTC).replace(microsecond=0)
    except (OverflowError, OSError, ValueError):
        return "unknown"
    return parsed.isoformat().replace("+00:00", "Z")


def _agy_read_latch() -> dict[str, Any] | None:
    path = _agy_reconnect_marker()
    try:
        with open(path, encoding="utf-8") as stream:
            text = stream.read()
        mtime = os.path.getmtime(path)
    except FileNotFoundError:
        return None
    except OSError:
        # Present but unreadable. Fail closed so a poll cannot loop.
        return {
            "kind": "login_required",
            "at": time.time(),
            "attempts": 1,
            "legacy": False,
            "unreadable": True,
        }
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        payload = None
    if isinstance(payload, dict) and payload.get("kind") in _AGY_LATCH_KINDS:
        try:
            at = float(payload.get("at"))
        except (TypeError, ValueError):
            at = float(mtime)
        try:
            attempts = int(payload.get("attempts") or 1)
        except (TypeError, ValueError):
            attempts = 1
        if attempts < 1:
            attempts = 1
        return {"kind": str(payload["kind"]), "at": at, "attempts": attempts, "legacy": False}
    return {"kind": "login_required", "at": float(mtime), "attempts": 1, "legacy": True}


def _agy_latch_retry_epoch(latch: dict[str, Any]) -> float | None:
    """When the next probe is allowed. None means only Connect may clear it."""
    if latch.get("unreadable"):
        return None
    if latch.get("legacy"):
        return float(latch["at"]) + _AGY_LEGACY_LATCH_SECONDS
    if latch.get("kind") == "login_required":
        return None
    return float(latch["at"]) + _agy_timeout_backoff_seconds(int(latch.get("attempts") or 1))


def _agy_latch_blocks(latch: dict[str, Any] | None, now: float | None = None) -> bool:
    if latch is None:
        return False
    retry_at = _agy_latch_retry_epoch(latch)
    if retry_at is None:
        return True
    return (time.time() if now is None else now) < retry_at


def _agy_clear_reconnect_latch() -> None:
    try:
        os.remove(_agy_reconnect_marker())
    except OSError:
        return


def _agy_reconnect_pause_detail() -> str:
    latch = _agy_read_latch()
    if latch is None:
        return (
            "Antigravity background refresh paused after a timeout or login request. "
            "Use Connect to retry provider-owned sign-in. Agent Meter never accepts or stores a token."
        )
    kind = str(latch.get("kind") or "login_required")
    source = "legacy " if latch.get("legacy") else ""
    attempt = int(latch.get("attempts") or 1)
    retry_at = _agy_latch_retry_epoch(latch)
    if retry_at is None:
        when = "next retry is allowed only after Connect succeeds"
    else:
        when = f"next retry allowed at {_agy_epoch_iso(retry_at)}"
    return (
        f"Antigravity background refresh paused after a {source}{kind} latch (attempt {attempt}); "
        f"{when}. "
        "Use Connect to run provider-owned sign-in. Agent Meter never accepts or stores a token."
    )


_AGY_KEYRING_UNAVAILABLE_MARKERS = (
    "~/.gemini/antigravity-cli/cache/antigravity-keyring-unavailable",
    "~/.gemini/antigravity-cli/cache/jetski-keyring-unavailable",
    "~/.gemini/cache/antigravity-keyring-unavailable",
    "~/.gemini/cache/jetski-keyring-unavailable",
)


def _agy_keyring_unavailable_markers() -> tuple[str, ...]:
    return tuple(os.path.expanduser(path) for path in _AGY_KEYRING_UNAVAILABLE_MARKERS)


def _agy_keyring_cooldown_reason() -> str | None:
    # Provider-owned circuit breaker, not a credential. Respect its one-hour
    # cooldown without deleting it or interpreting its existence as logout.
    now = time.time()
    for marker in _agy_keyring_unavailable_markers():
        try:
            if now - os.stat(marker).st_mtime < 3600:
                return "keyring_cooldown"
        except FileNotFoundError:
            continue
        except OSError:
            return "refresh_paused"
    return None


def _agy_pause_reason() -> str | None:
    if _agy_latch_blocks(_agy_read_latch()):
        return "refresh_paused"
    return _agy_keyring_cooldown_reason()


def _agy_dbus_unix_path_missing(address: str) -> bool:
    for part in address.split(";"):
        if not part.startswith("unix:"):
            continue
        fields = dict(
            item.split("=", 1)
            for item in part[len("unix:"):].split(",")
            if "=" in item
        )
        if "abstract" in fields:
            return False
        path = fields.get("path")
        if path and not os.path.exists(path):
            return True
    return False


def _agy_subprocess_env() -> dict[str, str]:
    env = os.environ.copy()
    runtime_dir = env.get("XDG_RUNTIME_DIR", "").strip()
    if not runtime_dir or not os.path.isdir(runtime_dir):
        candidate = f"/run/user/{os.getuid()}"
        if os.path.isdir(candidate):
            runtime_dir = candidate
            env["XDG_RUNTIME_DIR"] = runtime_dir
        else:
            runtime_dir = ""
    if runtime_dir:
        bus_path = os.path.join(runtime_dir, "bus")
        dbus_addr = env.get("DBUS_SESSION_BUS_ADDRESS", "").strip()
        if (
            not dbus_addr
            or dbus_addr.startswith("autolaunch:")
            or _agy_dbus_unix_path_missing(dbus_addr)
        ) and os.path.exists(bus_path):
            env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={bus_path}"
    return env


def _agy_latch_reconnect(kind: str = "login_required") -> bool:
    if kind not in _AGY_LATCH_KINDS:
        kind = "login_required"
    path = _agy_reconnect_marker()
    existing = _agy_read_latch()
    if (
        kind == "timeout"
        and isinstance(existing, dict)
        and existing.get("kind") == "timeout"
        and not existing.get("legacy")
        and not existing.get("unreadable")
    ):
        try:
            attempts = int(existing.get("attempts") or 1) + 1
        except (TypeError, ValueError):
            attempts = 1
    else:
        attempts = 1
    if attempts < 1:
        attempts = 1
    payload = {"kind": kind, "at": int(time.time()), "attempts": attempts}
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(json.dumps(payload) + "\n")
        return True
    except OSError:
        return False


# CLI text only. These phrases select a pause; they are not parsed as credentials.
_AGY_LOGIN_HINTS = (
    "login required",
    "not logged in",
    "log in",
    "sign in",
    "oauth",
    "authentication required",
    "keyring timeout",
    "reauth",
)


def _agy_text_requires_login(*chunks: Any) -> bool:
    text = "\n".join(chunk for chunk in chunks if isinstance(chunk, str)).lower()
    return any(hint in text for hint in _AGY_LOGIN_HINTS)


def _agy_login_required() -> dict[str, Any]:
    latched = _agy_latch_reconnect()
    return unavailable(
        "antigravity", "Antigravity", "antigravity",
        ("Antigravity reported that sign-in is required. " +
         ("Background refresh is paused. " if latched else
          "Could not save the reconnect latch; background refresh may retry. ") +
         "Use Connect to run provider-owned sign-in."),
        reason="login_required",
    )


def _agy_refresh_paused(reason: str) -> dict[str, Any]:
    if reason == "keyring_cooldown":
        detail = (
            "Antigravity keyring is in its one-hour cooldown; background refresh is paused. "
            "An interactive login may still be valid."
        )
    else:
        detail = _agy_reconnect_pause_detail()
    return unavailable("antigravity", "Antigravity", "antigravity", detail, reason=reason)


def agy() -> dict[str, Any]:
    command = os.environ.get("AGENT_METER_AGY_BIN", "agy")
    if not _cli_installed(command):
        return _cli_not_installed(
            "antigravity",
            "Antigravity",
            "antigravity",
            f"{command} is not installed; install Antigravity (agy) and sign in to see usage.",
        )
    pause = _agy_pause_reason()
    if pause:
        return _agy_refresh_paused(pause)
    try:
        # Run in a new POSIX session (setsid) so agy's print-mode controlling-TTY
        # probe (/dev/tty) fails with ENXIO and aborts interactive browser OAuth
        # immediately when keyring or file credentials cannot be loaded.
        output = subprocess.run(
            [command, "-p", "/usage", "--output-format", "json", "--print-timeout", "15s"],
            check=True, capture_output=True, text=True, timeout=20,
            stdin=subprocess.DEVNULL, start_new_session=True, env=_agy_subprocess_env(),
        )
        try:
            payload = json.loads(output.stdout)
        except json.JSONDecodeError:
            cooldown = _agy_keyring_cooldown_reason()
            if cooldown:
                return _agy_refresh_paused(cooldown)
            if _agy_text_requires_login(output.stdout, output.stderr):
                return _agy_login_required()
            raise
        try:
            state = normalize_agy(payload)
        except (ValueError, KeyError, TypeError, AttributeError):
            cooldown = _agy_keyring_cooldown_reason()
            if cooldown:
                return _agy_refresh_paused(cooldown)
            if _agy_text_requires_login(output.stdout, output.stderr):
                return _agy_login_required()
            raise
        _agy_clear_reconnect_latch()
        return state
    except FileNotFoundError:
        return _cli_not_installed(
            "antigravity",
            "Antigravity",
            "antigravity",
            f"{command} is not installed; install Antigravity (agy) and sign in to see usage.",
        )
    except subprocess.TimeoutExpired:
        cooldown = _agy_keyring_cooldown_reason()
        if cooldown:
            return _agy_refresh_paused(cooldown)
        latched = _agy_latch_reconnect("timeout")
        return unavailable(
            "antigravity", "Antigravity", "antigravity",
            "Antigravity usage timed out. " +
            ("Background refresh is paused. " if latched else
             "Could not save the reconnect latch; background refresh may retry. ") +
            "Use Connect to run provider-owned sign-in.",
            reason=REASON_TIMEOUT,
        )
    except subprocess.CalledProcessError as error:
        cooldown = _agy_keyring_cooldown_reason()
        if cooldown:
            return _agy_refresh_paused(cooldown)
        if _agy_text_requires_login(error.stdout, error.stderr):
            return _agy_login_required()
        return unavailable(
            "antigravity", "Antigravity", "antigravity",
            f"Antigravity usage unavailable; run agy and sign in if prompted: {error}",
            reason=REASON_SOURCE_FAILED,
        )
    except (OSError, ValueError, KeyError, TypeError, AttributeError, json.JSONDecodeError, subprocess.SubprocessError) as error:
        return unavailable(
            "antigravity", "Antigravity", "antigravity",
            f"Antigravity usage unavailable; run agy and sign in if prompted: {error}",
            reason=REASON_SOURCE_FAILED,
        )


def _grok_max_age_seconds() -> float:
    try:
        return float(os.environ.get("AGENT_METER_GROK_MAX_AGE_SECONDS", "1800"))
    except ValueError:
        return 1800.0


def _grok_refresh_timeout_seconds() -> float:
    """Stay inside agent-meterd's default 30s command timeout."""
    try:
        return float(os.environ.get("AGENT_METER_GROK_REFRESH_TIMEOUT_SECONDS", "20"))
    except ValueError:
        return 20.0


def _parse_utc(value: Any) -> dt.datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.UTC)
    return parsed


def _billing_candidates(records: list[Any]) -> list[tuple[dt.datetime, dt.datetime, dict[str, Any]]]:
    """Usable ``billing: fetched credits config`` rows, oldest selection later.

    Rows without a usable usage percent or period end are ignored. This never
    reads auth state.
    """
    candidates: list[tuple[dt.datetime, dt.datetime, dict[str, Any]]] = []
    for record in records:
        if not isinstance(record, dict) or record.get("msg") != "billing: fetched credits config":
            continue
        ctx = record.get("ctx")
        config = ctx.get("config") if isinstance(ctx, dict) else None
        # Grok's local billing record reports credits *used*. Convert that to
        # the normalized remaining percentage used by the widget.
        used_percent = _number(config.get("creditUsagePercent")) if isinstance(config, dict) else None
        if used_percent is None or not 0 <= used_percent <= 100:
            continue
        observed = _parse_utc(record.get("ts"))
        period_end = _parse_utc(config.get("billingPeriodEnd")) if isinstance(config, dict) else None
        if observed is None or period_end is None or not isinstance(config, dict):
            continue
        candidates.append((observed, period_end, config))
    return candidates


def normalize_grok(records: list[Any], now: dt.datetime | None = None) -> dict[str, Any]:
    """Read only Grok's structured billing snapshots, never its auth state.

    Staleness comes from the billing record's own ``ts``. The newest snapshot
    is kept even after its billing period ends; an ended period is stale and
    does not keep a reset instant that is already in the past. This path does
    not consult OMP.
    """
    current = now or dt.datetime.now(dt.UTC)
    if current.tzinfo is None:
        current = current.replace(tzinfo=dt.UTC)
    candidates = _billing_candidates(records)
    if not candidates:
        raise ValueError("no Grok billing snapshot; start Grok Build once to refresh it")
    observed, period_end, config = max(candidates, key=lambda item: item[0])
    snapshot_age = max(0.0, (current - observed).total_seconds())
    period_ended = period_end <= current
    age_stale = snapshot_age > _grok_max_age_seconds()
    reset_at, reset_text = reset_label(config["billingPeriodEnd"])
    window: dict[str, Any] = {
        "id": "weekly",
        "label": "Weekly",
        "remaining_percent": round(100.0 - float(config["creditUsagePercent"]), 1),
    }
    # A reset instant that has already passed is not the next reset.
    if reset_at and not period_ended:
        window["resets_at"] = reset_at
    if reset_text and not period_ended:
        window["reset_label"] = reset_text
    if period_ended:
        detail = (
            "Grok usage snapshot is from a billing period that ended; "
            "start Grok Build to refresh"
        )
        stale = True
    elif age_stale:
        detail = (
            f"Grok usage snapshot is {snapshot_age / 60:.0f} minutes old; "
            "start Grok Build to refresh"
        )
        stale = True
    else:
        detail = f"Grok weekly usage snapshot from {observed.astimezone().strftime('%a %-I:%M %p')}"
        stale = False
    return {
        "id": "grok", "label": "Grok Build", "icon": "grok",
        "windows": [window], "status": "stale" if stale else "fresh",
        "detail": detail,
        "usage_url": "https://grok.com/#settings/usage",
    }


def normalize_omp_grok_usage(payload: dict[str, Any], now: dt.datetime | None = None) -> dict[str, Any]:
    """Normalize OMP's credential-safe xAI OAuth usage report.

    OMP owns its OAuth session and refreshes it internally. Agent Meter only
    consumes its usage report on stdout; it never reads OMP's auth store.

    A successful OMP read is a live report. ``now`` stamps that fetch. Payload
    clocks are not an observation age; Grok Build log staleness is separate.
    """
    # Stamp the live fetch. Callers pass ``now`` as the fetch time; the report
    # is fresh relative to that instant, so payload timestamps are ignored.
    fetched_at = now or dt.datetime.now(dt.UTC)
    if fetched_at.tzinfo is None:
        fetched_at = fetched_at.replace(tzinfo=dt.UTC)
    reports = payload.get("reports")
    if not isinstance(reports, list):
        raise ValueError("OMP returned no usage reports")
    choices: list[dict[str, Any]] = []
    selected_report: dict[str, Any] | None = None
    for report in reports:
        if not isinstance(report, dict) or report.get("provider") != "xai-oauth":
            continue
        limits = report.get("limits")
        if not isinstance(limits, list):
            continue
        for limit in limits:
            if not isinstance(limit, dict) or limit.get("status") not in ("ok", "warning", "exhausted"):
                continue
            identifier = str(limit.get("id", ""))
            if identifier == "xai-oauth:credits:1w":
                choices.append(limit)
                selected_report = report
    if not choices or selected_report is None:
        raise ValueError("OMP returned no shared Grok usage limit")
    selected = choices[0]
    amount = selected.get("amount")
    window = selected.get("window")
    if not isinstance(amount, dict) or not isinstance(window, dict):
        raise ValueError("OMP Grok usage limit has no amount or reset window")
    fraction = _number(amount.get("remainingFraction"))
    remaining = fraction * 100.0 if fraction is not None else _number(amount.get("remaining"))
    if remaining is None or not 0 <= remaining <= 100:
        raise ValueError("OMP Grok usage limit has no usable remaining percentage")
    reset_value = _number(window.get("resetsAt"))
    reset_at, reset_text = reset_label(reset_value)
    usage_window: dict[str, Any] = {
        "id": "weekly", "label": "Shared weekly",
        "remaining_percent": round(remaining, 1),
    }
    if reset_at:
        usage_window["resets_at"] = reset_at
    if reset_text:
        usage_window["reset_label"] = reset_text

    # ``fetched_at`` is the observation time. Age is zero for a report that
    # OMP just returned, including when the payload carries an older clock.
    if fetched_at.tzinfo is None:  # pragma: no cover - normalized above
        raise ValueError("OMP fetch stamp must be timezone-aware")
    return {
        "id": "grok", "label": "Grok", "icon": "grok",
        "windows": [usage_window], "status": "fresh",
        "detail": "Grok shared weekly credits via OMP OAuth",
        "usage_url": "https://grok.com/#settings/usage",
    }


def _omp_bin() -> str:
    omp = os.environ.get("AGENT_METER_OMP_BIN", "omp")
    if omp == "omp":
        bun_omp = os.path.expanduser("~/.bun/bin/omp")
        if os.path.isfile(bun_omp) and os.access(bun_omp, os.X_OK):
            omp = bun_omp
    return omp


def _grok_from_omp_status(now: dt.datetime | None = None) -> tuple[dict[str, Any] | None, bool]:
    """Return ``(live OMP report, timed_out)``."""
    omp = _omp_bin()
    try:
        environment = os.environ.copy()
        omp_dir = os.path.dirname(omp)
        if omp_dir:
            environment["PATH"] = f"{omp_dir}:{environment.get('PATH', '')}"
        output = subprocess.run(
            [omp, "usage", "--json", "--provider", "xai-oauth"],
            check=True, capture_output=True, text=True, timeout=30, env=environment,
        )
        fetched_at = now or dt.datetime.now(dt.UTC)
        return normalize_omp_grok_usage(json.loads(output.stdout), now=fetched_at), False
    except subprocess.TimeoutExpired:
        return None, True
    except (OSError, ValueError, json.JSONDecodeError, subprocess.SubprocessError):
        return None, False


def _grok_from_omp(now: dt.datetime | None = None) -> dict[str, Any] | None:
    """Return a live OMP report stamped with the fetch time, or None."""
    state, _ = _grok_from_omp_status(now)
    return state


def _grok_log_path() -> str:
    return os.environ.get("AGENT_METER_GROK_LOG", os.path.expanduser("~/.grok/logs/unified.jsonl"))


def _read_grok_log(log_path: str) -> list[Any]:
    records: list[Any] = []
    with open(log_path, encoding="utf-8") as stream:
        for line in stream:
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return records


def _newest_billing_time(records: list[Any]) -> dt.datetime | None:
    candidates = _billing_candidates(records)
    if not candidates:
        return None
    return max(candidates, key=lambda item: item[0])[0]


def _grok_log_needs_refresh(records: list[Any], now: dt.datetime | None) -> bool:
    """True when the log has no usable snapshot or the one it has is stale."""
    try:
        state = normalize_grok(records, now=now)
    except (ValueError, TypeError):
        return True
    return state.get("status") != "fresh"


def _grok_bin() -> str | None:
    """Grok CLI that owns billing refresh. An explicit override is not replaced."""
    override = os.environ.get("AGENT_METER_GROK_BIN")
    if override:
        return override
    found = shutil.which("grok")
    if found:
        return found
    bundled = os.path.expanduser("~/.grok/bin/grok")
    if os.path.isfile(bundled) and os.access(bundled, os.X_OK):
        return bundled
    return None


def _grok_refresh_cwd() -> str:
    """Private directory so a refresh session is not a user project session."""
    override = os.environ.get("AGENT_METER_GROK_REFRESH_CWD")
    if override:
        os.makedirs(override, exist_ok=True)
        return override
    state_home = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    path = os.path.join(state_home, "agent-meter", "grok-billing-refresh")
    os.makedirs(path, exist_ok=True)
    return path


def _remove_refresh_session(cwd: str) -> None:
    """Delete only the session directory Grok creates for the refresh cwd."""
    grok_home = os.environ.get("GROK_HOME") or os.path.expanduser("~/.grok")
    root = os.path.realpath(os.path.join(grok_home, "sessions"))
    encoded = urllib.parse.quote(os.path.abspath(cwd), safe="")
    target = os.path.realpath(os.path.join(root, encoded))
    if os.path.dirname(target) != root or not os.path.isdir(target):
        return
    shutil.rmtree(target, ignore_errors=True)


def _terminate_process_group(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (OSError, ProcessLookupError):
        proc.kill()
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (OSError, ProcessLookupError):
            proc.kill()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass


def _set_pty_size(fd: int) -> None:
    try:
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
    except OSError:
        pass


def _newest_billing_time_from_text(text: str) -> dt.datetime | None:
    records: list[Any] = []
    for line in text.splitlines():
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return _newest_billing_time(records)


def _read_appended_billing(log_path: str, offset: int) -> tuple[dt.datetime | None, int]:
    """Parse complete log lines appended after ``offset``.

    A trailing partial line stays unread so the next poll can finish it.
    """
    try:
        with open(log_path, "rb") as stream:
            stream.seek(0, os.SEEK_END)
            size = stream.tell()
            if size < offset:
                offset = 0
            stream.seek(offset)
            data = stream.read()
    except OSError:
        return None, offset
    if not data:
        return None, offset
    if not data.endswith(b"\n"):
        last_nl = data.rfind(b"\n")
        if last_nl == -1:
            return None, offset
        data = data[: last_nl + 1]
    text = data.decode("utf-8", errors="replace")
    return _newest_billing_time_from_text(text), offset + len(data)


def _grok_cli_installed() -> bool:
    binary = _grok_bin()
    return bool(binary and _cli_installed(binary))


def _refresh_grok_billing_snapshot_status(log_path: str, previous: dt.datetime | None) -> tuple[bool, bool]:
    """Start Grok long enough for it to append a newer billing snapshot.

    Returns ``(refreshed, timed_out)``.

    Grok writes ``billing: fetched credits config`` during session startup.
    ``grok usage`` on the shell route does not. The CLI is started on a
    private PTY, watched until a newer usable snapshot is appended or the
    deadline passes, then its process group is stopped. Stdout and stderr
    stay on that PTY and are discarded. Auth files are not read.
    """
    binary = _grok_bin()
    if not binary or not _cli_installed(binary):
        return False, False
    timeout = _grok_refresh_timeout_seconds()
    cwd = ""
    master: int | None = None
    slave: int | None = None
    proc: subprocess.Popen[bytes] | None = None
    timed_out = False
    try:
        cwd = _grok_refresh_cwd()
        try:
            offset = os.path.getsize(log_path)
        except OSError:
            offset = 0
        master, slave = pty.openpty()
        _set_pty_size(slave)
        flags = fcntl.fcntl(master, fcntl.F_GETFL)
        fcntl.fcntl(master, fcntl.F_SETFL, flags | os.O_NONBLOCK)
        environment = os.environ.copy()
        bin_dir = os.path.dirname(os.path.abspath(binary))
        if bin_dir:
            environment["PATH"] = f"{bin_dir}:{environment.get('PATH', '')}"
        proc = subprocess.Popen(
            [binary, "--no-alt-screen"],
            stdin=slave,
            stdout=slave,
            stderr=slave,
            cwd=cwd,
            start_new_session=True,
            close_fds=True,
            env=environment,
        )
        os.close(slave)
        slave = None
        deadline = time.monotonic() + timeout
        selector = selectors.DefaultSelector()
        selector.register(master, selectors.EVENT_READ)
        try:
            while time.monotonic() < deadline:
                observed, offset = _read_appended_billing(log_path, offset)
                if observed is not None and (previous is None or observed > previous):
                    return True, False
                if proc.poll() is not None:
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    break
                events = selector.select(timeout=min(0.2, remaining))
                pty_closed = False
                for key, _ in events:
                    try:
                        chunk = os.read(key.fd, 65536)
                    except OSError:
                        continue
                    if chunk == b"":
                        pty_closed = True
                # A closed PTY stays readable. Sleep so the log poll does not spin.
                if pty_closed:
                    time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
            else:
                timed_out = proc.poll() is None
        finally:
            selector.close()
        observed, _offset = _read_appended_billing(log_path, offset)
        refreshed = observed is not None and (previous is None or observed > previous)
        return refreshed, (timed_out and not refreshed)
    except (OSError, subprocess.SubprocessError):
        try:
            observed, _offset = _read_appended_billing(log_path, 0)
        except OSError:
            return False, False
        return observed is not None and (previous is None or observed > previous), False
    finally:
        if slave is not None:
            try:
                os.close(slave)
            except OSError:
                pass
        if proc is not None:
            _terminate_process_group(proc)
        if master is not None:
            try:
                os.close(master)
            except OSError:
                pass
        if cwd:
            try:
                _remove_refresh_session(cwd)
            except OSError:
                pass


def _refresh_grok_billing_snapshot(log_path: str, previous: dt.datetime | None) -> bool:
    refreshed, _ = _refresh_grok_billing_snapshot_status(log_path, previous)
    return refreshed


def _grok_from_log(now: dt.datetime | None = None, *, omp_timed_out: bool = False) -> dict[str, Any]:
    """Normalize the Grok Build log, refreshing a stale snapshot first.

    This path does not invoke OMP and does not read Grok's auth store. When
    the newest billing snapshot is missing, older than the max age, or from a
    billing period that has ended, Grok is started so it can append a new
    snapshot. The TUI is not left running.
    """
    log_path = _grok_log_path()
    records: list[Any] | None
    try:
        records = _read_grok_log(log_path)
    except OSError:
        records = None
    refresh_timed_out = False
    if records is None or _grok_log_needs_refresh(records, now):
        previous = _newest_billing_time(records or [])
        refreshed, refresh_timed_out = _refresh_grok_billing_snapshot_status(log_path, previous)
        if refreshed:
            try:
                records = _read_grok_log(log_path)
            except OSError:
                records = None
    if records is None and not omp_timed_out and not _cli_installed(_omp_bin()) and not _grok_cli_installed():
        return _cli_not_installed(
            "grok",
            "Grok Build",
            "grok",
            "grok is not installed; install Grok Build and sign in to see usage.",
        )
    try:
        if records is None:
            raise OSError(log_path)
        return normalize_grok(records, now=now)
    except (OSError, ValueError, TypeError) as error:
        reason = REASON_TIMEOUT if (refresh_timed_out or omp_timed_out) else REASON_SOURCE_FAILED
        return unavailable(
            "grok", "Grok Build", "grok",
            f"Grok usage unavailable; start Grok Build once after signing in: {error}",
            reason=reason,
        )


def grok(now: dt.datetime | None = None) -> dict[str, Any]:
    """Prefer a live OMP report; otherwise read the Grok Build log on its own."""
    omp_state, omp_timed_out = _grok_from_omp_status(now)
    if omp_state is not None:
        return omp_state
    return _grok_from_log(now, omp_timed_out=omp_timed_out)


def unavailable_provider(name: str) -> dict[str, Any]:
    messages = {
        "grok": ("Grok Build", "grok", "Grok Build CLI has no supported local quota or status-line export."),
        "copilot": ("GitHub Copilot", "copilot", "No supported local remaining-limit adapter is configured."),
        "claude": ("Claude Code", "claude", "No supported local remaining-limit adapter is configured."),
    }
    label, icon, detail = messages.get(name, (name.title(), "generic", "No supported local remaining-limit adapter is configured."))
    return unavailable(name, label, icon, detail)

def claude_window(identifier: str, label: str, bucket: Any) -> dict[str, Any] | None:
    """Normalize Claude Code status-line rate-limit buckets."""
    if not isinstance(bucket, dict):
        return None
    used = bucket.get("used_percentage")
    if not isinstance(used, (int, float)) or isinstance(used, bool) or not 0 <= float(used) <= 100:
        return None
    result: dict[str, Any] = {
        "id": identifier,
        "label": label,
        "remaining_percent": 100.0 - float(used),
    }
    reset_at, reset_text = reset_label(bucket.get("resets_at"))
    if reset_at:
        result["resets_at"] = reset_at
    if reset_text:
        result["reset_label"] = reset_text
    return result


def normalize_claude(payload: dict[str, Any]) -> dict[str, Any]:
    limits = payload.get("rate_limits")
    if not isinstance(limits, dict):
        raise ValueError("Claude status line has no rate_limits object")
    windows = []
    for identifier, label in (("five_hour", "5 hours"), ("seven_day", "Weekly")):
        window = claude_window(identifier, label, limits.get(identifier))
        if window:
            windows.append(window)
    if not windows:
        raise ValueError("Claude status line has no usable rate-limit windows")
    return {
        "id": "claude", "label": "Claude Code", "icon": "claude",
        "windows": windows, "status": "fresh",
        "detail": "Claude Code status-line rate limits",
        "usage_url": "https://claude.ai/settings/usage",
    }


def write_state_file(path: str, state: dict[str, Any]) -> None:
    """Atomically publish state, retaining no raw status-line input."""
    destination = os.path.abspath(os.path.expanduser(path))
    os.makedirs(os.path.dirname(destination), mode=0o700, exist_ok=True)
    os.chmod(os.path.dirname(destination), 0o700)
    fd, temporary = tempfile.mkstemp(prefix=".agent-meter-", dir=os.path.dirname(destination), text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(state, stream, separators=(",", ":"))
            stream.write("\n")
            stream.flush()
            os.fchmod(stream.fileno(), 0o600)
        os.replace(temporary, destination)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def _claude_state_has_usage(path: str) -> bool:
    """Whether the saved Claude state already holds a real remaining percent."""
    try:
        with open(os.path.abspath(os.path.expanduser(path)), encoding="utf-8") as stream:
            saved = json.load(stream)
    except (OSError, ValueError):
        return False
    if not isinstance(saved, dict) or saved.get("id") != "claude":
        return False
    windows = saved.get("windows")
    return isinstance(windows, list) and any(
        isinstance(window, dict) and _number(window.get("remaining_percent")) is not None
        for window in windows
    )


def claude_statusline() -> int:
    parser = argparse.ArgumentParser(description="Consume Claude Code status-line JSON")
    parser.add_argument("--output", default=os.path.join(os.environ.get("XDG_STATE_HOME", os.path.expanduser("~/.local/state")), "agent-meter", "claude.json"))
    args = parser.parse_args(sys.argv[1:])
    try:
        payload = json.load(sys.stdin)
        state = normalize_claude(payload)
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as error:
        # Claude Code omits rate_limits until a session's first API response,
        # so every new session sends payloads without them. Keep the last real
        # reading rather than replacing it with "unavailable".
        if _claude_state_has_usage(args.output):
            return 0
        state = unavailable("claude", "Claude Code", "claude", f"Claude Code usage unavailable: {error}")
    write_state_file(args.output, state)
    return 0


def copilot_json(command: list[str]) -> Any:
    result = subprocess.run(command, check=True, capture_output=True, text=True, timeout=20)
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError:
        return result.stdout.strip()


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def normalize_copilot(payload: Any, allowance: float | None = None) -> dict[str, Any]:
    """Normalize GitHub billing usage."""
    used = None
    unit = "AI credits"
    # 1. Check for usageItems array from /settings/billing/usage
    if isinstance(payload, dict) and "usageItems" in payload:
        items = payload.get("usageItems") or []
        copilot_items = [
            item for item in items
            if isinstance(item, dict) and (
                "copilot" in str(item.get("product", "")).lower()
                or "copilot" in str(item.get("sku", "")).lower()
            )
        ]
        if copilot_items:
            by_month: dict[str, float] = {}
            undated = 0.0
            for item in copilot_items:
                date_str = str(item.get("date", ""))[:7]  # YYYY-MM
                qty = next((value for key in ("grossQuantity", "quantity", "netQuantity")
                            if (value := _number(item.get(key))) is not None), 0.0)
                if date_str:
                    by_month[date_str] = by_month.get(date_str, 0.0) + qty
                else:
                    undated += qty
                if "request" in str(item.get("unitType", "")).lower() or \
                        "request" in str(item.get("sku", "")).lower():
                    unit = "premium requests"
            if by_month:
                latest_month = max(by_month.keys())
                used = by_month[latest_month]
            elif undated:
                used = undated

    # 2. Check for aggregate total_credits / used_credits in dict / list
    if used is None:
        candidates = payload if isinstance(payload, list) else [payload]
        for item in candidates:
            if not isinstance(item, dict):
                continue
            for key in ("total_credits", "total_premium_requests", "used_credits", "used"):
                used = _number(item.get(key))
                if used is not None:
                    break
            if used is None and isinstance(item.get("usage"), dict):
                usage = item["usage"]
                for key in ("total_credits", "total_premium_requests", "used_credits", "used"):
                    used = _number(usage.get(key))
                    if used is not None:
                        break
            if used is not None:
                break

    # 3. Check for generic usage rows
    if used is None:
        rows = payload.get("usage") if isinstance(payload, dict) else payload
        if isinstance(rows, list):
            quantities = []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                value = next((_number(row.get(key)) for key in ("quantity", "credits", "premium_requests", "requests", "total") if _number(row.get(key)) is not None), None)
                if value is not None:
                    quantities.append(value)
            if quantities:
                used = sum(quantities)

    if used is None:
        raise ValueError("GitHub billing response has no credit usage")

    if allowance is None:
        return unavailable(
            "copilot", "GitHub Copilot", "copilot",
            f"GitHub reports {used:.1f} {unit} used this month. Set an explicit "
            "allowance in ~/.config/agent-meter/copilot.json to calculate remaining usage.",
        )
    if allowance <= 0:
        raise ValueError("Copilot allowance must be greater than zero")

    remaining_percent = max(0.0, min(100.0, 100.0 - (used / allowance * 100.0)))
    detail = f"{used:.1f} of {allowance:g} {unit} used this month"
    return {
        "id": "copilot",
        "label": "GitHub Copilot",
        "icon": "copilot",
        "windows": [
            {
                "id": "monthly",
                "label": "Monthly",
                "remaining_percent": round(remaining_percent, 1),
                "reset_label": "Reset unknown",
            }
        ],
        "status": "fresh",
        "detail": detail,
        "usage_url": "https://github.com/settings/billing",
    }


def copilot_allowance() -> float | None:
    raw = os.environ.get("AGENT_METER_COPILOT_ALLOWANCE")
    if raw is None:
        config_home = os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config"))
        path = os.path.join(config_home, "agent-meter", "copilot.json")
        try:
            with open(path, encoding="utf-8") as stream:
                value = json.load(stream).get("allowance")
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                raw = str(value)
        except (OSError, AttributeError, TypeError, ValueError, json.JSONDecodeError):
            pass
    if raw is None:
        return None
    allowance = float(raw)
    if allowance <= 0:
        raise ValueError("Copilot allowance must be greater than zero")
    return allowance


def normalize_copilot_quota(payload: Any, now: dt.datetime | None = None) -> dict[str, Any]:
    now = now or dt.datetime.now(dt.UTC)
    snapshots = payload.get("quotaSnapshots") if isinstance(payload, dict) else None
    if not isinstance(snapshots, dict):
        raise ValueError("Copilot returned no account quota snapshots")
    preferred = snapshots.get("premium_interactions")
    selected = [("premium_interactions", preferred)] if isinstance(preferred, dict) else list(snapshots.items())
    windows: list[dict[str, Any]] = []
    details: list[str] = []
    labels = {
        "premium_interactions": "Premium monthly",
        "chat": "Chat monthly",
        "completions": "Completions monthly",
    }
    for identifier, snapshot in selected:
        if not isinstance(snapshot, dict):
            continue
        remaining = _number(snapshot.get("remainingPercentage"))
        entitlement = _number(snapshot.get("entitlementRequests"))
        used = _number(snapshot.get("usedRequests"))
        if remaining is None:
            continue
        reset_at, reset_text = reset_label(snapshot.get("resetDate"))
        # Observed SDK reset dates can coincide with the fetch time.
        # An elapsed timestamp cannot describe the next quota reset.
        if reset_at and dt.datetime.fromisoformat(reset_at.replace("Z", "+00:00")) <= now:
            reset_at, reset_text = None, None
        window: dict[str, Any] = {
            "id": str(identifier),
            "label": labels.get(str(identifier), str(identifier).replace("_", " ").title()),
            "remaining_percent": max(0.0, min(100.0, round(remaining, 1))),
            "reset_label": "Reset unknown",
        }
        if reset_at:
            window["resets_at"] = reset_at
        if reset_text:
            window["reset_label"] = reset_text
        windows.append(window)
        if entitlement == -1:
            details.append(f"{window['label']}: unlimited")
        elif used is not None and entitlement is not None:
            details.append(f"{window['label']}: {used:g} of {entitlement:g} used")
    if not windows:
        raise ValueError("Copilot returned no usable account quota")
    return {
        "id": "copilot", "label": "GitHub Copilot", "icon": "copilot",
        "windows": windows, "status": "fresh",
        "detail": "; ".join(details) or "GitHub Copilot account quota",
        "usage_url": "https://github.com/settings/copilot/features",
    }


def copilot() -> dict[str, Any]:
    if not _cli_installed("node"):
        return _cli_not_installed(
            "copilot",
            "GitHub Copilot",
            "copilot",
            "node is not installed; install Node.js and Copilot CLI to see usage.",
        )
    try:
        data_home = os.environ.get("XDG_DATA_HOME", os.path.expanduser("~/.local/share"))
        helper = os.environ.get(
            "AGENT_METER_COPILOT_QUOTA_HELPER",
            os.path.join(data_home, "agent-meter", "copilot-sdk", "copilot_quota.mjs"),
        )
        payload = copilot_json(["node", helper])
        return normalize_copilot_quota(payload)
    except FileNotFoundError:
        return _cli_not_installed(
            "copilot",
            "GitHub Copilot",
            "copilot",
            "node is not installed; install Node.js and Copilot CLI to see usage.",
        )
    except subprocess.TimeoutExpired as error:
        return unavailable(
            "copilot", "GitHub Copilot", "copilot",
            f"GitHub Copilot quota unavailable; launch Copilot CLI and use /login once: {error}",
            reason=REASON_TIMEOUT,
        )
    except (OSError, ValueError, TypeError, json.JSONDecodeError, subprocess.SubprocessError) as error:
        return unavailable(
            "copilot", "GitHub Copilot", "copilot",
            f"GitHub Copilot quota unavailable; launch Copilot CLI and use /login once: {error}",
            reason=REASON_SOURCE_FAILED,
        )


_MUSE_CLIENT_VERSION = "0.2.0"
_MUSE_PROBE_TIMEOUT_SECONDS = 120.0
_MUSE_PROBE_INTERVAL_DEFAULT = 3600.0
_MUSE_PROBE_INTERVAL_MIN = 900.0
_MUSE_PROBE_LOG_MAX_LINES = 200
_MUSE_PROBE_TEXT = "Reply with just: ok"
_MUSE_PROBE_DETAIL_STARTED = "probe started"
_MUSE_PROBE_DETAIL_SUCCESS = "usage observed"
_MUSE_PROBE_DETAIL_TIMEOUT = "probe timed out"
_MUSE_PROBE_DETAIL_EMPTY = "usage/read returned no usage"
_MUSE_PROBE_DETAIL_UNREADABLE = "probe state unreadable"
# Muse 1.4.7 keeps SubscriptionUsage only in the memory of the host process
# that made a model call. Nothing on disk and no other process can read it.
_MUSE_NOT_REPORTED = (
    "Muse keeps subscription usage only in the memory of the process that made a model call "
    "and writes none to disk; enable the opt-in probe (AGENT_METER_MUSE_PROBE=1 or "
    "~/.config/agent-meter/muse.json) to let agent-meter make one minimal Muse call per interval"
)


def uuid7() -> str:
    """Return one lowercase RFC 9562 UUIDv7.

    Muse command ids are client-minted UUIDv7s. The 48-bit prefix is the Unix
    time in milliseconds, the version nibble is 7, and the variant bits are
    the RFC 4122 value ``10``.
    """
    unix_ms = int(time.time() * 1000) & ((1 << 48) - 1)
    random_bits = int.from_bytes(os.urandom(10), "big")
    rand_a = (random_bits >> 62) & 0xFFF
    rand_b = random_bits & ((1 << 62) - 1)
    value = (unix_ms << 80) | (0x7 << 76) | (rand_a << 64) | (0b10 << 62) | rand_b
    hexed = f"{value:032x}"
    return f"{hexed[:8]}-{hexed[8:12]}-{hexed[12:16]}-{hexed[16:20]}-{hexed[20:]}"


def _muse_max_age_seconds() -> float:
    try:
        return float(os.environ.get("AGENT_METER_MUSE_MAX_AGE_SECONDS", "1800"))
    except ValueError:
        return 1800.0


def _muse_timeout_seconds() -> float:
    try:
        return float(os.environ.get("AGENT_METER_MUSE_TIMEOUT", "20"))
    except ValueError:
        return 20.0


def _muse_probe_timeout_seconds() -> float:
    """Probe deadline. ``AGENT_METER_MUSE_PROBE_TIMEOUT_SECONDS`` overrides the 120s default."""
    raw = os.environ.get("AGENT_METER_MUSE_PROBE_TIMEOUT_SECONDS")
    if raw is None or not raw.strip():
        return _MUSE_PROBE_TIMEOUT_SECONDS
    try:
        value = float(raw)
    except ValueError:
        return _MUSE_PROBE_TIMEOUT_SECONDS
    if value <= 0 or value != value or value == float("inf"):
        return _MUSE_PROBE_TIMEOUT_SECONDS
    return value


def _muse_state_dir() -> str:
    state_home = os.environ.get("XDG_STATE_HOME", os.path.expanduser("~/.local/state"))
    return os.path.join(state_home, "agent-meter")


def _muse_cache_path() -> str:
    return os.path.join(_muse_state_dir(), "muse-usage.json")


def _muse_probe_state_path() -> str:
    return os.path.join(_muse_state_dir(), "muse-probe.json")


def _muse_probe_log_path() -> str:
    return os.path.join(_muse_state_dir(), "muse-probe.log")


def _muse_config_path() -> str:
    config_home = os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config"))
    return os.path.join(config_home, "agent-meter", "muse.json")


def _muse_config() -> dict[str, Any]:
    try:
        with open(_muse_config_path(), encoding="utf-8") as stream:
            payload = json.load(stream)
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _muse_probe_enabled() -> bool:
    """The probe is off unless the env switch or the config file turns it on."""
    raw = os.environ.get("AGENT_METER_MUSE_PROBE")
    if raw is not None and raw.strip().lower() in {"1", "true", "yes", "on"}:
        return True
    return _muse_config().get("probe") is True


def _muse_probe_interval_seconds() -> float:
    raw = _muse_config().get("probe_interval_seconds", _MUSE_PROBE_INTERVAL_DEFAULT)
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return _MUSE_PROBE_INTERVAL_DEFAULT
    if value != value:  # NaN
        return _MUSE_PROBE_INTERVAL_DEFAULT
    if value < _MUSE_PROBE_INTERVAL_MIN:
        return _MUSE_PROBE_INTERVAL_MIN
    return value


def _muse_cache_age_seconds() -> float | None:
    """Age of a usable cache file, or None when there is nothing to reuse."""
    if _read_muse_cache() is None:
        return None
    try:
        age = time.time() - os.path.getmtime(_muse_cache_path())
    except OSError:
        return None
    return max(0.0, age)


def _utc_stamp(moment: dt.datetime) -> str:
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=dt.UTC)
    return moment.astimezone(dt.UTC).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_utc_timestamp(value: Any) -> dt.datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(dt.UTC)


def _safe_probe_detail(detail: str) -> str:
    """Short probe text. Never keep tokens, authorization material, or the tier id."""
    text = " ".join(str(detail).split())
    lowered = text.lower()
    if any(word in lowered for word in ("tier", "token", "bearer", "authorization", "secret")):
        return "probe failed"
    if len(text) > 180:
        text = text[:180]
    return text or "probe failed"


class _ProbeAttempt:
    """One opt-in probe, from the pre-turn ``started`` record through the final outcome."""

    def __init__(self) -> None:
        self.started_at: dt.datetime | None = None
        self.started_monotonic: float | None = None
        self.marked = False
        self.finished = False


def _read_muse_probe_state() -> tuple[str, dict[str, Any] | None]:
    """Return ``missing``, ``ok``, or ``unreadable`` plus the payload when it is ok.

    A missing file means this host has not recorded an attempt yet. Anything
    we cannot parse fails closed so a broken file cannot cause a probe on
    every refresh.
    """
    path = _muse_probe_state_path()
    try:
        with open(path, encoding="utf-8") as stream:
            payload = json.load(stream)
    except FileNotFoundError:
        return "missing", None
    except (OSError, json.JSONDecodeError):
        return "unreadable", None
    if not isinstance(payload, dict):
        return "unreadable", None
    if _parse_utc_timestamp(payload.get("last_attempt_at")) is None:
        return "unreadable", None
    outcome = payload.get("outcome")
    detail = payload.get("detail")
    if not isinstance(outcome, str) or not outcome or not isinstance(detail, str):
        return "unreadable", None
    return "ok", payload


def _write_probe_file(payload: dict[str, Any]) -> None:
    """Atomically publish muse-probe.json (tmp + rename, mode 600)."""
    path = _muse_probe_state_path()
    # A directory where the state file should be is unreadable as JSON.
    # Remove an empty one so the rewrite can land; a non-empty one still fails closed.
    if os.path.isdir(path):
        os.rmdir(path)
    write_state_file(path, payload)


def _append_probe_log(when: dt.datetime, outcome: str, duration_ms: int, detail: str) -> None:
    """Append one JSON line and print the same line to stderr. Keep the last 200."""
    entry = {
        "ts": _utc_stamp(when),
        "outcome": outcome,
        "duration_ms": int(duration_ms),
        "detail": detail,
    }
    line = json.dumps(entry, separators=(",", ":"))
    try:
        sys.stderr.write(line + "\n")
        sys.stderr.flush()
    except OSError:
        pass
    path = _muse_probe_log_path()
    directory = os.path.dirname(path)
    try:
        os.makedirs(directory, mode=0o700, exist_ok=True)
    except OSError:
        return
    kept: list[str] = []
    try:
        with open(path, encoding="utf-8") as stream:
            for existing in stream:
                stripped = existing.strip()
                if stripped:
                    kept.append(stripped)
    except FileNotFoundError:
        kept = []
    except OSError:
        return
    kept.append(line)
    if len(kept) > _MUSE_PROBE_LOG_MAX_LINES:
        kept = kept[-_MUSE_PROBE_LOG_MAX_LINES:]
    fd, temporary = tempfile.mkstemp(prefix=".agent-meter-", dir=directory, text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write("\n".join(kept) + "\n")
            stream.flush()
            os.fchmod(stream.fileno(), 0o600)
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def _emit_probe_record(
    when: dt.datetime,
    outcome: str,
    detail: str,
    *,
    duration_ms: int | None = None,
) -> dict[str, Any]:
    """Write muse-probe.json. Final outcomes also append the log line."""
    safe = _safe_probe_detail(detail)
    payload = {
        "last_attempt_at": _utc_stamp(when),
        "outcome": outcome,
        "detail": safe,
    }
    _write_probe_file(payload)
    if outcome != "started":
        _append_probe_log(dt.datetime.now(dt.UTC), outcome, 0 if duration_ms is None else duration_ms, safe)
    return payload


def _mark_probe_started(attempt: _ProbeAttempt) -> None:
    """Record ``started`` before any probe turn so a hang still counts as an attempt."""
    if attempt.marked:
        return
    attempt.started_at = dt.datetime.now(dt.UTC)
    attempt.started_monotonic = time.monotonic()
    _emit_probe_record(attempt.started_at, "started", _MUSE_PROBE_DETAIL_STARTED)
    attempt.marked = True


def _probe_duration_ms(attempt: _ProbeAttempt) -> int:
    if attempt.started_monotonic is None:
        return 0
    return max(0, int(round((time.monotonic() - attempt.started_monotonic) * 1000)))


def _finish_probe(attempt: _ProbeAttempt, outcome: str, detail: str) -> None:
    """Replace ``started`` with the final outcome, keeping the original attempt time."""
    if not attempt.marked or attempt.finished:
        return
    when = attempt.started_at or dt.datetime.now(dt.UTC)
    try:
        _emit_probe_record(when, outcome, detail, duration_ms=_probe_duration_ms(attempt))
    except OSError:
        try:
            sys.stderr.write(
                json.dumps({
                    "ts": _utc_stamp(dt.datetime.now(dt.UTC)),
                    "outcome": outcome,
                    "duration_ms": _probe_duration_ms(attempt),
                    "detail": _safe_probe_detail(detail),
                }, separators=(",", ":"))
                + "\n"
            )
        except OSError:
            pass
    attempt.finished = True


def _probe_throttle_detail(payload: dict[str, Any]) -> str:
    """Unavailable detail: when the last probe ran, its outcome, and when the next one is allowed."""
    last_dt = _parse_utc_timestamp(payload.get("last_attempt_at"))
    outcome = payload.get("outcome")
    if last_dt is None or not isinstance(outcome, str) or not outcome:
        return "Muse probe throttled: probe state unreadable"
    next_dt = last_dt + dt.timedelta(seconds=_muse_probe_interval_seconds())
    return (
        f"Muse probe throttled: last attempt at {_utc_stamp(last_dt)} "
        f"outcome {outcome}; next probe allowed at {_utc_stamp(next_dt)}"
    )


def _attempt_is_due(payload: dict[str, Any]) -> bool:
    last_dt = _parse_utc_timestamp(payload.get("last_attempt_at"))
    if last_dt is None:
        return False
    elapsed = (dt.datetime.now(dt.UTC) - last_dt).total_seconds()
    return elapsed > _muse_probe_interval_seconds()


def _muse_probe_gate() -> tuple[bool, dict[str, Any] | None]:
    """Return ``(should_probe, throttle_state)``.

    Every probe is gated on ``last_attempt_at + probe_interval_seconds``,
    whatever the previous outcome and whatever ``muse-usage.json`` contains.
    A missing attempt file still honors a fresh usage cache so an upgrade
    does not immediately spend a turn. An unreadable attempt file fails
    closed: no probe, rewrite it as a failure, and treat that as an attempt.
    """
    if not _muse_probe_enabled():
        return False, None
    status, payload = _read_muse_probe_state()
    if status == "unreadable":
        try:
            recorded = _emit_probe_record(
                dt.datetime.now(dt.UTC),
                "failure",
                _MUSE_PROBE_DETAIL_UNREADABLE,
                duration_ms=0,
            )
        except OSError:
            recorded = {
                "last_attempt_at": _utc_stamp(dt.datetime.now(dt.UTC)),
                "outcome": "failure",
                "detail": _MUSE_PROBE_DETAIL_UNREADABLE,
            }
        return False, recorded
    if status == "ok" and payload is not None:
        if _attempt_is_due(payload):
            return True, None
        return False, payload
    age = _muse_cache_age_seconds()
    if age is None or age > _muse_probe_interval_seconds():
        return True, None
    return False, None


def _read_muse_cache() -> dict[str, Any] | None:
    try:
        with open(_muse_cache_path(), encoding="utf-8") as stream:
            payload = json.load(stream)
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    payload.pop("tier", None)
    if isinstance(payload.get("window"), dict) or isinstance(payload.get("weekly"), dict):
        return payload
    return None


def _coerce_muse_usage(payload: dict[str, Any]) -> dict[str, Any] | None:
    """Accept a SubscriptionUsage object or a ``{"usage": SubscriptionUsage}`` wrapper.

    ``tier`` is an account id and is never kept.
    """
    if not isinstance(payload, dict):
        return None
    usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else payload
    if not isinstance(usage, dict) or not usage:
        return None
    if not (
        isinstance(usage.get("window"), dict)
        or isinstance(usage.get("weekly"), dict)
        or "observedAtMs" in usage
    ):
        return None
    cleaned = dict(usage)
    cleaned.pop("tier", None)
    return cleaned


def _muse_duration_label(bucket: dict[str, Any]) -> str:
    mins = bucket.get("windowDurationMins")
    if isinstance(mins, bool) or not isinstance(mins, (int, float)):
        return "Session"
    whole = int(mins)
    if whole > 0 and whole % 60 == 0:
        return f"{whole // 60}h"
    if whole > 0:
        return f"{whole}m"
    return "Session"


def _muse_window(
    identifier: str,
    label: str,
    bucket: Any,
    now: dt.datetime,
) -> tuple[dict[str, Any] | None, bool]:
    if not isinstance(bucket, dict):
        return None, False
    used = _number(bucket.get("usedPercent"))
    if used is None or not math.isfinite(used):
        return None, False
    # usedPercent may exceed 100. Remaining is clamped to 0..100.
    remaining = max(0.0, min(100.0, 100.0 - float(used)))
    window: dict[str, Any] = {
        "id": identifier,
        "label": label,
        "remaining_percent": round(remaining, 1),
    }
    reset_ms = _number(bucket.get("resetsAtMs"))
    if reset_ms is None:
        return window, False
    try:
        reset_dt = dt.datetime.fromtimestamp(float(reset_ms) / 1000.0, tz=dt.UTC)
    except (OverflowError, OSError, ValueError):
        return window, False
    if reset_dt <= now:
        return window, True
    reset_at, reset_text = reset_label(reset_ms)
    if reset_at:
        window["resets_at"] = reset_at
    if reset_text:
        window["reset_label"] = reset_text
    return window, False


def normalize_muse(payload: dict[str, Any], now: dt.datetime | None = None) -> dict[str, Any]:
    """Normalize a Muse SubscriptionUsage observation.

    ``window`` becomes the ``session`` window (its label comes from
    ``windowDurationMins``, for example ``5h``). ``weekly`` stays ``weekly``.
    ``tier`` is omitted. A reset instant that has already passed keeps the last
    measured percentage, drops ``resets_at``, and marks the provider stale. Age
    is taken from ``observedAtMs``.
    """
    current = now or dt.datetime.now(dt.UTC)
    if current.tzinfo is None:
        current = current.replace(tzinfo=dt.UTC)
    usage = _coerce_muse_usage(payload)
    if usage is None:
        raise ValueError("Muse returned no subscription usage")
    windows: list[dict[str, Any]] = []
    reset_passed = False
    session_bucket = usage.get("window")
    if isinstance(session_bucket, dict):
        window, passed = _muse_window("session", _muse_duration_label(session_bucket), session_bucket, current)
        if window:
            windows.append(window)
            reset_passed = reset_passed or passed
    weekly_bucket = usage.get("weekly")
    if isinstance(weekly_bucket, dict):
        window, passed = _muse_window("weekly", "Weekly", weekly_bucket, current)
        if window:
            windows.append(window)
            reset_passed = reset_passed or passed
    if not windows:
        raise ValueError("Muse returned no usable usage windows")

    observed_ms = _number(usage.get("observedAtMs"))
    age_seconds: float | None
    if observed_ms is None:
        age_stale = True
        age_seconds = None
    else:
        try:
            observed = dt.datetime.fromtimestamp(float(observed_ms) / 1000.0, tz=dt.UTC)
        except (OverflowError, OSError, ValueError):
            observed = None
        if observed is None:
            age_stale = True
            age_seconds = None
        else:
            age_seconds = max(0.0, (current - observed).total_seconds())
            age_stale = age_seconds > _muse_max_age_seconds()
    stale = age_stale or reset_passed
    if reset_passed:
        detail = "Muse usage window has reset; run muse once to refresh"
    elif age_stale:
        minutes = 0.0 if age_seconds is None else age_seconds / 60.0
        detail = f"Muse usage snapshot is {minutes:.0f} minutes old; run muse once to refresh"
    else:
        detail = "Muse subscription usage"
    state = {
        "id": "muse",
        "label": "Muse",
        "icon": "muse",
        "windows": windows,
        "status": "stale" if stale else "fresh",
        "detail": detail,
    }
    encoded = json.dumps(state)
    if "tier" in state or "REDACTED_TIER" in encoded:
        raise ValueError("Muse tier must not be included in provider output")
    return state


def _muse_requests() -> list[dict[str, Any]]:
    return [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"clientInfo": {"name": "agent_meter", "version": _MUSE_CLIENT_VERSION}},
        },
        {"jsonrpc": "2.0", "method": "initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "usage/read"},
    ]


def _live_muse_usage(
    result: dict[str, Any] | None,
    notification: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Prefer usage/read's SubscriptionUsage, else a prior usage/changed params."""
    if isinstance(result, dict) and isinstance(result.get("usage"), dict):
        usage = _coerce_muse_usage(result)
        if usage is not None and (
            isinstance(usage.get("window"), dict) or isinstance(usage.get("weekly"), dict)
        ):
            return usage
    if isinstance(notification, dict):
        usage = _coerce_muse_usage(notification)
        if usage is not None and (
            isinstance(usage.get("window"), dict) or isinstance(usage.get("weekly"), dict)
        ):
            return usage
    return None


def _write_muse_message(stdin: Any, payload: dict[str, Any]) -> None:
    try:
        stdin.write(json.dumps(payload, separators=(",", ":")).encode("utf-8") + b"\n")
        stdin.flush()
    except BrokenPipeError as error:
        raise RuntimeError("muse serve closed its input") from error


def _iter_muse_messages(lines: Any):
    for line in lines:
        if not isinstance(line, str):
            continue
        stripped = line.strip()
        if not stripped:
            continue
        try:
            message = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(message, dict):
            yield message


def _collect_usage_read(
    messages: Any,
    request_id: int,
    notification: dict[str, Any] | None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Read until ``usage/read`` answers, keeping a prior ``usage/changed``.

    A captured trace whose usage result id is not the request id is still
    accepted when stdout ends, so fixture replay works. ``result`` is ``{}``
    when this host process has not observed a model call.
    """
    result: dict[str, Any] | None = None
    fallback: dict[str, Any] | None = None
    saw_response = False
    for message in messages:
        if message.get("method") == "usage/changed" and isinstance(message.get("params"), dict):
            notification = message["params"]
            continue
        if message.get("id") == request_id and ("result" in message or "error" in message):
            if "error" in message and "result" not in message:
                raise RuntimeError("Muse usage/read failed")
            if isinstance(message.get("result"), dict):
                result = message["result"]
            saw_response = True
            break
        body = message.get("result")
        if isinstance(body, dict) and isinstance(body.get("usage"), dict):
            fallback = body
    if not saw_response and result is None:
        result = fallback
    return result, notification


def _muse_read_is_empty(result: dict[str, Any] | None) -> bool:
    """True when this host has not observed a model call."""
    if result == {}:
        return True
    if not isinstance(result, dict) or "usage" not in result:
        return False
    usage = result.get("usage")
    if not isinstance(usage, dict) or not usage:
        return True
    return not (
        isinstance(usage.get("window"), dict) or isinstance(usage.get("weekly"), dict)
    )


def _muse_session_id(result: Any) -> str:
    session = result.get("session") if isinstance(result, dict) else None
    session_id = session.get("sessionId") if isinstance(session, dict) else None
    if isinstance(session_id, str) and session_id:
        return session_id
    raise RuntimeError("Muse session/start did not return a session id")


def _run_muse_probe(
    stdin: Any,
    messages: Any,
    workspace: str,
    notification: dict[str, Any] | None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """One minimal turn on this same ``muse serve`` host, then ``usage/read``.

    The turn is what puts SubscriptionUsage in this process. ``session/start``
    and ``turn/start`` each get a fresh UUIDv7 ``commandId``.
    """
    session_request_id = 3
    _write_muse_message(stdin, {
        "jsonrpc": "2.0",
        "id": session_request_id,
        "method": "session/start",
        "params": {"commandId": uuid7(), "workspaceRoot": workspace},
    })
    session_id: str | None = None
    for message in messages:
        if message.get("method") == "usage/changed" and isinstance(message.get("params"), dict):
            notification = message["params"]
            continue
        if message.get("id") != session_request_id:
            continue
        if "error" in message and "result" not in message:
            raise RuntimeError("Muse session/start failed")
        session_id = _muse_session_id(message.get("result"))
        break
    if session_id is None:
        raise RuntimeError("muse serve ended before starting a session")

    turn_request_id = 4
    _write_muse_message(stdin, {
        "jsonrpc": "2.0",
        "id": turn_request_id,
        "method": "turn/start",
        "params": {
            "commandId": uuid7(),
            "sessionId": session_id,
            "reasoningEffort": "minimal",
            "input": [{"type": "text", "text": _MUSE_PROBE_TEXT}],
        },
    })
    settled = False
    for message in messages:
        method = message.get("method")
        if method == "usage/changed" and isinstance(message.get("params"), dict):
            notification = message["params"]
            settled = True
            break
        if method == "turn/completed":
            settled = True
            break
        if message.get("id") == turn_request_id and "error" in message and "result" not in message:
            raise RuntimeError("Muse turn/start failed")
    if not settled:
        raise RuntimeError("muse serve ended before the probe turn completed")

    read_id = 5
    _write_muse_message(stdin, {"jsonrpc": "2.0", "id": read_id, "method": "usage/read"})
    return _collect_usage_read(messages, read_id, notification)


def _query_muse(
    command: str,
    timeout: float,
    *,
    probe: bool,
    attempt: _ProbeAttempt | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Run ``muse serve --no-session-log`` and read usage from that process.

    The read-only attempt is ``initialize``, ``initialized``, and ``usage/read``.
    Notifications are skipped, except ``usage/changed``, whose params use the
    SubscriptionUsage shape. When ``probe`` is set and that read is empty, one
    minimal turn runs on the same host before a second ``usage/read``. The
    ``timeout`` is the deadline for the whole exchange.

    A probe records ``started`` after the process is up and before the turn,
    so a hang or a failed turn still counts toward the interval.
    """
    deadline = time.monotonic() + timeout
    with tempfile.TemporaryDirectory(prefix="agent-meter-muse-") as workdir:
        child = subprocess.Popen(
            [command, "serve", "--no-session-log"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            cwd=workdir,
        )
        try:
            if child.stdin is None or child.stdout is None:
                raise RuntimeError("muse serve did not provide stdio pipes")
            do_probe = probe
            if do_probe and attempt is not None:
                try:
                    _mark_probe_started(attempt)
                except OSError:
                    # Cannot record the attempt: do not send a turn.
                    do_probe = False
            for payload in _muse_requests():
                _write_muse_message(child.stdin, payload)
            messages = _iter_muse_messages(
                _read_lines_with_deadline(child.stdout, deadline, "Muse serve timed out")
            )
            result, notification = _collect_usage_read(messages, 2, None)
            if do_probe and _muse_read_is_empty(result) and _live_muse_usage(result, notification) is None:
                result, notification = _run_muse_probe(child.stdin, messages, workdir, notification)
            return result, notification
        finally:
            if child.stdin is not None:
                try:
                    child.stdin.close()
                except BrokenPipeError:
                    pass
            if child.poll() is None:
                child.kill()
            try:
                child.wait(timeout=2)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()


def _muse_from_cache(now: dt.datetime | None) -> dict[str, Any] | None:
    cached = _read_muse_cache()
    if cached is None:
        return None
    return normalize_muse(cached, now=now)


def _muse_unavailable(detail: str, reason: str = "usage_not_reported") -> dict[str, Any]:
    return {
        "id": "muse",
        "label": "Muse",
        "icon": "muse",
        "windows": [{"id": "availability", "label": "Availability"}],
        "status": "unavailable",
        "detail": detail,
        "reason": reason,
    }


def _query_muse_usage(command: str, timeout: float) -> dict[str, Any] | None:
    """Read Muse 1.4.15 JSON; None means the CLI has no usage subcommand.

    Never include command output in exceptions: even errors may contain account
    identifiers. Only an explicit unsupported-command error enables MSP/probing.
    """
    completed = subprocess.run(
        [command, "usage", "--json"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=timeout,
    )
    if completed.returncode != 0:
        diagnostic = (completed.stderr + "\n" + completed.stdout).lower()
        if any(
            f"{prefix} {quoted}" in diagnostic
            for prefix in (
                "unknown command", "unknown subcommand",
                "unrecognized subcommand", "unexpected argument",
            )
            for quoted in ("'usage'", '"usage"', "`usage`")
        ):
            return None
        raise RuntimeError("muse usage --json failed")
    try:
        payload = json.loads(completed.stdout)
    except json.JSONDecodeError:
        raise ValueError("muse usage --json returned invalid JSON") from None
    if not isinstance(payload, dict):
        raise ValueError("muse usage --json returned an invalid document")
    return payload


def _muse_usage_observation(payload: dict[str, Any]) -> dict[str, Any]:
    """Map allowance.asOfMs to MSP's observedAtMs; keep quota fields only."""
    allowance = payload.get("allowance")
    if not isinstance(allowance, dict):
        raise ValueError("muse usage --json returned no allowance")
    usage: dict[str, Any] = {}
    observed = _number(allowance.get("asOfMs"))
    if observed is not None and math.isfinite(observed):
        usage["observedAtMs"] = observed
    for name in ("window", "weekly"):
        bucket = allowance.get(name)
        if isinstance(bucket, dict):
            usage[name] = {
                key: value
                for key in ("usedPercent", "resetsAtMs", "windowDurationMins")
                if (value := _number(bucket.get(key))) is not None and math.isfinite(value)
            }
    return usage


def _muse_command_without_usage(
    now: dt.datetime | None, detail: str, reason: str,
) -> dict[str, Any]:
    """Reuse only a current, unreset observation and label it as cached."""
    try:
        cached = _muse_from_cache(now)
    except (TypeError, ValueError, OverflowError, OSError):
        cached = None
    if cached is not None and cached["status"] == "fresh":
        cached["status"] = "stale"
        cached["reason"] = reason
        cached["detail"] = f"{detail}; using cached Muse usage"
        return cached
    return _muse_unavailable(detail, reason)


def _muse_without_live_usage(
    now: dt.datetime | None,
    *,
    error: BaseException | None,
    throttle_state: dict[str, Any] | None,
    empty: bool,
    probed: bool,
) -> dict[str, Any]:
    """Cache, then a throttled unavailable detail, then the read-only messages."""
    try:
        cached_state = _muse_from_cache(now)
    except (TypeError, ValueError) as cache_error:
        return _muse_unavailable(f"Muse usage unavailable: {cache_error}", reason=REASON_SOURCE_FAILED)
    if cached_state is not None:
        return cached_state
    # A probe that just ran reports its own error. A later refresh, with no
    # usable cache, reports when the last attempt was and when the next is allowed.
    if throttle_state is not None and not probed:
        return _muse_unavailable(_probe_throttle_detail(throttle_state))
    if empty:
        return _muse_unavailable(_MUSE_NOT_REPORTED)
    if error is None:
        return _muse_unavailable(
            "Muse usage unavailable: muse serve ended before reporting usage",
            reason=REASON_SOURCE_FAILED,
        )
    reason = REASON_TIMEOUT if isinstance(error, TimeoutError) else REASON_SOURCE_FAILED
    return _muse_unavailable(
        f"Muse usage unavailable: {error}",
        reason=reason,
    )


def _classify_probe_result(
    attempt: _ProbeAttempt,
    result: dict[str, Any] | None,
    notification: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Write the final probe outcome and return live usage when the attempt produced any."""
    live = _live_muse_usage(result, notification)
    if not attempt.marked:
        return live
    if live is not None:
        _finish_probe(attempt, "success", _MUSE_PROBE_DETAIL_SUCCESS)
    elif _muse_read_is_empty(result):
        _finish_probe(attempt, "empty", _MUSE_PROBE_DETAIL_EMPTY)
    else:
        _finish_probe(attempt, "failure", "muse serve ended before reporting usage")
    return live


_MUSE_REASON_CLI_NOT_INSTALLED = REASON_CLI_NOT_INSTALLED
_muse_cli_installed = _cli_installed


def _muse_cli_not_installed() -> dict[str, Any]:
    """Unknown usage because the probe cannot run.

    ``remaining_percent`` is null, not 0. Status is ``stale`` so published
    JSON sets ``stale: true`` and omits the percent. ``reason`` tells a
    consumer this host has no Muse CLI, which is distinct from an exhausted
    quota (``usedPercent`` of 100).
    """
    return _cli_not_installed(
        "muse",
        "Muse",
        "muse",
        "muse is not installed; install Muse and sign in to see usage.",
    )


def muse(now: dt.datetime | None = None) -> dict[str, Any]:
    """Prefer read-only ``muse usage --json``, falling back for older CLIs.

    On older CLIs a fresh ``muse serve`` has no usage: Muse keeps that only in
    the memory of the process that made a model call. The read-only
    ``usage/read`` still runs. The opt-in probe, off by default, makes one
    minimal turn in this same host only when the last probe attempt is older
    than the probe interval. The gate is that attempt time, including when
    ``muse-usage.json`` is missing, stale, or unusable.

    When the ``muse`` binary is not installed, this returns a stale document
    with no remaining percent and ``reason`` ``cli_not_installed``. It does
    not start a probe and does not report 0% remaining.
    """
    command = os.environ.get("AGENT_METER_MUSE_BIN", "muse")
    if not _muse_cli_installed(command):
        return _muse_cli_not_installed()
    try:
        payload = _query_muse_usage(command, _muse_timeout_seconds())
        if payload is not None:
            if payload.get("reason") == "server_sent_no_usage" or (
                "allowance" in payload and payload["allowance"] is None
            ):
                return _muse_command_without_usage(
                    now,
                    "Muse server sent no usage data; this can happen before first use in a new window",
                    "server_sent_no_usage",
                )
            live = _muse_usage_observation(payload)
            state = normalize_muse(live, now=now)
            try:
                write_state_file(_muse_cache_path(), live)
            except OSError:
                pass
            return state
    except FileNotFoundError:
        return _muse_cli_not_installed()
    except (OSError, RuntimeError, ValueError, OverflowError, subprocess.TimeoutExpired):
        return _muse_command_without_usage(
            now, "Muse usage command unavailable or returned invalid data", "usage_command_failed",
        )

    should_probe, throttle_state = _muse_probe_gate()
    timeout = _muse_probe_timeout_seconds() if should_probe else _muse_timeout_seconds()
    attempt = _ProbeAttempt()
    try:
        result, notification = _query_muse(
            command, timeout, probe=should_probe, attempt=attempt,
        )
    except FileNotFoundError:
        return _muse_cli_not_installed()
    except TimeoutError as error:
        _finish_probe(attempt, "timeout", _MUSE_PROBE_DETAIL_TIMEOUT)
        return _muse_without_live_usage(
            now, error=error, throttle_state=throttle_state, empty=False, probed=attempt.marked,
        )
    except (OSError, RuntimeError, json.JSONDecodeError, ValueError) as error:
        _finish_probe(attempt, "failure", str(error))
        return _muse_without_live_usage(
            now, error=error, throttle_state=throttle_state, empty=False, probed=attempt.marked,
        )

    live = _classify_probe_result(attempt, result, notification)
    if live is not None:
        try:
            write_state_file(_muse_cache_path(), live)
        except OSError:
            pass
        try:
            return normalize_muse(live, now=now)
        except (TypeError, ValueError) as error:
            return _muse_unavailable(f"Muse usage unavailable: {error}")

    # usage/read observed nothing in this process. Another Muse process's
    # calls are not visible here. Reuse agent-meter's own cache when it exists.
    return _muse_without_live_usage(
        now,
        error=None,
        throttle_state=throttle_state,
        empty=_muse_read_is_empty(result),
        probed=attempt.marked,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Emit a normalized Agent Meter provider state")
    parser.add_argument("provider", choices=["codex", "agy", "antigravity", "grok", "copilot", "claude", "muse"])
    provider = parser.parse_args().provider
    functions = {"codex": codex, "agy": agy, "antigravity": agy, "grok": grok, "copilot": copilot, "claude": claude, "muse": muse}
    print(json.dumps(functions[provider](), separators=(",", ":")))


if __name__ == "__main__":
    main()
