#!/usr/bin/env python3
"""Claude Code statusLine: context, tokens, usage limits, CPU and memory under every session.

Rex has no status bar for text of one's own, so what Herdr shows in its tab bar and sidebar goes here:

    Opus · app · ctx ███░░░░░ 37% (74K) · 計 12.3M · WS 45.6M
    CPU 24% · MEM 41% · CC 5h 10% ↻14:30 週 3% ↻1/6 · CX 5h 0% 週 0%

- ctx: how full the context is. 100% is where Claude Code compacts by itself (`context_window.used_percentage`).
- 計: tokens this session has processed so far, cached input included, as in Herdr. Not a bill.
- WS: the same for all Claude Code sessions open in this Rex session, when there is more than one.
- ↻: when a limit starts again. `~` is a value older than 30 minutes.

It wraps between items to the width of the pane. The readings are herdr_status.py's and claude_statusline.py's, which
must be in the same directory. Bad or partial input still prints what it can.
"""

from __future__ import annotations

import json
import math
import os
import re
import sys
import time
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import Any

import claude_statusline
import herdr_status

CACHE = Path(os.environ.get("AGENT_STATUSLINE_CACHE", Path.home() / ".cache" / "agent-statusline"))
MACHINE_SECONDS = 8  # CPU, memory and limits are read once in this time for all sessions
OPEN_SECONDS = 60  # a session that has not drawn its line for longer is closed (settings.json: refreshInterval)
KEEP_SECONDS = 14 * 86400  # then its token count is thrown away
READ_SECONDS = 2.0  # a long transcript is counted over several runs
WARN, FULL = 60, 80  # percent
GREEN, YELLOW, RED, DIM, RESET = "\033[32m", "\033[33m", "\033[31m", "\033[2m", "\033[0m"


def load(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def colored(percent: float) -> str:
    return RED if percent >= FULL else YELLOW if percent >= WARN else GREEN


def number(value: Any) -> float | None:
    value = herdr_status.number(value)
    return value if value is not None and math.isfinite(value) else None


def store(path: Path, value: dict[str, Any]) -> None:
    try:
        herdr_status.write_json(path, value)
    except OSError:
        pass  # a full disk: the line is still worth showing


def tokens(value: int) -> str:
    return herdr_status.format_tokens(value).removesuffix(" tok")


def dig(data: Any, *keys: str) -> Any:
    for key in keys:
        data = data.get(key) if isinstance(data, dict) else None
    return data


def names(data: Any) -> list[str]:
    """The model and the directory, without control characters: a directory may be called anything."""
    text = re.sub(r"[\x00-\x1f\x7f-\x9f]+", " ", claude_statusline.status_text(data, {}))
    return [text] if text else []


def context_item(data: Any) -> str:
    percent = number(dig(data, "context_window", "used_percentage"))
    if percent is None:
        return "ctx --"  # before the first answer, and right after /compact
    filled = max(0, min(8, round(percent / 12.5)))
    used = number(dig(data, "context_window", "total_input_tokens"))
    size = f" ({tokens(int(used))})" if used else ""
    hint = f" {RED}/compact か新しいセッションへ{RESET}" if percent >= FULL else ""
    return f"ctx {colored(percent)}{'█' * filled}{'░' * (8 - filled)} {round(percent)}%{RESET}{size}{hint}"


def rex_session() -> str:
    if not os.environ.get("REX_BLOCK"):
        return ""
    output = herdr_status.run_command(["rex", "whoami", "--json"], timeout=1.0)
    try:
        return str(dig(json.loads(output), "session_id") or "")
    except ValueError:
        return ""


def session_items(data: Any, now: float) -> list[str]:
    """This session's tokens, and those of all sessions open in the same Rex session. Also keeps the limits it was told.

    An open session that does nothing sends its last limits again every time. Only after a new answer are they news.
    """
    windows = claude_statusline.extract_windows(data)
    session, transcript = dig(data, "session_id"), dig(data, "transcript_path")
    if not isinstance(session, str) or not re.fullmatch(r"[\w-]+", session) or not isinstance(transcript, str):
        claude_statusline.save_limits(windows, now)
        return []
    path = CACHE / "sessions" / f"{session}.json"
    state = load(path)
    try:
        total = herdr_status.update_session_usage(Path(transcript), "claude", state, time.monotonic() + READ_SECONDS)
        unread = Path(transcript).stat().st_size - state["sessions"][str(Path(transcript))]["offset"] > 1 << 20
    except OSError:
        return []  # no transcript yet
    place = rex_session()
    news = (state.get("total"), state.get("windows")) != (total, windows)
    state.update(total=total, place=place, windows=windows)
    store(path, state)
    if news:
        try:
            claude_statusline.save_limits(dict(windows), now)
        except OSError:
            pass
    items = [f"計 {tokens(total)}{'+' if unread else ''}"]
    others = []
    for other in path.parent.glob("*"):
        whole = other.suffix == ".json"  # else what a run that was stopped left behind
        try:
            age = now - other.stat().st_mtime
            if age > (KEEP_SECONDS if whole else 3600):
                other.unlink()
        except OSError:
            continue
        if whole and other != path and place and age <= OPEN_SECONDS:
            record = load(other)
            if record.get("place") == place:
                others.append(int(record.get("total") or 0))
    if others:
        items.append(f"WS {tokens(total + sum(others))}")
    return items


def reset_text(at: float, now: float) -> str:
    try:
        when = datetime.fromtimestamp(at)
    except (OverflowError, OSError, ValueError):
        return ""
    return f" {DIM}↻{when:%H:%M}{RESET}" if at - now < 86400 else f" {DIM}↻{when.month}/{when.day}{RESET}"


def limit_items(label: str, reading: Any, now: float) -> list[str]:
    if not isinstance(reading, dict) or reading.get("hidden") is True:
        return []
    observed = number(reading.get("observed_at"))
    old = "~" if observed is None or now - observed > herdr_status.LIMIT_STALE_SECONDS else ""
    items = []
    for slot, name in (("5h", "5h"), ("week", "週")):
        used = number(dig(reading, "windows", slot, "used_percent"))
        if used is None:
            continue
        resets = number(dig(reading, "windows", slot, "resets_at"))
        if resets is not None and not old and now - resets > 86400:
            continue  # claude_statusline.py keeps a window that Claude Code sends no more
        if resets is not None and resets <= now:
            used, resets = 0, None
        items.append(f"{name} {colored(used)}{old}{round(used)}%{RESET}{reset_text(resets, now) if resets else ''}")
    used, limit = number(reading.get("used")), number(reading.get("limit"))
    if used is not None and limit:
        resets = number(reading.get("resets_at"))
        if resets is not None and resets <= now:
            used, resets = 0, None
        items.append(f"{colored(used * 100 / limit)}{old}{round(used)}/{round(limit)}{RESET}"
                     f"{reset_text(resets, now) if resets else ''}")
    return [f"{label} {' '.join(items)}"] if items else []


def machine_items(now: float) -> list[str]:
    """CPU, memory and the limits of every installed tool."""
    path = CACHE / "machine.json"
    state = load(path)
    if not 0 <= now - (number(state.get("read_at")) or 0) < MACHINE_SECONDS:
        limits = state.get("limits") if isinstance(state.get("limits"), dict) else {}
        for provider in herdr_status.installed_limit_providers():
            try:
                limits[provider.label] = provider.read(time.monotonic() + READ_SECONDS) or limits.get(provider.label)
            except Exception:  # one tool's log must not take the line away
                pass
        state = {"read_at": now, "cpu": herdr_status.cpu_percent(), "memory": herdr_status.memory_percent(), "limits": limits}
        store(path, state)
    items = []
    for name, key in (("CPU", "cpu"), ("MEM", "memory")):
        value = number(state.get(key))
        items.append(f"{name} ?" if value is None else f"{name} {colored(value)}{round(value)}%{RESET}")
    limits = state.get("limits") if isinstance(state.get("limits"), dict) else {}
    # this session's own first
    for label in sorted(limits, key=lambda label: label != "CC"):
        items += limit_items(label, limits[label], now)
    return items


def width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in re.sub(r"\033\[\d*m", "", text))


def wrap(items: list[str], columns: int) -> list[str]:
    rows: list[str] = []
    for item in items:
        if rows and width(rows[-1]) + 3 + width(item) <= columns:
            rows[-1] += f" · {item}"
        else:
            rows.append(item)
    return rows


def main() -> int:
    now = time.time()
    try:
        data = json.loads(sys.stdin.read() or "null")
    except (OSError, ValueError):
        data = None
    try:
        columns = int(os.environ.get("COLUMNS") or 0) or 200
    except ValueError:
        columns = 200
    rows = []
    # what one part cannot read must not take the others away
    for parts in ((lambda: names(data), lambda: [context_item(data)], lambda: session_items(data, now)),
                  (lambda: machine_items(now),)):
        items: list[str] = []
        for part in parts:
            try:
                items += part()
            except Exception:
                continue
        rows += wrap(items, columns - 4)  # Claude Code cuts a line that is wider
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    print("\n".join(rows))
    return 0


if __name__ == "__main__":
    sys.exit(main())
