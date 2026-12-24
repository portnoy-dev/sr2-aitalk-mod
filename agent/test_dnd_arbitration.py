"""Acceptance checks for D&D arbitration: gate before roll, BRIBE context,
narration guard and TTL log."""

from __future__ import annotations

import pytest

import dnd_decision as dd
from narration_guard import validate_narration, safe_template


def test_two_axis_sets_are_independent_and_read_by_gate():
    allowed, diags = dd.gate_allowed_decisions(
        "trader",
        faction="civilian",
        capabilities={"str": 0.4, "con": 0.7, "dex": 0.8, "cha": 0.9},
        intentions={"aggression": 0.9, "caution": 0.8, "greed": 0.6, "reputation": 0.7},
        hull=90, hullmax=100, threat=0.5,
    )
    assert "TRADE" in allowed
    assert diags["capabilities"]["cha"] == 0.9
    assert diags["intentions"]["aggression"] == 0.9
    # Two axis sets do not replace each other: profile modifier still sees both.
    result = dd.compute_decision_for_role(
        "trader", "Human", "Neutral", "Good", 0, roll=11,
        capabilities={"cha": 1.0},
        intentions={"aggression": 1.0, "caution": 1.0},
    )
    assert result["profile_modifier"] != 0


def test_trade_closed_before_roll_for_closed_faction():
    allowed, diags = dd.gate_allowed_decisions(
        "trader", faction="dominator", relationship=2,
        hull=100, hullmax=100, threat=0.9,
    )
    assert "TRADE" not in allowed
    assert diags["trade_blocked"] is not None
    result = dd.compute_decision_for_role(
        "trader", "Human", "Neutral", "Good", 2, roll=20,
        faction="dominator", hull=100, hullmax=100, threat=0.9,
    )
    assert "TRADE" not in result["allowed_decisions"]
    assert result["decision"] != "TRADE"


def test_bribe_requires_threat_or_low_hull_not_blind():
    blocked, diags = dd.gate_allowed_decisions("pirate", "pirate", relationship=0)
    assert "BRIBE" not in blocked
    assert diags["bribe_blocked"] == "bribe_blocked_no_context"

    blocked2, diags2 = dd.gate_allowed_decisions(
        "pirate", "pirate", threat=0.5, hull=80, hullmax=100,
    )
    assert "BRIBE" not in blocked2
    assert diags2["bribe_blocked"].startswith("bribe_blocked_no_threat_hull")

    by_threat, d3 = dd.gate_allowed_decisions(
        "pirate", "pirate", threat=0.9, hull=100, hullmax=100,
    )
    assert "BRIBE" in by_threat
    assert d3["bribe_blocked"] is None

    by_hull, d4 = dd.gate_allowed_decisions(
        "pirate", "pirate", threat=0.2, hull=20, hullmax=100,
    )
    assert "BRIBE" in by_hull
    assert d4["bribe_blocked"] is None


def test_bribe_not_allowed_for_dominator_even_under_threat():
    allowed, diags = dd.gate_allowed_decisions(
        "dominator", "dominator", threat=1.0, hull=0, hullmax=100,
    )
    assert allowed == ("ATTACK",)
    assert "BRIBE" not in allowed
    assert diags["bribe_blocked"] == "dominator_never_bribes"


@pytest.mark.parametrize("tag,text", [
    ("ATTACK", "Предлагаю выгодный товар и скидку на груз."),
    ("ESCAPE", "Открываю огонь и уничтожу твой корвет."),
    ("TRADE", "Даю залп из всех орудий."),
    ("BRIBE_ASK", "Давай обсудим цену товара и сделку."),
    ("HANGUP", "Ухожу в прыжок, улетаю из системы."),
])
def test_narration_contradiction_replaced_by_template(tag, text):
    out, ok, err = validate_narration(text, tag, {"who": "Пират"})
    assert ok is False
    assert err and err.startswith("narration_contradicts_tag:")
    assert out == safe_template(tag, {"who": "Пират"})
    assert "Пират" in out


@pytest.mark.parametrize("tag,text", [
    ("ATTACK", "Открываю огонь по твоему корвету."),
    ("ESCAPE", "Ухожу в прыжок, разрываю контакт."),
    ("TRADE", "Готов продать товар по честной цене."),
    ("BRIBE_ASK", "Плати отступные, иначе будет плохо."),
    ("HANGUP", "Конец связи, отключаю канал."),
    ("NONE", "Я слушаю тебя."),
])
def test_narration_consistent_text_kept(tag, text):
    out, ok, err = validate_narration(text, tag, {"who": "Пират"})
    assert ok is True
    assert err is None
    assert out == text


def test_reply_without_digits_replaces_contradiction_and_keeps_tag(monkeypatch):
    import sr_ai_agent as agent
    from types import SimpleNamespace

    seen = {}
    monkeypatch.setattr(agent, "_ask_model", lambda *a, **k: "Атакую! [ACTION:ATTACK]")
    monkeypatch.setattr(agent, "handle_action_tag",
                        lambda action, ctx, message="", formula=None: seen.setdefault("action", action))
    decision = {"decision": "ESCAPE", "role": "pirate",
                "decision_archetype": "smuggler", "score": 20, "roll": 10,
                "allowed_decisions": ["ATTACK", "ESCAPE", "HANGUP"]}
    ctx = {"who": "Пират", "hull": "100", "hullmax": "100", "rel": "0"}
    text = agent.reply_without_digits("sys", "user", ctx=ctx, decision=decision)
    assert seen["action"] == "ESCAPE"  # tag kept
    assert text == "Пират уводит корабль из боя и уходит в прыжок."


def test_ttl_uses_sector_memory_only_not_npc_status_versioning(tmp_path):
    import sector_memory
    path = tmp_path / "sector_memory.json"
    sector_memory.add_event("Sol", day=100, npc_id="a", npc_name="A",
                            role="pirate", action="TRADE", ttl_days=5, path=path)
    assert sector_memory.get_recent_events("Sol", 104, path=path)
    assert not sector_memory.get_recent_events("Sol", 106, path=path)
    data = sector_memory.load_memory(path)
    assert "versions" not in data
