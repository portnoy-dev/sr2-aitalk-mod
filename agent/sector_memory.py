"""Compact shared memory for events in one star system.

File: memory/sector_memory.json
Format:
{
  "max_events": 10,
  "systems": {
    "Sol": [
      {"day": 3300.17, "npc_id": "...", "npc_name": "...", "role": "diplomat",
       "action": "BRIBE", "summary": "...", "ttl_days": 14}
    ]
  }
}

No LLM calls. All writes are atomic and protected by a lock.
"""

from __future__ import annotations

import json
import re
import threading
from pathlib import Path
from typing import Any

SECTOR_MEMORY_PATH = Path(__file__).resolve().parent / "memory" / "sector_memory.json"
DEFAULT_MAX_EVENTS = 10
MIN_MAX_EVENTS = 5
MAX_MAX_EVENTS = 10
DEFAULT_TTL_DAYS = 14
PROMPT_EVENT_LIMIT = 3
SUMMARY_MAX_CHARS = 120

_LOCK = threading.RLock()

_ACTION_SUMMARIES = {
    "ATTACK": "{name} перешёл к прямой угрозе и атаке.",
    "ESCAPE": "{name} предпочёл уйти от конфликта.",
    "HANGUP": "{name} резко завершил разговор.",
    "BRIBE": "{name} потребовал плату и уладил спор пошлиной.",
    "TRADE": "{name} вышел на сделку и обсудил товар.",
    "HELP": "{name} предложил помощь и договорился о мире.",
}
_ACTION_SUMMARY_FALLBACK = "{name} завершил разговор ({action})."


def _clamp_max_events(value: Any) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return DEFAULT_MAX_EVENTS
    return max(MIN_MAX_EVENTS, min(MAX_MAX_EVENTS, number))


def _empty_data() -> dict:
    return {"max_events": DEFAULT_MAX_EVENTS, "systems": {}}


def _default_path(path: Path | None = None) -> Path:
    return Path(path) if path is not None else SECTOR_MEMORY_PATH


def _atomic_write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def ensure_memory_file(path: Path | None = None) -> Path:
    """Create memory/sector_memory.json with the empty compact structure."""
    target = _default_path(path)
    with _LOCK:
        if not target.exists():
            _atomic_write(target, _empty_data())
        return target


def load_memory(path: Path | None = None) -> dict:
    target = ensure_memory_file(path)
    with _LOCK:
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return _empty_data()
    data = _empty_data()
    if isinstance(raw, dict):
        data["max_events"] = _clamp_max_events(raw.get("max_events", DEFAULT_MAX_EVENTS))
        systems = raw.get("systems")
        if isinstance(systems, dict):
            for system, events in systems.items():
                if isinstance(system, str) and isinstance(events, list):
                    data["systems"][system] = [e for e in events if isinstance(e, dict)]
    return data


def save_memory(data: dict, path: Path | None = None) -> None:
    target = _default_path(path)
    with _LOCK:
        _atomic_write(target, data)


def make_summary(action: str, npc_name: str) -> str:
    """Deterministic one-line summary from action + NPC name, max 120 chars."""
    clean_action = str(action or "NONE").strip().upper()
    clean_name = re.sub(r"\s+", " ", str(npc_name or "Корабль")).strip()[:60] or "Корабль"
    template = _ACTION_SUMMARIES.get(clean_action, _ACTION_SUMMARY_FALLBACK)
    text = template.format(name=clean_name, action=clean_action or "NONE")
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > SUMMARY_MAX_CHARS:
        text = text[: SUMMARY_MAX_CHARS - 1].rstrip() + "…"
    return text


def _event_day(event: dict) -> float:
    try:
        return float(event.get("day", 0))
    except (TypeError, ValueError):
        return 0.0


def _event_ttl(event: dict) -> float:
    try:
        return float(event.get("ttl_days", DEFAULT_TTL_DAYS))
    except (TypeError, ValueError):
        return float(DEFAULT_TTL_DAYS)


def add_event(
    system: str,
    *,
    day: float,
    npc_id: str,
    npc_name: str,
    role: str,
    action: str,
    summary: str | None = None,
    ttl_days: int = DEFAULT_TTL_DAYS,
    max_events: int | None = None,
    path: Path | None = None,
) -> dict:
    """Add or update one event for a system; old events are displaced."""
    system_name = re.sub(r"\s+", " ", str(system or "")).strip() or "Неизвестная система"
    victim = str(npc_id or npc_name or "ship").strip()
    clean_action = str(action or "NONE").strip().upper()
    event = {
        "day": round(float(day), 2),
        "npc_id": victim,
        "npc_name": str(npc_name or victim).strip()[:120],
        "role": str(role or "").strip().lower(),
        "action": clean_action,
        "summary": make_summary(clean_action, str(npc_name or victim)) if not summary else
                   re.sub(r"\s+", " ", str(summary)).strip()[:SUMMARY_MAX_CHARS],
        "ttl_days": int(ttl_days if ttl_days is not None else DEFAULT_TTL_DAYS),
    }
    if event["ttl_days"] < 0:
        event["ttl_days"] = DEFAULT_TTL_DAYS

    with _LOCK:
        data = load_memory(path)
        limit = _clamp_max_events(max_events if max_events is not None else data.get("max_events"))
        data["max_events"] = limit
        events = list(data["systems"].get(system_name) or [])
        # One live event per NPC on the same game day: replace, not duplicate.
        kept = [
            item for item in events
            if not (str(item.get("npc_id") or "") == event["npc_id"]
                    and abs(_event_day(item) - event["day"]) < 0.005)
        ]
        kept.append(event)
        data["systems"][system_name] = kept[-limit:]
        save_memory(data, path)
    return event


def get_recent_events(
    system: str,
    current_day: float | None = None,
    *,
    limit: int = PROMPT_EVENT_LIMIT,
    path: Path | None = None,
) -> list[dict]:
    """Return fresh events for one system, newest last; TTL filter applies on read."""
    system_name = re.sub(r"\s+", " ", str(system or "")).strip()
    if not system_name:
        return []
    data = load_memory(path)
    events = data["systems"].get(system_name) or []
    recent: list[dict] = []
    for event in events:
        event_day = _event_day(event)
        if current_day is not None and current_day > 0:
            if current_day - event_day > _event_ttl(event):
                continue
        recent.append(event)
    recent.sort(key=_event_day)
    return recent[-max(0, int(limit)):] if limit else []


def build_sector_memory_block(
    system: str,
    current_day: float | None = None,
    *,
    limit: int = PROMPT_EVENT_LIMIT,
    path: Path | None = None,
) -> str:
    """Compact prompt block with 2-3 fresh events. Empty when there is nothing."""
    if not str(system or "").strip():
        return ""
    events = get_recent_events(system, current_day, limit=limit, path=path)
    if not events:
        return ""
    lines = [f"СВЕЖИЕ СЛУХИ В СИСТЕМЕ: {str(system).strip()}."]
    for event in events:
        name = str(event.get("npc_name") or event.get("npc_id") or "Корабль")
        role = str(event.get("role") or "неизвестно")
        action = str(event.get("action") or "NONE").upper()
        summary = str(event.get("summary") or "")
        lines.append(f"- {name} ({role}, [ACTION:{action}]): {summary}")
    lines.append(
        "(упомяни, только если это уместно к роли и тону, "
        "не ломай текущее решение [ACTION:...])."
    )
    return "\n".join(lines)
