"""Faction/role action-pool checks for dnd_decision."""

from __future__ import annotations

import dnd_decision as dd


def test_default_pools_by_faction() -> None:
    assert dd.allowed_decisions_for("dominator") == ("ATTACK",)
    assert dd.allowed_decisions_for("pirate", relationship=0) == (
        "ATTACK", "ESCAPE", "BRIBE"
    )
    assert dd.allowed_decisions_for("pirate", relationship=2) == (
        "ATTACK", "ESCAPE", "BRIBE", "TRADE"
    )
    assert dd.allowed_decisions_for("trader") == (
        "ESCAPE", "HANGUP", "BRIBE", "TRADE", "HELP"
    )
    assert "ATTACK" not in dd.allowed_decisions_for("trader")
    assert "TRADE" not in dd.allowed_decisions_for("diplomat")
    assert dd.allowed_decisions_for("dominator", faction="dominators") == ("ATTACK",)


def test_dominator_never_trades_or_bribes_even_with_high_score() -> None:
    result = dd.compute_decision_for_role(
        "dominator", "Human", "Chaotic", "Evil", 2, roll=20
    )
    assert result["raw_decision"] in ("TRADE", "HELP")
    assert result["decision"] == "ATTACK"
    assert result["allowed_decisions"] == ["ATTACK"]
    assert result["restricted"] is True


def test_base_pirate_trade_maps_to_extort_and_respect_opens_trade() -> None:
    # BRIBE is contextual now: with threat context it replaces blind BRIBE.
    low = dd.compute_decision_for_role(
        "pirate", "Human", "Neutral", "Good", 0, roll=20,
        threat=0.9, hull=100, hullmax=100,
    )
    assert low["raw_decision"] == "TRADE"
    assert low["decision"] == "BRIBE"
    assert "TRADE" not in low["allowed_decisions"]

    high = dd.compute_decision_for_role(
        "pirate", "Human", "Neutral", "Good", 2, roll=20,
        threat=0.9, hull=100, hullmax=100,
    )
    assert high["decision"] == "TRADE"
    assert "TRADE" in high["allowed_decisions"]


def test_pirate_blind_bribe_blocked_without_context() -> None:
    result = dd.compute_decision_for_role(
        "pirate", "Human", "Neutral", "Good", 0, roll=20,
    )
    assert "BRIBE" not in result["allowed_decisions"]
    assert result["bribe_blocked"] is not None
    assert result["decision"] != "BRIBE"


def test_gate_cuts_trade_before_roll_for_closed_faction() -> None:
    allowed, diags = dd.gate_allowed_decisions(
        "trader", faction="dominator", relationship=2,
        capabilities={"cha": 0.9}, intentions={"greed": 0.8},
        hull=100, hullmax=100, threat=0.1,
    )
    assert "TRADE" not in allowed
    assert diags["gate_result"] in ("restricted", "allowed")
    assert diags["allowed"] == list(allowed)
    result = dd.compute_decision_for_role(
        "trader", "Human", "Neutral", "Good", 2, roll=20,
        faction="dominator", hull=100, hullmax=100, threat=0.1,
    )
    assert "TRADE" not in result["allowed_decisions"]
    assert result["decision"] != "TRADE"


def test_civilian_does_not_attack() -> None:
    result = dd.compute_decision_for_role(
        "trader", "Human", "Chaotic", "Evil", -2, roll=2
    )
    assert result["raw_decision"] == "ATTACK"
    assert result["decision"] == "ESCAPE"


def test_intent_hint_never_expands_pool() -> None:
    result = dd.compute_decision_for_role(
        "dominator", "Human", "Chaotic", "Evil", 2, roll=20,
        intent_hint="trade_hint",
    )
    assert result["intent_hint"] == "trade_hint"
    assert result["allowed_decisions"] == ["ATTACK"]
    assert result["decision"] == "ATTACK"


def test_profile_modifier_changes_outcome_deterministically() -> None:
    base = dd.compute_decision_for_role(
        "trader", "Human", "Neutral", "Good", 0, roll=8
    )
    cautious = dd.compute_decision_for_role(
        "trader", "Human", "Neutral", "Good", 0, roll=8,
        profile={"caution": 1.0, "hull_ratio": 0.2, "threat": 1.0},
    )
    aggressive = dd.compute_decision_for_role(
        "trader", "Human", "Neutral", "Good", 0, roll=8,
        profile={"aggression": 1.0},
    )
    assert base["profile_modifier"] == 0
    assert cautious["profile_modifier"] > 0
    assert aggressive["profile_modifier"] < 0
    assert base["score"] != cautious["score"]
    assert base["score"] != aggressive["score"]
    assert cautious["score"] > base["score"] > aggressive["score"]


def test_toon_table_has_default_pools() -> None:
    table = dd.toon_lookup_table()
    assert "default_action_pools:" in table
    assert "dominator: ATTACK" in table
    assert "pirate: ATTACK, ESCAPE, BRIBE" in table
    assert "trader: ESCAPE, HANGUP, BRIBE, TRADE, HELP" in table
