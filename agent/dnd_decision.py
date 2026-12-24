"""Deterministic D&D decision layer for ship dialogue outcomes.

Formula (TOON-driven data in this module):
  per_pilot_record: race, archetype, alignment (cached forever per ship id),
                    relationship in -2..2 (persists across dialogs)
  base    = alignment_archetype_base[alignment][archetype] + race_base_offset[race]
  modifier = relationship * RELATIONSHIP_WEIGHT
  roll    = 2d10 (2..20)
  score   = base + modifier + roll
  decision = score_to_decision(score) in
             ATTACK | ESCAPE | HANGUP | BRIBE | TRADE | HELP

The LLM only narrates dialogue consistent with the computed decision.
It never chooses the decision itself.

NOTE: this module does not call the game. The SCRIPT_HOOK_MAP section records
the real script built-ins found in SpaceRangersHD_decomp that can implement
some outcomes, and marks which outcomes are not reachable from the script
layer (TRADE in a space ship dialogue). No live wiring was tested.
"""

from __future__ import annotations

import json
import random
import secrets
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, Optional

from dnd_role_engine import RANGER_ARCHETYPES, Alignment, _check_axis

# ---------------------------------------------------------------------------
# Canonical constants
# ---------------------------------------------------------------------------

RACES = ("Human", "Maloc", "Peleng", "Gaal", "Faeyan")
ARCHETYPES = tuple(RANGER_ARCHETYPES.keys())
ALIGNMENT_KEYS = (
    "Lawful/Good",
    "Lawful/Neutral",
    "Lawful/Evil",
    "Neutral/Good",
    "Neutral/Neutral",
    "Neutral/Evil",
    "Chaotic/Good",
    "Chaotic/Neutral",
    "Chaotic/Evil",
)

DECISION_OUTCOMES = ("ATTACK", "ESCAPE", "HANGUP", "BRIBE", "TRADE", "HELP")

# Explicit project mapping from dialogue role/archetype labels to the five
# formula archetypes. This is not a game symbol. Unknown labels raise.
ROLE_DECISION_ARCHETYPE: Dict[str, str] = {
    "diplomat": "quest-runner",
    "trader": "trader",
    "pirate": "smuggler",
    "warrior": "fighter",
    "ranger": "scout",
    "liner": "scout",
    "science": "scout",
    "dominator": "fighter",
}
_ROLE_DECISION_ALIASES: Dict[str, str] = {
    "military": "warrior",
    "fighter": "warrior",
    "smuggler": "pirate",
    "scout": "ranger",
    "quest-runner": "ranger",
    "scientist": "science",
    "dominators": "dominator",
    "kling": "dominator",
}

# ---------------------------------------------------------------------------
# Faction/role default action pools (lore filter before the roll is used)
# ---------------------------------------------------------------------------
# The formula still computes a score. After that, the outcome is clamped to
# the allowed pool for the role/faction. This is what stops every talk from
# drifting into TRADE/BRIBE.
#
# Note: the game has no separate EXTORT outcome in this formula. Pirate BRIBE
# is used as the extortion/demand tag (BRIBE_ASK) in the agent mapping.
# Dominator PATROL/COORDINATE are not outcomes of this formula, so the
# dominator pool is only ATTACK.

ROLE_POOL_ALIASES: Dict[str, str] = {
    "dominators": "dominator",
    "kling": "dominator",
    "military": "warrior",
    "merchant": "trader",
    "scientist": "science",
}

ROLE_DEFAULT_POOLS: Dict[str, tuple[str, ...]] = {
    "dominator": ("ATTACK",),
    "pirate": ("ATTACK", "ESCAPE", "BRIBE"),
    "diplomat": ("HANGUP", "HELP", "ESCAPE", "BRIBE"),
    "warrior": ("ATTACK", "HANGUP", "ESCAPE", "HELP"),
    "trader": ("TRADE", "ESCAPE", "BRIBE", "HANGUP", "HELP"),
    "liner": ("TRADE", "ESCAPE", "BRIBE", "HANGUP", "HELP"),
    "science": ("TRADE", "ESCAPE", "BRIBE", "HANGUP", "HELP"),
    "ranger": ("ESCAPE", "HANGUP", "TRADE", "BRIBE", "HELP"),
    "fighter": ("ATTACK", "ESCAPE", "HANGUP"),
    "smuggler": ("ATTACK", "ESCAPE", "BRIBE", "TRADE"),
    "scout": ("ESCAPE", "HANGUP", "TRADE", "BRIBE", "HELP"),
    "quest-runner": ("TRADE", "ESCAPE", "ATTACK", "HANGUP", "HELP"),
}

FACTION_BY_ROLE: Dict[str, str] = {
    "dominator": "dominator",
    "pirate": "pirate",
    "smuggler": "pirate",
    "diplomat": "coalition",
    "warrior": "coalition",
    "trader": "civilian",
    "liner": "civilian",
    "science": "civilian",
    "ranger": "ranger",
    "fighter": "ranger",
    "scout": "ranger",
    "quest-runner": "ranger",
}

FACTION_POOL_KEYS: Dict[str, str] = {
    "dominator": "dominator",
    "dominators": "dominator",
    "pirate": "pirate",
    "pirates": "pirate",
    "civilian": "trader",
    "civilians": "trader",
    "coalition": "warrior",
    "ranger": "ranger",
}


def _pool_key(role_or_archetype: str, *, law_chaos: str | None = None,
              good_evil: str | None = None, faction: str | None = None) -> str:
    if faction:
        f = str(faction).strip().lower()
        key = FACTION_POOL_KEYS.get(f, f)
        if key in ROLE_DEFAULT_POOLS:
            return key
        # Unknown faction: fall through to the role's own pool (open, no silent ban).
    raw = str(role_or_archetype or "").strip().lower()
    key = ROLE_POOL_ALIASES.get(raw, raw)
    if key == "ranger":
        # Ranger is flexible: character/alignment picks the pool.
        if law_chaos == "Chaotic" and good_evil == "Evil":
            return "smuggler"
        if law_chaos == "Lawful" and good_evil == "Good":
            return "quest-runner"
        return "scout"
    return key


def allowed_decisions_for(
    role_or_archetype: str,
    relationship: int = 0,
    *,
    law_chaos: str | None = None,
    good_evil: str | None = None,
    faction: str | None = None,
) -> tuple[str, ...]:
    """Deterministic default action pool for a role/faction.

    Pirate may use TRADE only at high respect (relationship >= 2) as a cover /
    black-market exception. Unknown labels get all outcomes (no silent ban).
    """
    key = _pool_key(role_or_archetype, law_chaos=law_chaos,
                    good_evil=good_evil, faction=faction)
    pool = list(ROLE_DEFAULT_POOLS.get(key, DECISION_OUTCOMES))
    if key == "pirate" and int(relationship) >= 2 and "TRADE" not in pool:
        pool.append("TRADE")
    return tuple(d for d in DECISION_OUTCOMES if d in pool)


def resolve_decision(raw_decision: str, allowed: tuple[str, ...] | list[str]) -> str:
    """Compatibility fallback: clamp a raw outcome to the allowed pool.

    The main flow uses gate_allowed_decisions BEFORE the roll and
    select_decision_within_pool(score, allowed). This function stays only as
    a compatibility fallback for callers that still pass a raw outcome.
    """
    if raw_decision in allowed:
        return raw_decision
    if not allowed:
        return raw_decision
    raw_index = DECISION_OUTCOMES.index(raw_decision)
    return min(
        allowed,
        key=lambda d: (abs(DECISION_OUTCOMES.index(d) - raw_index),
                       -DECISION_OUTCOMES.index(d)),
    )


# ---------------------------------------------------------------------------
# Two-stage D&D arbitration: gate BEFORE the roll, then score inside pool
# ---------------------------------------------------------------------------

BRIBE_THREAT_MIN = 0.7
BRIBE_HULL_RATIO_MAX = 0.4


def _norm_unit(value: Any) -> float | None:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if v > 1.0:
        v = v / 100.0
    return max(0.0, min(1.0, v))


def _decision_band(decision: str) -> tuple[int, int]:
    """Score band for one outcome: (low, high), inclusive."""
    low = 0
    for bound, name in _DECISION_BOUNDS:
        if name == decision:
            return low + 1, bound
        low = bound
    return low + 1, 10**9


def select_decision_within_pool(score: int, allowed: tuple[str, ...] | list[str]) -> str:
    """Map a score to a decision ONLY inside the already-gated allowed pool.

    Distance is measured from the score to each allowed decision's score band.
    Ties go to the friendlier outcome (higher index in DECISION_OUTCOMES).
    """
    if not allowed:
        return score_to_decision(score)
    if len(allowed) == 1:
        return str(allowed[0])

    def _key(d: str) -> tuple[int, int]:
        lo, hi = _decision_band(d)
        if score < lo:
            dist = lo - score
        elif score > hi:
            dist = score - hi
        else:
            dist = 0
        try:
            idx = DECISION_OUTCOMES.index(d)
        except ValueError:
            idx = -1
        return dist, -idx

    return min(allowed, key=_key)


def gate_allowed_decisions(
    role_or_archetype: str,
    faction: str | None = None,
    capabilities: Dict[str, Any] | None = None,
    intentions: Dict[str, Any] | None = None,
    hull: float | None = None,
    hullmax: float | None = None,
    fuel: float | None = None,
    threat: float | None = None,
    relationship: int = 0,
    *,
    law_chaos: str | None = None,
    good_evil: str | None = None,
    profile: Dict[str, Any] | None = None,
) -> tuple[tuple[str, ...], Dict[str, Any]]:
    """Stage 1 gate: cut the outcome pool BEFORE the roll.

    Reads two independent axis sets:
      capabilities: STR/CON/DEX/CHA (0..1 or 0..100) - what the ship can do;
                    optionally 'str', 'con', 'dex', 'cha' or uppercase keys.
      intentions:   aggression/caution/greed/reputation - what the NPC wants;
                    optional threat/hull_ratio are also accepted as state.
    Plus live state: hull, hullmax, fuel, threat, relationship.

    Rules:
      * faction/role default pool (dominator -> ATTACK only, closed factions
        have no TRADE, pirate TRADE only at relationship >= 2);
      * BRIBE is contextual: allowed only when threat >= 0.7 or hull_ratio
        <= 0.4. No threat/hull context means no blind BRIBE.
      * intent_hint is not read here: it never expands the pool.
    """
    role_key = _pool_key(role_or_archetype, law_chaos=law_chaos,
                         good_evil=good_evil, faction=faction)
    # Unknown labels raise: no silent fallback.
    decision_archetype_for(role_or_archetype)
    caps = dict(capabilities or {})
    intents = dict(intentions or {})
    prof = dict(profile or {})

    base = allowed_decisions_for(
        role_or_archetype, relationship,
        law_chaos=law_chaos, good_evil=good_evil, faction=faction,
    )
    allowed = list(base)
    restrictions: list[str] = []
    diagnostics: Dict[str, Any] = {
        "role": str(role_or_archetype or "").strip().lower(),
        "pool_key": role_key,
        "faction": str(faction).strip().lower() if faction else None,
        "base_pool": list(base),
        "capabilities": caps,
        "intentions": intents,
        "restrictions": restrictions,
        "trade_blocked": None,
        "bribe_blocked": None,
    }

    # --- TRADE diagnostics: why it was already cut by faction/role pool ---
    if "TRADE" not in allowed:
        role_only = allowed_decisions_for(
            role_or_archetype, relationship, law_chaos=law_chaos, good_evil=good_evil
        )
        if "TRADE" in role_only or role_key in ("dominator", "pirate"):
            reason = f"trade_not_whitelisted_for_{role_key}"
            if faction:
                reason += f"_{str(faction).strip().lower()}"
            if role_key == "pirate" and int(relationship) < 2:
                reason = "pirate_trade_requires_high_rep"
            diagnostics["trade_blocked"] = reason
            restrictions.append(reason)
    elif role_key == "dominator":
        allowed = [d for d in allowed if d != "TRADE"]
        diagnostics["trade_blocked"] = "dominator_never_trades"
        restrictions.append("dominator_never_trades")

    # --- BRIBE context: blind BRIBE is forbidden ---
    if "BRIBE" in allowed:
        raw_threat = threat if threat is not None else intents.get("threat", prof.get("threat"))
        threat_val = _norm_unit(raw_threat)
        hull_ratio = None
        if hull is not None and hullmax is not None:
            try:
                if float(hullmax) > 0:
                    hull_ratio = max(0.0, min(1.0, float(hull) / float(hullmax)))
            except (TypeError, ValueError, ZeroDivisionError):
                hull_ratio = None
        if hull_ratio is None:
            hull_ratio = _norm_unit(intents.get("hull_ratio", prof.get("hull_ratio")))
        diagnostics["state"] = {
            "threat": threat_val,
            "hull_ratio": hull_ratio,
            "fuel": fuel,
        }
        threat_ok = threat_val is not None and threat_val >= BRIBE_THREAT_MIN
        hull_ok = hull_ratio is not None and hull_ratio <= BRIBE_HULL_RATIO_MAX
        if role_key == "dominator":
            allowed = [d for d in allowed if d != "BRIBE"]
            diagnostics["bribe_blocked"] = "dominator_never_bribes"
            restrictions.append("dominator_never_bribes")
        elif not (threat_ok or hull_ok):
            allowed = [d for d in allowed if d != "BRIBE"]
            reason = ("bribe_blocked_no_context" if threat_val is None or hull_ratio is None
                      else f"bribe_blocked_no_threat_hull: threat={threat_val:.2f}, hull_ratio={hull_ratio:.2f}")
            diagnostics["bribe_blocked"] = reason
            restrictions.append(reason)
    elif role_key == "dominator":
        diagnostics["bribe_blocked"] = "dominator_never_bribes"

    result = tuple(d for d in DECISION_OUTCOMES if d in allowed)
    diagnostics["allowed"] = list(result)
    if not result:
        diagnostics["gate_result"] = "blocked"
    elif restrictions or len(result) < len(base):
        diagnostics["gate_result"] = "restricted"
    else:
        diagnostics["gate_result"] = "allowed"
    return result, diagnostics


def profile_modifier(profile: Optional[Dict[str, Any]]) -> int:
    """Optional D&D-profile modifier from NPC stats/state.

    Keys: aggression, caution, charisma in 0..1; hull_ratio 0..1;
    threat 0..1. Absent profile gives 0 (old formula unchanged).
    """
    if not profile:
        return 0

    def _num(name: str) -> float:
        try:
            return max(0.0, float(profile.get(name, 0.0) or 0.0))
        except (TypeError, ValueError):
            return 0.0

    mod = 0
    mod -= int(round(_num("aggression") * 3))
    mod += int(round(_num("caution") * 3))
    mod += int(round(_num("charisma") * 2))
    hull_ratio = profile.get("hull_ratio")
    if hull_ratio is not None:
        try:
            if float(hull_ratio) < 0.35:
                mod += 4
        except (TypeError, ValueError):
            pass
    threat = _num("threat")
    if threat:
        mod += int(round(min(1.0, threat) * 2))
    return mod


def decision_archetype_for(role_or_archetype: str) -> str:
    """Return the formula archetype for a role/archetype label."""
    raw = str(role_or_archetype).strip().lower()
    if raw in ARCHETYPES:
        return raw
    key = _ROLE_DECISION_ALIASES.get(raw, raw)
    if key not in ROLE_DECISION_ARCHETYPE:
        raise ValueError(
            f"unknown role/archetype {role_or_archetype!r}; expected one of {sorted(ROLE_DECISION_ARCHETYPE)}"
        )
    return ROLE_DECISION_ARCHETYPE[key]
RELATIONSHIP_MIN = -2
RELATIONSHIP_MAX = 2
RELATIONSHIP_WEIGHT = 3

# Base score by alignment x archetype (higher = more friendly/cooperative).
# Alignment offset = law_chaos (+1 Lawful / 0 Neutral / -1 Chaotic)
#                  + good_evil  (+4 Good / 0 Neutral / -4 Evil).
_ARCH_BASE: Dict[str, int] = {
    "fighter": 15,
    "trader": 21,
    "smuggler": 11,
    "scout": 15,
    "quest-runner": 18,
}
_LAW_OFFSET = {"Lawful": 1, "Neutral": 0, "Chaotic": -1}
_GOOD_OFFSET = {"Good": 4, "Neutral": 0, "Evil": -4}

ALIGNMENT_ARCHETYPE_BASE: Dict[str, Dict[str, int]] = {}
for _lc in ("Lawful", "Neutral", "Chaotic"):
    for _ge in ("Good", "Neutral", "Evil"):
        _key = f"{_lc}/{_ge}"
        _off = _LAW_OFFSET[_lc] + _GOOD_OFFSET[_ge]
        ALIGNMENT_ARCHETYPE_BASE[_key] = {
            _arch: _base + _off for _arch, _base in _ARCH_BASE.items()
        }

# Small per-race offset. Kept explicit for tuning; not a claim about game lore.
RACE_BASE_OFFSET: Dict[str, int] = {
    "Human": 0,
    "Maloc": -1,
    "Peleng": 0,
    "Gaal": 1,
    "Faeyan": 1,
}

# Score thresholds, lowest (most hostile) to highest (most friendly).
_DECISION_BOUNDS = (
    (14, "ATTACK"),
    (21, "ESCAPE"),
    (27, "HANGUP"),
    (33, "BRIBE"),
    (40, "TRADE"),
)
_DECISION_TOP = "HELP"

# ---------------------------------------------------------------------------
# Real script-layer hook map (verified in SpaceRangersHD_decomp, commit 7948700)
# ---------------------------------------------------------------------------
# Files:
#   source/script/aScript.pas      -> TScript.ExecuteDialogAnswer
#   source/screens/fTalk.pas       -> TfTalk.RunScriptExitAnswer / FastExit / OpenTrade
#   source/script/aScriptFun.pas   -> script built-ins SF_*
#
# Reachability from a space ship dialogue:
#   ATTACK  -> ShipSetBad(GetTalkShip(), Player())
#   ESCAPE  -> OrderJump(GetTalkShip(), <target star>, 1)
#   HANGUP  -> answer command 'exit' -> TfTalk.RunScriptExitAnswer -> ExecuteDialogAnswer
#   BRIBE   -> ShipMoney(Player(), ShipMoney(Player()) - amount)
#   HELP    -> TruceBetweenShips(GetTalkShip(), Player())
#   TRADE   -> NOT reachable via SF_DAnswer in space talk; TfTalk.OpenTrade is
#              only reached from the built-in TfTalk.ShowTrade choice.
SCRIPT_HOOK_MAP: Dict[str, Dict[str, Any]] = {
    "ATTACK": {
        "reachable_from_script": True,
        "call": "ShipSetBad(GetTalkShip(), Player())",
        "source": "aScriptFun.pas SF_ShipSetBad -> TShip.EnemyShip",
    },
    "ESCAPE": {
        "reachable_from_script": True,
        "call": "OrderJump(GetTalkShip(), target_star, 1)",
        "source": "aScriptFun.pas SF_OrderJump -> TShip.OrderJump",
    },
    "HANGUP": {
        "reachable_from_script": True,
        "call": "DAnswer('exit')",
        "source": "aScriptFun.pas SF_DAnswer 'exit' -> TfTalk.AddScriptExitChoice",
    },
    "BRIBE": {
        "reachable_from_script": True,
        "call": "ShipMoney(Player(), ShipMoney(Player()) - amount)",
        "source": "aScriptFun.pas SF_ShipMoney",
    },
    "HELP": {
        "reachable_from_script": True,
        "call": "TruceBetweenShips(GetTalkShip(), Player())",
        "source": "aScriptFun.pas SF_TruceBetweenShips",
    },
    "TRADE": {
        "reachable_from_script": False,
        "call": "TfTalk.OpenTrade (engine callback, not a script built-in)",
        "source": "fTalk.pas TfTalk.ShowTrade/OpenTrade; no 'goods' branch in space SF_DAnswer",
    },
}

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def canonical_race(value: str) -> str:
    v = str(value).strip().title()
    if v not in RACES:
        raise ValueError(f"race must be one of {list(RACES)}, got {value!r}")
    return v


def canonical_alignment(law_chaos: str, good_evil: str) -> str:
    lc = _check_axis(law_chaos, "law_chaos")
    ge = _check_axis(good_evil, "good_evil")
    return f"{lc}/{ge}"


def _check_relationship(value: int) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError(f"relationship must be an int in {RELATIONSHIP_MIN}..{RELATIONSHIP_MAX}")
    if not (RELATIONSHIP_MIN <= value <= RELATIONSHIP_MAX):
        raise ValueError(f"relationship must be in {RELATIONSHIP_MIN}..{RELATIONSHIP_MAX}, got {value}")
    return value


def validate_archetype(value: str) -> str:
    v = str(value).strip().lower()
    if v not in ARCHETYPES:
        raise ValueError(f"archetype must be one of {list(ARCHETYPES)}, got {value!r}")
    return v


def roll_2d10(rng: Optional[random.Random] = None) -> int:
    """2d10 equivalent: two uniform values 1..10, sum 2..20."""
    if rng is None:
        return (secrets.randbelow(10) + 1) + (secrets.randbelow(10) + 1)
    return rng.randint(1, 10) + rng.randint(1, 10)


def base_score(race: str, archetype: str, alignment_key: str) -> int:
    race = canonical_race(race)
    archetype = validate_archetype(archetype)
    if alignment_key not in ALIGNMENT_ARCHETYPE_BASE:
        raise ValueError(f"unknown alignment {alignment_key!r}")
    return ALIGNMENT_ARCHETYPE_BASE[alignment_key][archetype] + RACE_BASE_OFFSET[race]


def score_to_decision(score: int) -> str:
    for bound, decision in _DECISION_BOUNDS:
        if score <= bound:
            return decision
    return _DECISION_TOP


def compute_decision(
    race: str,
    archetype: str,
    law_chaos: str,
    good_evil: str,
    relationship: int,
    *,
    roll: Optional[int] = None,
    rng: Optional[random.Random] = None,
    reaction: int = 0,
    profile: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Compute one dialogue-end decision. Deterministic when roll is supplied.

    reaction is the optional second input from the World reaction layer
    (role_reaction_table). Default 0 keeps the original formula unchanged.
    profile is the optional D&D NPC profile/state modifier.
    """
    race = canonical_race(race)
    archetype = validate_archetype(archetype)
    alignment_key = canonical_alignment(law_chaos, good_evil)
    relationship = _check_relationship(relationship)
    if roll is None:
        roll = roll_2d10(rng)
    if not isinstance(roll, int) or not (2 <= roll <= 20):
        raise ValueError(f"roll must be an int in 2..20, got {roll!r}")

    if not isinstance(reaction, int) or isinstance(reaction, bool):
        raise ValueError(f"reaction must be an int, got {reaction!r}")
    base = base_score(race, archetype, alignment_key)
    modifier = relationship * RELATIONSHIP_WEIGHT
    profile_bonus = profile_modifier(profile)
    score = base + modifier + reaction + profile_bonus + roll
    decision = score_to_decision(score)
    return {
        "race": race,
        "archetype": archetype,
        "alignment": alignment_key,
        "relationship": relationship,
        "base": base,
        "modifier": modifier,
        "reaction": reaction,
        "profile_modifier": profile_bonus,
        "roll": roll,
        "score": score,
        "decision": decision,
        "script_hook": SCRIPT_HOOK_MAP[decision],
    }


# ---------------------------------------------------------------------------
# Per-pilot persistent record
# ---------------------------------------------------------------------------


def _pilots_dir(memory_dir: Optional[Path] = None) -> Path:
    if memory_dir is not None:
        return Path(memory_dir)
    return Path(__file__).parent / "memory" / "pilots"


@dataclass
class PilotRecord:
    ship_id: str
    race: str
    archetype: str
    law_chaos: str
    good_evil: str
    relationship: int = 0

    def alignment_key(self) -> str:
        return canonical_alignment(self.law_chaos, self.good_evil)


def _pilot_path(ship_id: str, memory_dir: Optional[Path]) -> Path:
    safe = "".join(ch for ch in ship_id if ch.isalnum() or ch in "-_.") or "ship"
    return _pilots_dir(memory_dir) / f"{safe}.json"


def get_or_create_pilot(
    ship_id: str,
    race: str,
    archetype: str,
    law_chaos: str,
    good_evil: str,
    *,
    relationship: int = 0,
    memory_dir: Optional[Path] = None,
) -> PilotRecord:
    """Load a cached pilot record or create it once. Relationship persists."""
    path = _pilot_path(ship_id, memory_dir)
    if path.exists():
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return PilotRecord(
                ship_id=data["ship_id"],
                race=canonical_race(data["race"]),
                archetype=validate_archetype(data["archetype"]),
                law_chaos=_check_axis(data["law_chaos"], "law_chaos"),
                good_evil=_check_axis(data["good_evil"], "good_evil"),
                relationship=_check_relationship(int(data.get("relationship", 0))),
            )
        except (json.JSONDecodeError, KeyError, ValueError, OSError):
            pass

    rec = PilotRecord(
        ship_id=ship_id,
        race=canonical_race(race),
        archetype=validate_archetype(archetype),
        law_chaos=_check_axis(law_chaos, "law_chaos"),
        good_evil=_check_axis(good_evil, "good_evil"),
        relationship=_check_relationship(relationship),
    )
    save_pilot(rec, memory_dir=memory_dir)
    return rec


def save_pilot(rec: PilotRecord, *, memory_dir: Optional[Path] = None) -> None:
    path = _pilot_path(rec.ship_id, memory_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(asdict(rec), f, ensure_ascii=False, indent=2)


def set_relationship(
    ship_id: str,
    relationship: int,
    *,
    memory_dir: Optional[Path] = None,
) -> PilotRecord:
    relationship = _check_relationship(relationship)
    path = _pilot_path(ship_id, memory_dir)
    if not path.exists():
        raise FileNotFoundError(f"no pilot record for ship_id={ship_id!r}")
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    data["relationship"] = relationship
    rec = PilotRecord(
        ship_id=data["ship_id"],
        race=canonical_race(data["race"]),
        archetype=validate_archetype(data["archetype"]),
        law_chaos=_check_axis(data["law_chaos"], "law_chaos"),
        good_evil=_check_axis(data["good_evil"], "good_evil"),
        relationship=relationship,
    )
    save_pilot(rec, memory_dir=memory_dir)
    return rec


# ---------------------------------------------------------------------------
# TOON output
# ---------------------------------------------------------------------------


def toon_lookup_table() -> str:
    """Compact TOON lookup table: alignment x archetype -> base score."""
    lines = ["alignment_archetype_base:"]
    for alignment_key in ALIGNMENT_KEYS:
        row = ", ".join(
            f"{arch} {ALIGNMENT_ARCHETYPE_BASE[alignment_key][arch]}" for arch in ARCHETYPES
        )
        lines.append(f"  {alignment_key}: {row}")
    lines.append("race_base_offset:")
    for race in RACES:
        lines.append(f"  {race}: {RACE_BASE_OFFSET[race]}")
    lines.append(
        f"weapon: relationship -2..2, modifier = relationship * {RELATIONSHIP_WEIGHT}, roll = 2d10 (2..20)"
    )
    lines.append("score_ranges:")
    prev = 0
    for bound, decision in _DECISION_BOUNDS:
        lo = prev + 1
        lines.append(f"  {lo}..{bound}: {decision}")
        prev = bound
    lines.append(f"  {prev + 1}+: {_DECISION_TOP}")
    lines.append("default_action_pools:")
    for role in ("dominator", "pirate", "diplomat", "warrior", "trader", "liner", "science", "ranger"):
        lines.append(f"  {role}: {', '.join(allowed_decisions_for(role))}")
        if role == "pirate":
            lines.append("    note: TRADE is added only at relationship >= 2 (cover/black market)")
    lines.append("ranger_by_archetype:")
    for arch in ("fighter", "smuggler", "scout", "quest-runner"):
        lines.append(f"  {arch}: {', '.join(allowed_decisions_for(arch))}")
    return "\n".join(lines)


def _merge_axes_into_profile(
    profile: Optional[Dict[str, Any]],
    capabilities: Optional[Dict[str, Any]],
    intentions: Optional[Dict[str, Any]],
    *,
    hull: float | None = None,
    hullmax: float | None = None,
    threat: float | None = None,
) -> Dict[str, Any]:
    """Merge both axis sets into the profile modifier input.

    Set A (capabilities) maps CHA -> charisma; Set B (intentions) maps
    aggression/caution directly. They are independent and never replace
    each other. Explicit profile keys win over derived values.
    """
    merged: Dict[str, Any] = dict(profile or {})
    caps = capabilities or {}
    intents = intentions or {}
    cha = caps.get("cha", caps.get("CHA"))
    if cha is not None and "charisma" not in merged:
        norm = _norm_unit(cha)
        if norm is not None:
            merged["charisma"] = norm
    for name in ("aggression", "caution"):
        if name in intents and name not in merged:
            norm = _norm_unit(intents.get(name))
            if norm is not None:
                merged[name] = norm
    if "hull_ratio" not in merged and hull is not None and hullmax is not None:
        try:
            if float(hullmax) > 0:
                merged["hull_ratio"] = max(0.0, min(1.0, float(hull) / float(hullmax)))
        except (TypeError, ValueError, ZeroDivisionError):
            pass
    if "threat" not in merged:
        raw_threat = threat if threat is not None else intents.get("threat")
        norm = _norm_unit(raw_threat)
        if norm is not None:
            merged["threat"] = norm
    return merged


def compute_decision_for_role(
    role_or_archetype: str,
    race: str,
    law_chaos: str,
    good_evil: str,
    relationship: int,
    *,
    roll: Optional[int] = None,
    rng: Optional[random.Random] = None,
    reaction: int = 0,
    profile: Optional[Dict[str, Any]] = None,
    faction: Optional[str] = None,
    intent_hint: Optional[str] = None,
    capabilities: Optional[Dict[str, Any]] = None,
    intentions: Optional[Dict[str, Any]] = None,
    hull: float | None = None,
    hullmax: float | None = None,
    fuel: float | None = None,
    threat: float | None = None,
) -> Dict[str, Any]:
    """Two-stage arbitration: gate the pool BEFORE the roll, roll inside it.

    Stage 1: gate_allowed_decisions() cuts faction/role/state outcomes before
    any roll (e.g. TRADE is removed for a closed faction before the roll).
    Stage 2: compute_decision() rolls, then select_decision_within_pool()
    maps the score ONLY to outcomes that passed the gate.

    intent_hint only records tone; it never adds an outcome outside the pool.
    """
    archetype = decision_archetype_for(role_or_archetype)
    lc = _check_axis(law_chaos, "law_chaos")
    ge = _check_axis(good_evil, "good_evil")
    merged_profile = _merge_axes_into_profile(
        profile, capabilities, intentions,
        hull=hull, hullmax=hullmax, threat=threat,
    )
    allowed, gate_diags = gate_allowed_decisions(
        role_or_archetype,
        faction=faction,
        capabilities=capabilities,
        intentions=intentions,
        hull=hull,
        hullmax=hullmax,
        fuel=fuel,
        threat=threat,
        relationship=relationship,
        law_chaos=lc,
        good_evil=ge,
        profile=profile,
    )
    if not allowed:
        # Defensive fallback only: the gate should never return an empty pool
        # for a known role. Keep old compatibility path if it does.
        allowed = allowed_decisions_for(
            role_or_archetype, relationship,
            law_chaos=lc, good_evil=ge, faction=faction,
        )
        gate_diags["fallback_pool"] = list(allowed)

    result = compute_decision(
        race,
        archetype,
        lc,
        ge,
        relationship,
        roll=roll,
        rng=rng,
        reaction=reaction,
        profile=merged_profile or None,
    )
    raw_decision = result["decision"]
    final_decision = select_decision_within_pool(result["score"], allowed)
    pool_key = _pool_key(role_or_archetype, law_chaos=lc, good_evil=ge, faction=faction)
    result["role_or_archetype"] = str(role_or_archetype).strip().lower()
    result["decision_archetype"] = archetype
    result["raw_decision"] = raw_decision
    result["decision"] = final_decision
    result["script_hook"] = SCRIPT_HOOK_MAP[final_decision]
    result["allowed_decisions"] = list(allowed)
    result["restricted"] = final_decision != raw_decision
    result["faction"] = faction.strip().lower() if faction else FACTION_BY_ROLE.get(pool_key, pool_key)
    result["intent_hint"] = intent_hint or ""
    result["gate"] = gate_diags
    result["trade_blocked"] = gate_diags.get("trade_blocked")
    result["bribe_blocked"] = gate_diags.get("bribe_blocked")
    return result


def live_example() -> Dict[str, Any]:
    """Same pilot, two relationship values, same fixed roll -> different decision."""
    args = dict(race="Human", archetype="trader", law_chaos="Neutral", good_evil="Good")
    low = compute_decision(**args, relationship=-2, roll=11)
    high = compute_decision(**args, relationship=2, roll=11)
    return {"pilot": {**args, "roll": 11}, "relationship_-2": low, "relationship_+2": high}
