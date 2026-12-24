"""End-to-end check: diplomat BRIBE -> sector_memory.json -> warrior prompt."""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from unittest import mock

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


def _isolate(tmp: Path) -> None:
    agent.MEMORY_DIR = tmp / "npcs"
    agent.SHEETS_DIR = tmp / "sheets"
    agent.LOG_DIR = tmp / "logs"
    sector_memory.SECTOR_MEMORY_PATH = tmp / "sector_memory.json"
    agent.SHEET_CACHE.clear()
    agent.NPC_MEMORY_CACHE.clear()
    agent.NPC_PENDING.clear()
    agent.SESSIONS.clear()
    agent.CHATS.clear()
    agent.CACHE.clear()
    agent.REQUESTS.clear()
    agent.LAST_ACTIONS.clear()


def main() -> int:
    with tempfile.TemporaryDirectory() as raw_tmp:
        tmp = Path(raw_tmp)
        _isolate(tmp)

        # 1. Diplomat contact in system A. Deterministic context gives BRIBE.
        ctx = dict(DIPLOMAT_CTX)
        decision = agent.formula_decision(ctx)
        assert decision is not None, "formula decision is missing"
        assert decision["decision"] == "BRIBE", decision
        with mock.patch.object(agent, "reply_without_digits",
                               return_value="Пошлина уладит спор."):
            reply = agent.generate(_body(ctx))
        assert reply == "Пошлина уладит спор."

        memory_path = sector_memory.SECTOR_MEMORY_PATH
        assert memory_path.exists(), "sector_memory.json was not created"
        data = json.loads(memory_path.read_text(encoding="utf-8"))
        assert data["max_events"] == 10
        events = data["systems"]["Арц"]
        assert len(events) == 1, events
        event = events[0]
        assert event["npc_name"] == "Лянчер Яхациш"
        assert event["role"] == "diplomat"
        assert event["action"] == "BRIBE"
        assert event["day"] == 3300.17
        assert event["ttl_days"] == 14
        assert 0 < len(event["summary"]) <= 120

        # 2. Another NPC (warrior) in the same system sees the rumor in its system prompt.
        warrior_ctx = dict(ctx)
        warrior_ctx.update({
            "who": "Военный фрегат Страж",
            "type": "Warrior",
            "own": "2",
            "race": "2",
            "p_name": "Рейнджер Ля Гуш",
        })
        prompt = agent.compose_system_prompt(agent.SYSTEM_PROMPT, warrior_ctx)
        assert "СВЕЖИЕ СЛУХИ В СИСТЕМЕ: Арц." in prompt
        assert "Лянчер Яхациш (diplomat, [ACTION:BRIBE])" in prompt
        assert "не ломай текущее решение [ACTION:...]" in prompt

        # 3. TTL filter and max_events displacement.
        sector_memory.add_event(
            "Арц", day=3000.0, npc_id="old_npc", npc_name="Старый капитан",
            role="trader", action="TRADE", ttl_days=14,
        )
        fresh = sector_memory.get_recent_events("Арц", current_day=3300.17)
        assert all(e["npc_name"] != "Старый капитан" for e in fresh), fresh
        for index in range(12):
            sector_memory.add_event(
                "Арц", day=3300.20 + index, npc_id=f"npc-{index}",
                npc_name=f"Капитан {index}", role="ranger", action="HELP",
                ttl_days=14,
            )
        saved = json.loads(memory_path.read_text(encoding="utf-8"))
        assert len(saved["systems"]["Арц"]) == 10, len(saved["systems"]["Арц"])
        prompt_after = agent.compose_system_prompt(agent.SYSTEM_PROMPT, warrior_ctx)
        assert prompt_after.count("- Капитан ") <= 3, prompt_after

        print("FILE:", memory_path)
        print(json.dumps(data, ensure_ascii=False, indent=2))
        print("\n--- SYSTEM PROMPT SNIPPET (warrior, system Арц) ---")
        snippet = prompt[prompt.index("СВЕЖИЕ СЛУХИ В СИСТЕМЕ"):]
        print(snippet)
        print("\nSECTOR_MEMORY_TEST_OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
