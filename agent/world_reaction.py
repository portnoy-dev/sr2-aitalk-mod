"""World reaction layer scaffold (second input to the decision formula).

The table below is a project scaffold, not a game fact. It maps the current
NPC role and a recent sector action (from sector_memory.json) to a small score
modifier. The formula stays deterministic; the LLM never chooses the outcome.

TOON form:
role_reaction_table:
  diplomat: ATTACK -6, ESCAPE -2, HANGUP -4, BRIBE 1, TRADE 0, HELP 4
  trader: ATTACK -4, ESCAPE -3, HANGUP -2, BRIBE 2, TRADE 3, HELP 2
  pirate: ATTACK 4, ESCAPE -2, HANGUP -1, BRIBE 3, TRADE 1, HELP -2
  warrior: ATTACK 5, ESCAPE -3, HANGUP 0, BRIBE -1, TRADE -2, HELP 2
  ranger: ATTACK -2, ESCAPE 0, HANGUP -1, BRIBE 1, TRADE 0, HELP 3
  liner: ATTACK -5, ESCAPE -2, HANGUP -2, BRIBE 1, TRADE 1, HELP 2
  science: ATTACK -5, ESCAPE -1, HANGUP -2, BRIBE 0, TRADE 0, HELP 3
"""

from __future__ import annotations

from typing import Iterable

ROLE_ALIASES = {
    "military": "warrior",
    "fighter": "warrior",
    "smuggler": "pirate",
    "scout": "ranger",
    "quest-runner": "ranger",
    "scientist": "science",
    "merchant": "trader",
}

ROLE_REACTION_TABLE: dict[str, dict[str, int]] = {
    "diplomat": {"ATTACK": -6, "ESCAPE": -2, "HANGUP": -4, "BRIBE": 1, "TRADE": 0, "HELP": 4},
    "trader": {"ATTACK": -4, "ESCAPE": -3, "HANGUP": -2, "BRIBE": 2, "TRADE": 3, "HELP": 2},
    "pirate": {"ATTACK": 4, "ESCAPE": -2, "HANGUP": -1, "BRIBE": 3, "TRADE": 1, "HELP": -2},
    "warrior": {"ATTACK": 5, "ESCAPE": -3, "HANGUP": 0, "BRIBE": -1, "TRADE": -2, "HELP": 2},
    "ranger": {"ATTACK": -2, "ESCAPE": 0, "HANGUP": -1, "BRIBE": 1, "TRADE": 0, "HELP": 3},
    "liner": {"ATTACK": -5, "ESCAPE": -2, "HANGUP": -2, "BRIBE": 1, "TRADE": 1, "HELP": 2},
    "science": {"ATTACK": -5, "ESCAPE": -1, "HANGUP": -2, "BRIBE": 0, "TRADE": 0, "HELP": 3},
}

REACTION_MIN = -6
REACTION_MAX = 6


def _reaction_key(role: str) -> str:
    raw = str(role or "").strip().lower()
    return ROLE_ALIASES.get(raw, raw)


def _clamp(value: int) -> int:
    return max(REACTION_MIN, min(REACTION_MAX, int(value)))


def reaction_modifier(
    role: str,
    events: Iterable[dict] | None,
    *,
    current_day: float | None = None,
    ttl_days: float = 14,
) -> int:
    """Deterministic modifier from fresh sector events for the current role.

    Unknown roles, unknown actions, stale events and an empty event list give 0.
    The result is clamped to REACTION_MIN..REACTION_MAX.
    """
    key = _reaction_key(role)
    row = ROLE_REACTION_TABLE.get(key)
    if not row or not events:
        return 0
    total = 0
    for event in events:
        if not isinstance(event, dict):
            continue
        try:
            day = float(event.get("day", 0))
        except (TypeError, ValueError):
            day = 0.0
        if current_day is not None and current_day > 0:
            try:
                event_ttl = float(event.get("ttl_days", ttl_days))
            except (TypeError, ValueError):
                event_ttl = float(ttl_days)
            if current_day - day > event_ttl:
                continue
        action = str(event.get("action") or "").strip().upper()
        total += int(row.get(action, 0))
    return _clamp(total)


def to_toon() -> str:
    lines = ["role_reaction_table:"]
    for role, row in ROLE_REACTION_TABLE.items():
        values = ", ".join(f"{action} {bonus}" for action, bonus in row.items())
        lines.append(f"  {role}: {values}")
    return "\n".join(lines)
