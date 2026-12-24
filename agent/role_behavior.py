"""Hard behavior rules for dialogue roles/archetypes.

The decision comes only from dnd_decision.compute_decision. The LLM narrates
that decision and keeps the role's motives and tone. Trade is allowed for any
role when the dialogue context justifies it. The rules only stop an
unconditional default to TRADE.

No game symbols and no LLM calls are used here.
"""

from __future__ import annotations

from typing import Any, Dict, List

from dnd_decision import allowed_decisions_for

BEHAVIOR_KEYS = (
    "diplomat",
    "trader",
    "pirate",
    "warrior",
    "ranger",
    "liner",
    "science",
)

# Explicit aliases. Unknown names are rejected; there is no silent fallback
# to "trader".
BEHAVIOR_ALIASES: Dict[str, str] = {
    "diplomat": "diplomat",
    "trader": "trader",
    "pirate": "pirate",
    "smuggler": "pirate",
    "warrior": "warrior",
    "military": "warrior",
    "fighter": "warrior",
    "ranger": "ranger",
    "scout": "ranger",
    "quest-runner": "ranger",
    "liner": "liner",
    "science": "science",
    "scientist": "science",
}

DECISION_OUTCOMES = ("ATTACK", "ESCAPE", "HANGUP", "BRIBE", "TRADE", "HELP")

BEHAVIOR_RULES: Dict[str, Dict[str, Any]] = {
    "diplomat": {
        "identity": "Diplomat: policy, relations, law, peace.",
        "must": [
            "Keep a diplomatic tone and the role's own motives.",
            "Use the given decision as the outcome.",
        ],
        "avoid": [
            "Do not open with a goods offer by default.",
            "Do not reduce every talk to price by default.",
        ],
    },
    "trader": {
        "identity": "Trader: cargo, profit, deals.",
        "must": [
            "Keep a merchant tone and the role's own motives.",
            "Use the given decision as the outcome.",
        ],
        "avoid": [
            "Do not force a deal when context and decision do not support it.",
            "Do not default to TRADE without a reason in the context.",
        ],
    },
    "pirate": {
        "identity": "Pirate: raid, threat, extortion.",
        "must": [
            "Keep a threat or pressure tone and the role's own motives.",
            "Use the given decision as the outcome.",
        ],
        "avoid": [
            "Do not talk like a peaceful merchant by default.",
            "Do not default to TRADE without a reason in the context.",
        ],
    },
    "warrior": {
        "identity": "Warrior: patrol, order, combat.",
        "must": [
            "Keep a command or combat tone and the role's own motives.",
            "Use the given decision as the outcome.",
        ],
        "avoid": [
            "Do not negotiate like a trader by default.",
            "Do not default to TRADE without a reason in the context.",
        ],
    },
    "ranger": {
        "identity": "Ranger: flexible ship, mission-driven.",
        "must": [
            "Stay inside the derived archetype and the given decision.",
            "Use the given decision as the outcome.",
        ],
        "avoid": [
            "Do not default to TRADE without a reason in the context.",
        ],
    },
    "liner": {
        "identity": "Liner: passenger transport, safety first.",
        "must": [
            "Keep a safety-first tone and the role's own motives.",
            "Use the given decision as the outcome.",
        ],
        "avoid": [
            "Do not default to TRADE without a reason in the context.",
        ],
    },
    "science": {
        "identity": "Science: research, data, technology.",
        "must": [
            "Keep a research tone and the role's own motives.",
            "Use the given decision as the outcome.",
        ],
        "avoid": [
            "Do not default to TRADE without a reason in the context.",
        ],
    },
}

DECISION_NARRATION: Dict[str, str] = {
    "ATTACK": "State a hostile/attack intent as the outcome.",
    "ESCAPE": "State intent to leave or break off as the outcome.",
    "HANGUP": "End the conversation as the outcome.",
    "BRIBE": "Ask for or state a payment/bribe demand as the outcome.",
    "TRADE": "The formula chose TRADE. Discuss goods and price as the outcome.",
    "HELP": "Offer help or cooperation as the outcome.",
}

TRADE_POLICY = (
    "Trade is a civilian/trader default. Other roles may trade only when the "
    "role/faction pool allows it and the dialogue context justifies it. "
    "intent_hint sets tone only and never adds TRADE or any outcome outside "
    "allowed_outcomes. Do not default to TRADE. Keep the role's own motive and tone."
)


def behavior_key(role_or_archetype: str) -> str:
    """Map a role/archetype label to one hard behavior key.

    Unknown labels raise ValueError. No silent fallback to trader.
    """
    raw = str(role_or_archetype).strip().lower()
    if raw not in BEHAVIOR_ALIASES:
        raise ValueError(
            f"unknown role/archetype {role_or_archetype!r}; expected one of {sorted(BEHAVIOR_KEYS)}"
        )
    return BEHAVIOR_ALIASES[raw]


def behavior_prompt_block(role_or_archetype: str, decision: str) -> str:
    """Render strict role rules for the system prompt.

    The decision is fixed. If decision != TRADE, trade talk is banned for all
    roles, with an extra explicit ban for diplomat.
    """
    key = behavior_key(role_or_archetype)
    if decision not in DECISION_OUTCOMES:
        raise ValueError(f"unknown decision {decision!r}; expected one of {DECISION_OUTCOMES}")
    rule = BEHAVIOR_RULES[key]
    lines: List[str] = [
        "[ROLE_RULES]",
        f"role = {key}",
        f"decision = {decision}",
        "decision_source = formula; do not change decision",
        f"identity = {rule['identity']}",
        f"trade_policy = {TRADE_POLICY}",
        f"allowed_outcomes = {', '.join(allowed_decisions_for(key))}",
        "intent_hint_rule = intent_hint sets tone only; it never adds TRADE or any outcome outside allowed_outcomes.",
    ]
    for item in rule["must"]:
        lines.append(f"must = {item}")
    for item in rule["avoid"]:
        lines.append(f"avoid = {item}")
    lines.append(f"decision_rule = {DECISION_NARRATION[decision]}")
    if decision == "TRADE":
        lines.append("trade_context = formula chose TRADE; trade talk fits this outcome.")
    else:
        lines.append(
            "trade_context = decision is not TRADE; trade talk is allowed only if the "
            "dialogue context gives a clear reason, and the outcome still follows decision."
        )
    lines.append("[END_ROLE_RULES]")
    return "\n".join(lines)
