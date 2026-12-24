"""End-to-end check: action bridge agent <-> script endpoints.

Covers:
  * dry_run: no npc_status.json / sector_memory.json writes, applied=False;
  * busy-activity matrix (Kiro §8.5): incompatible tag is not queued;
  * one-shot queue: /action_next -> TAG|id, second call -> NONE;
  * /action_ack: applied=True only for applied=1, detail recorded;
  * /api/actions extended fields;
  * four dialogue scenarios through generate() + model timeout fallback.

All file writes are isolated in tmp_path; production agent/memory and
agent/logs are never touched.
"""

from __future__ import annotations

import http.client
import json
import sys
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import sector_memory  # noqa: E402
import sr_ai_agent as agent  # noqa: E402

DIPLOMAT_CTX = {
    "who": "Лянчер Яхациш",
    "type": "Diplomat",
    "own": "1",
    "race": "1",
    "rel": "100",
    "hull": "212",
    "hullmax": "212",
    "dist": "137",
    "p_hull": "275",
    "p_hullmax": "275",
    "money": "48227",
    "ai": "0",
    "talk": "0",
    "turn": "530",
    "day": "3300.17",
    "star": "Арц",
    "p_name": "Рейнджер Ля Гуш",
}


def _body(ctx: dict[str, str]) -> str:
    return ";".join(f"{k}={v}" for k, v in ctx.items())


def _ctx(**overrides: str) -> dict[str, str]:
    ctx = dict(DIPLOMAT_CTX)
    ctx.update(overrides)
    return ctx


def _decision(outcome: str = "ATTACK") -> dict:
    return {
        "decision": outcome,
        "role": "pirate",
        "decision_archetype": "smuggler",
        "roll": 8,
        "score": 12,
        "allowed_decisions": [outcome],
    }


def _post(port: int, path: str, body: str = "") -> str:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("POST", path, body=body.encode("utf-8"),
                     headers={"Content-Type": "text/plain; charset=utf-8"})
        resp = conn.getresponse()
        return resp.read().decode("utf-8", errors="replace")
    finally:
        conn.close()


def _get_json(port: int, path: str):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("GET", path)
        resp = conn.getresponse()
        return json.loads(resp.read().decode("utf-8"))
    finally:
        conn.close()


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(agent, "MEMORY_DIR", tmp_path / "npcs")
    monkeypatch.setattr(agent, "NPC_STATUS_PATH", tmp_path / "npc_status.json")
    monkeypatch.setattr(agent, "SHEETS_DIR", tmp_path / "sheets")
    monkeypatch.setattr(agent, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(sector_memory, "SECTOR_MEMORY_PATH", tmp_path / "sector_memory.json")
    monkeypatch.setattr(agent, "CONFIG", {
        "provider": "mock", "model": "mock", "temperature": 1.0,
        "max_tokens": 120, "cache_ttl_sec": 180, "language": "ru",
        "fallback": None, "timeout_sec": 30,
        "memory_idle_sec": 20, "memory_max_facts": 5, "port": 0,
    })
    agent.CACHE.clear()
    agent.LAST_ACTIONS.clear()
    agent.SESSIONS.clear()
    agent.CHATS.clear()
    agent.REQUESTS.clear()
    agent.SHEET_CACHE.clear()
    agent.NPC_MEMORY_CACHE.clear()
    agent.NPC_PENDING.clear()
    return tmp_path


@pytest.fixture
def server(env: Path):
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), agent.Handler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield port
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def _fake_model(monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    def fake(system: str, user: str, priority: str = "normal", timeout=None) -> str:
        return text
    monkeypatch.setattr(agent, "_ask_model", fake)


def test_dry_run_does_not_write_memory_and_not_apply(env: Path, monkeypatch: pytest.MonkeyPatch):
    status_file = env / "npc_status.json"
    sector_file = env / "sector_memory.json"
    status_file.write_text('{"sentinel": true}', encoding="utf-8")
    sector_file.write_text('{"sentinel": true}', encoding="utf-8")
    status_before = status_file.read_bytes()
    sector_before = sector_file.read_bytes()

    ctx = _ctx(dry_run="1")
    assert agent.handle_action_tag("ATTACK", ctx, formula=_decision()) == "ATTACK"
    entry = agent.LAST_ACTIONS[-1]
    assert entry["action"] == "ATTACK"
    assert entry["applied"] is False
    assert entry["status"] == "dry_run"
    assert entry["id"] is None
    assert status_file.read_bytes() == status_before
    assert sector_file.read_bytes() == sector_before

    monkeypatch.setattr(agent, "formula_decision", lambda c: _decision())
    _fake_model(monkeypatch, "Сдавайся, рейнджер.")
    text = agent.generate(_body(_ctx(dry_run="1", who="Пиратский корвет Чёрная Звезда")))
    assert text
    assert agent.LAST_ACTIONS[-1]["action"] == "ATTACK"
    assert agent.LAST_ACTIONS[-1]["applied"] is False
    assert agent.LAST_ACTIONS[-1]["status"] == "dry_run"
    assert status_file.read_bytes() == status_before
    assert sector_file.read_bytes() == sector_before
    assert not (env / "sheets").exists()
    # dry_run не ставит действие в очередь
    assert agent.action_next(_body(_ctx(dry_run="1"))) == "NONE"


def test_busy_trade_route_attack_is_conflict_not_queued(env: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(agent, "formula_decision", lambda c: _decision())
    _fake_model(monkeypatch, "Сейчас не до тебя — у меня груз.")
    ctx = _ctx(who="Пиратский корвет Чёрная Звезда", star="Радон",
               busy_activity="TRADE_ROUTE", busy_since="3312.0",
               busy_until="3318.5", busy_target="Планета_Нова")
    body = _body(ctx)
    assert agent.generate(body)
    entry = agent.LAST_ACTIONS[-1]
    assert entry["action"] == "ATTACK"
    assert entry["applied"] is False
    assert entry["conflict"] is True
    assert entry["pending_action"] == "ATTACK"
    assert entry["status"] == "conflict"
    assert entry["busy_activity"] == "trade_route"
    assert entry["busy_target"] == "Планета_Нова"

    state = json.loads((env / "npc_status.json").read_text(encoding="utf-8"))
    npc = state[f"{ctx['who']}|{ctx['star']}"]
    assert npc["busy_activity"] == "trade_route"
    assert npc["busy_since"] == 3312.0
    assert npc["busy_until"] == 3318.5
    assert npc["busy_target"] == "Планета_Нова"
    assert npc["pending_action"] == "ATTACK"
    assert npc["conflict"] is True
    assert npc["updated"]

    assert agent.action_next(body) == "NONE"


def test_busy_patrol_trade_is_deferred_without_conflict(env: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(agent, "formula_decision", lambda c: _decision("TRADE"))
    _fake_model(monkeypatch, "Не сейчас, я на патруле.")
    ctx = _ctx(who="Патрульный катер", star="Радон", busy_activity="patrol")
    assert agent.generate(_body(ctx))
    entry = agent.LAST_ACTIONS[-1]
    assert entry["action"] == "TRADE"
    assert entry["applied"] is False
    assert entry["conflict"] is False
    assert entry["pending_action"] == "TRADE"
    assert entry["status"] == "deferred"
    assert agent.action_next(_body(ctx)) == "NONE"


def test_idle_attack_queue_next_ack_and_actions_api(env: Path, server: int,
                                                    monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(agent, "formula_decision", lambda c: _decision())
    _fake_model(monkeypatch, "Убирайся из системы, пока цел.")
    ctx = _ctx(who="Пиратский корвет Чёрная Звезда", star="Радон")
    body = _body(ctx)
    text = agent.generate(body)
    assert text and "ACTION" not in text

    # Повторная сборка диалога не плодит дубль очереди.
    entry = agent.LAST_ACTIONS[-1]
    action_id = entry["id"]
    assert action_id
    assert entry["applied"] is False
    assert entry["status"] == "pending"
    assert entry["dispatched"] is False
    agent.handle_action_tag("ATTACK", ctx, formula=_decision())
    pending = [e for e in agent.LAST_ACTIONS
               if e.get("npc_key") == f"{ctx['who']}|{ctx['star']}" and e["status"] == "pending"]
    assert len(pending) == 1
    assert pending[0]["id"] == action_id

    first = _post(server, "/action_next", body)
    assert first == f"ATTACK|{action_id}"
    assert _post(server, "/action_next", body) == "NONE"

    actions = _get_json(server, "/api/actions")
    row = next(e for e in actions if e.get("id") == action_id)
    for field in ("ts", "action", "who", "star", "applied", "trigger", "score",
                  "source", "note", "busy_activity", "busy_target",
                  "pending_action", "conflict", "formula", "id", "status",
                  "dispatched", "detail"):
        assert field in row, field
    assert row["dispatched"] is True
    assert row["status"] == "dispatched"
    assert row["applied"] is False

    ack = _post(server, "/action_ack", f"id={action_id};applied=1;detail=attack_set_bad")
    assert ack == "OK"
    actions = _get_json(server, "/api/actions")
    row = next(e for e in actions if e.get("id") == action_id)
    assert row["applied"] is True
    assert row["detail"] == "attack_set_bad"
    assert row["status"] == "applied"

    # ack applied=0 оставляет applied=False
    agent.handle_action_tag("ESCAPE", ctx, formula=_decision("ESCAPE"))
    second_id = agent.LAST_ACTIONS[-1]["id"]
    assert second_id and second_id != action_id
    assert _post(server, "/action_next", body) == f"ESCAPE|{second_id}"
    assert _post(server, "/action_ack", f"id={second_id};applied=0;detail=no_jump_target") == "OK"
    actions = _get_json(server, "/api/actions")
    row = next(e for e in actions if e.get("id") == second_id)
    assert row["applied"] is False
    assert row["detail"] == "no_jump_target"
    assert row["status"] == "failed"


def test_pending_action_not_dispatched_after_npc_becomes_busy(
        env: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(agent, "formula_decision", lambda c: _decision())
    _fake_model(monkeypatch, "Убирайся, пока цел.")
    ctx = _ctx(who="Пиратский корвет Чёрная Звезда", star="Радон")
    body = _body(ctx)
    assert agent.generate(body)
    pending = agent.LAST_ACTIONS[-1]
    assert pending["status"] == "pending"

    # NPC успел стать занятым до того, как скрипт забрал pending-тег.
    busy_ctx = _ctx(**{**ctx, "busy_activity": "trade_route"})
    agent.handle_action_tag("ATTACK", busy_ctx, formula=_decision())
    assert agent.action_next(body) == "NONE"
    assert pending["status"] == "conflict"
    assert pending["dispatched"] is False
    assert pending["applied"] is False
    assert pending["conflict"] is True
    state = json.loads((env / "npc_status.json").read_text(encoding="utf-8"))
    npc = state[f"{ctx['who']}|{ctx['star']}"]
    assert npc["busy_activity"] == "trade_route"
    assert npc["pending_action"] == "ATTACK"
    assert npc["conflict"] is True


def test_four_dialog_scenarios_and_timeout(env: Path, monkeypatch: pytest.MonkeyPatch):
    scenarios = [
        # (ctx overrides, outcome, reply, expected status)
        ({"who": "Пиратский корвет Чёрная Звезда", "star": "Радон"},
         "ATTACK", "Убирайся, пока цел. [ACTION:ATTACK]", "pending"),
        ({"who": "Торговый транспорт Тихий Порт", "star": "Соларис", "type": "TransportGalleon"},
         "TRADE", "Есть товар, рейнджер. [ACTION:TRADE]", "pending"),
        ({"who": "Дипломат Лянчер Яхациш", "star": "Арц", "busy_activity": "pursuit"},
         "BRIBE", "Откупись — и я тебя не трону. [ACTION:BRIBE]", "pending"),
        ({"who": "Патрульный катер", "star": "Таркан", "busy_activity": "patrol"},
         "ATTACK", "Сейчас не до тебя. [ACTION:ATTACK]", "conflict"),
    ]
    produced = []
    for overrides, outcome, reply, expected_status in scenarios:
        monkeypatch.setattr(agent, "formula_decision", lambda c, o=outcome: _decision(o))
        _fake_model(monkeypatch, reply)
        ctx = _ctx(**overrides)
        text = agent.generate(_body(ctx))
        produced.append(text)
        entry = agent.LAST_ACTIONS[-1]
        assert entry["action"] == agent.ACTION_ALIASES.get(outcome, outcome)
        assert entry["status"] == expected_status
        assert entry["applied"] is False
        assert text and "ACTION" not in text
    assert len(set(produced)) == 4
    # У занятого патрулём NPC действие не попало в очередь.
    patrol_body = _body(_ctx(**scenarios[3][0]))
    assert agent.action_next(patrol_body) == "NONE"
    # У idle-торговца действие ждёт выдачи.
    trade_body = _body(_ctx(**scenarios[1][0]))
    assert agent.action_next(trade_body).startswith("TRADE|")

    # Таймаут модели: безопасный фолбэк, действие не ставится в очередь.
    timeout_ctx = _ctx(who="Таймаут-Тест", star="Ницца")
    monkeypatch.setattr(agent, "formula_decision", lambda c: _decision("ATTACK"))

    def boom(system: str, user: str, priority: str = "normal", timeout=None):
        raise TimeoutError("model deadline")

    monkeypatch.setattr(agent, "_ask_model", boom)
    before = len(agent.LAST_ACTIONS)
    text = agent.generate(_body(timeout_ctx))
    assert text
    assert len(agent.LAST_ACTIONS) == before
    assert agent.action_next(_body(timeout_ctx)) == "NONE"
