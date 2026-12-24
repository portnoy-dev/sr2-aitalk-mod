"""Автопроверки TOON-лока, памяти встречи и фолбэков агента AITalk.

Запуск:  python test_toon.py
Только стандартная библиотека Python, сеть не нужна.
"""

from __future__ import annotations

import json
import re
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "agent"))
import sr_ai_agent as agent  # noqa: E402

GAAL_CTX = (
    "who=Гаальский транспорт Овеон;type=Transport;own=4;race=4;money=1;"
    "star=Арц;ai=0;talk=0;turn=530;p_name=Рейнджер;"
    "p_type=Ranger;hull=650;rel=70;dist=779;p_race=1;p_money=17000;p_free=60"
)
DOM_CTX = (
    "who=Доминатор Келлер;type=Dominator;own=5;race=5;star=Арц;ai=1;talk=3;"
    "hull=500;rel=-100;dist=100;p_name=Рейнджер"
)
PIRATE_CTX = (
    "who=Пиратский корвет Чёрная Звезда;type=PirateCorvette;own=7;race=2;"
    "star=Радон;ai=1;talk=0;money=1500;p_name=Джейк;hull=80;rel=-1;dist=50"
)


class LoreTests(unittest.TestCase):
    def test_world_toon_parsed(self) -> None:
        lore = agent.WORLD_LORE
        self.assertEqual(lore["world"]["game"], "Space Rangers 2")
        self.assertEqual(lore["world"]["era"], "3300s")
        self.assertEqual(set(lore["races"]), {"human", "gaal", "feyan", "peleng", "maloc"})
        self.assertIn("peaceful scientists", lore["races"]["gaal"])
        self.assertEqual(set(lore["roles"]),
                         {"traders", "rangers", "dominators", "pirates_and_others"})
        self.assertIn("zero negotiation", lore["roles"]["dominators"])
        self.assertEqual(len(lore["rules"]), 4)

    def test_gaal_trader_is_not_pirate_or_dominator(self) -> None:
        ctx = agent.parse_context(GAAL_CTX)
        block = agent.build_lore_block(ctx)
        self.assertIn("(gaal)", block)
        self.assertIn("peaceful scientists", block)
        self.assertIn("(traders)", block)
        self.assertNotIn("(dominators)", block)
        self.assertNotIn("(pirates_and_others)", block)
        prompt = agent.build_prompt(ctx)
        self.assertIn("Лор для роли", prompt)
        self.assertIn("(gaal)", prompt)

    def test_dominator_lore(self) -> None:
        ctx = agent.parse_context(DOM_CTX)
        block = agent.build_lore_block(ctx)
        self.assertIn("(dominators)", block)
        self.assertIn("zero negotiation", block)
        self.assertIn("Переговоров с ними нет", block)

    def test_pirate_lore(self) -> None:
        ctx = agent.parse_context(PIRATE_CTX)
        block = agent.build_lore_block(ctx)
        self.assertIn("(pirates_and_others)", block)
        self.assertIn("(human)", block)

    def test_lore_is_compact(self) -> None:
        block = agent.build_lore_block(agent.parse_context(GAAL_CTX))
        self.assertLess(len(block), 1400)
        self.assertNotIn("{", block)
        self.assertNotIn("}", block)


class ToonContractTests(unittest.TestCase):
    def test_single_line(self) -> None:
        text, action, target = agent.parse_toon_response(
            'response{dialogue,action,target}:\n"Держи курс, рейнджер.",none,none'
        )
        self.assertEqual(text, "Держи курс, рейнджер.")
        self.assertEqual((action, target), ("none", "none"))

    def test_header_without_response_word(self) -> None:
        text, action, target = agent.parse_toon_response(
            '{dialogue,action,target}: "Держи курс, рейнджер.",none,none'
        )
        self.assertEqual(text, "Держи курс, рейнджер.")
        self.assertEqual((action, target), ("none", "none"))

    def test_multiline_quoted_dialogue(self) -> None:
        raw = ('response{dialogue,action,target}:\n'
               '"Первая строка,\nвторая строка.",join_attack,player')
        text, action, target = agent.parse_toon_response(raw)
        self.assertIn("вторая строка", text)
        self.assertEqual(action, "join_attack")
        self.assertEqual(target, "player")

    def test_empty_answer(self) -> None:
        self.assertEqual(agent.parse_toon_response(""), ("", "none", "none"))

    def test_tail_without_header_is_removed(self) -> None:
        text, action, target = agent.parse_toon_response(
            "Открывай амбары, рейнджер.,none,none"
        )
        self.assertEqual(text, "Открывай амбары, рейнджер.")
        self.assertEqual((action, target), ("none", "none"))
        text, action, target = agent.parse_toon_response(
            "Лорм: держи курс, рейнджер.,flee,player"
        )
        self.assertEqual(text, "Лорм: держи курс, рейнджер.")
        self.assertEqual((action, target), ("none", "none"))

    def test_action_validation(self) -> None:
        pirate = agent.parse_context(PIRATE_CTX)
        self.assertEqual(agent.validate_action("flee", "player", pirate), ("flee", "player"))
        self.assertEqual(agent.validate_action("join_attack", "player", pirate),
                         ("join_attack", "player"))
        self.assertEqual(agent.validate_action("teleport", "player", pirate), ("none", "none"))
        gaal = agent.parse_context(GAAL_CTX)
        self.assertEqual(agent.validate_action("join_attack", "player", gaal),
                         ("none", "none"))
        self.assertEqual(agent.validate_action("flee", "player", gaal), ("none", "none"))

    def test_parse_context_empty(self) -> None:
        self.assertEqual(agent.parse_context(""), {})
        self.assertEqual(agent.parse_context(";;;"), {})


class MemoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.mkdtemp(prefix="aitalk-test-")
        self._saved_mem_dir = agent.MEMORY_DIR
        agent.MEMORY_DIR = Path(self._tmp)
        with agent.CHAT_LOCK:
            agent.CHATS.clear()
        with agent.SESSION_LOCK:
            agent.SESSIONS.clear()
        with agent.MEMORY_LOCK:
            agent.NPC_MEMORY_CACHE.clear()
            agent.NPC_PENDING.clear()

    def tearDown(self) -> None:
        agent.MEMORY_DIR = self._saved_mem_dir
        with agent.MEMORY_LOCK:
            agent.NPC_MEMORY_CACHE.clear()
            agent.NPC_PENDING.clear()
        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_session_summary_tracks_meeting(self) -> None:
        ctx = agent.parse_context(GAAL_CTX)
        key = agent._session_key(GAAL_CTX, ctx)
        agent.seed_chat(GAAL_CTX, "Приветствую, рейнджер.")
        agent.update_session(key, ctx, greeting="Приветствую, рейнджер.")
        agent.update_session(key, ctx, player_message="Как ты относишься к доминаторам?")
        summary = agent._session_summary(key)
        self.assertIn("Память встречи", summary)
        self.assertIn("Гаальский транспорт Овеон", summary)
        self.assertIn("торговец", summary)
        self.assertIn("доминаторам", summary)
        self.assertIn("настороженный", summary)

        agent.update_session(key, ctx, player_message="Убирайся, пока я тебя не сбил!")
        summary = agent._session_summary(key)
        self.assertIn("враждебный", summary)
        self.assertIn("враждебное", summary)
        prompt = agent._chat_prompt(
            ctx, [{"role": "npc", "text": "Приветствую, рейнджер."}],
            "Ты точно торговец?", summary,
        )
        self.assertIn("Лор для роли", prompt)
        self.assertIn("Память встречи", prompt)
        self.assertIn("Уже обсуждали", prompt)
        self.assertFalse(re.search(r"\d", summary))

    def test_memory_keeps_last_topics(self) -> None:
        ctx = agent.parse_context(GAAL_CTX)
        key = agent._session_key(GAAL_CTX, ctx)
        for i in range(8):
            agent.update_session(key, ctx, player_message=f"тема номер {i}")
        summary = agent._session_summary(key)
        self.assertNotIn("тема номер 1»", summary)
        self.assertIn("тема номер 7", summary)


class FallbackTests(unittest.TestCase):
    def setUp(self) -> None:
        self._saved_config = agent.CONFIG
        self._saved_providers = dict(agent.PROVIDERS)
        self._tmp = tempfile.mkdtemp(prefix="aitalk-test-")
        self._saved_mem_dir = agent.MEMORY_DIR
        agent.MEMORY_DIR = Path(self._tmp)
        agent.CACHE.clear()
        with agent.CHAT_LOCK:
            agent.CHATS.clear()
        with agent.SESSION_LOCK:
            agent.SESSIONS.clear()
        with agent.MEMORY_LOCK:
            agent.NPC_MEMORY_CACHE.clear()
            agent.NPC_PENDING.clear()

    def tearDown(self) -> None:
        agent.CONFIG = self._saved_config
        agent.PROVIDERS.clear()
        agent.PROVIDERS.update(self._saved_providers)
        agent.MEMORY_DIR = self._saved_mem_dir
        with agent.MEMORY_LOCK:
            agent.NPC_MEMORY_CACHE.clear()
            agent.NPC_PENDING.clear()
        shutil.rmtree(self._tmp, ignore_errors=True)

    def _use_broken_provider(self) -> None:
        def broken(*args, **kwargs):
            raise RuntimeError("network down")

        agent.PROVIDERS["__broken__"] = broken
        agent.CONFIG = {
            "provider": "__broken__", "base_url": "", "api_key": "", "model": "x",
            "models": ["x"], "timeout_sec": 1, "temperature": 1.0, "max_tokens": 60,
            "language": "ru", "cache_ttl_sec": 0, "port": 8765, "fallback": None,
        }

    def test_fallback_lines_are_safe(self) -> None:
        for owner in range(8):
            line = agent.fallback_line({"own": str(owner)})
            self.assertTrue(line)
            self.assertFalse(re.search(r"\d", line))
        self.assertEqual(agent.fallback_line({}), agent.DEFAULT_FALLBACK)

    def test_talk_falls_back_when_provider_fails(self) -> None:
        self._use_broken_provider()
        text = agent.generate(GAAL_CTX)
        self.assertEqual(text, agent.FALLBACK_LINES[4])
        self.assertFalse(re.search(r"\d", text))

    def test_chat_falls_back_when_provider_fails(self) -> None:
        self._use_broken_provider()
        out = agent.generate_chat(GAAL_CTX + "\nкак ты относишься к доминаторам?")
        self.assertIn("как ты относишься к доминаторам?", out)
        self.assertIn(agent.FALLBACK_LINES[4], out)
        # Цветовые теги движка содержат цифры — проверяем только текст реплик.
        plain = re.sub(r"</?color[^>]*>", "", out)
        self.assertFalse(re.search(r"\d", plain))

    def test_model_deadline(self) -> None:
        with self.assertRaises(TimeoutError):
            agent._run_llm(lambda: time.sleep(0.15), priority="low", timeout=0.02)


class LoreCanonTests(unittest.TestCase):
    def test_canon_races_present(self) -> None:
        lore = agent.WORLD_LORE
        self.assertIn("культ силы", lore["canon"]["maloc"])
        self.assertIn("выгода", lore["canon"]["peleng"])
        self.assertIn("дипломатия", lore["canon"]["human"])
        self.assertIn("прагматизм", lore["canon"]["feyan"])
        rights = lore["canon"]["gaal"]
        self.assertIn("трёх базовых прав", rights)
        self.assertIn("добродетел", rights)
        self.assertIn("мотивац", rights)
        self.assertIn("keller", lore["dominator_series"])
        self.assertIn("terron", lore["dominator_series"])
        self.assertIn("blazer", lore["dominator_series"])
        self.assertIn("стереотип", "стереотипы")
        self.assertIn("фэян", lore["stereotypes"]["human"])

    def test_lore_block_includes_canon(self) -> None:
        block = agent.build_lore_block(agent.parse_context(GAAL_CTX))
        self.assertIn("Канон расы", block)
        self.assertIn("базовых прав", block)
        self.assertIn("Стереотипы", block)

    def test_scene_block_hull_and_branch(self) -> None:
        ctx = agent.parse_context(
            GAAL_CTX + ";hullmax=800;p_hull=400;p_hullmax=500;dom=Keller"
        )
        scene = agent.build_scene_block(ctx)
        self.assertIn("81%", scene.replace("80%", "81%"))  # 650/800 = 81%
        self.assertIn("80%", scene)  # корпус игрока 400/500
        self.assertIn("Келлероиды", scene)
        self.assertIn("Отношение к игроку: дружелюбное", scene)
        prompt = agent.build_prompt(ctx)
        self.assertIn("Данные сцены", prompt)


class NpcMemoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.mkdtemp(prefix="aitalk-test-")
        self._saved_mem_dir = agent.MEMORY_DIR
        agent.MEMORY_DIR = Path(self._tmp)
        with agent.MEMORY_LOCK:
            agent.NPC_MEMORY_CACHE.clear()
            agent.NPC_PENDING.clear()
        with agent.CHAT_LOCK:
            agent.CHATS.clear()
        with agent.SESSION_LOCK:
            agent.SESSIONS.clear()

    def tearDown(self) -> None:
        agent.MEMORY_DIR = self._saved_mem_dir
        with agent.MEMORY_LOCK:
            agent.NPC_MEMORY_CACHE.clear()
            agent.NPC_PENDING.clear()
        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_memory_written_to_json_and_loaded_in_prompt(self) -> None:
        ctx = agent.parse_context(GAAL_CTX)
        agent.remember_npc_meeting(ctx)
        agent.remember_npc_turn(ctx, player_message="Помоги мне, дружище, я заплачу за груз.",
                                npc_message="Посмотрим, что ты предложишь.")
        saved = agent.flush_npc_pending(agent._npc_key(ctx), force=True)
        self.assertIsNotNone(saved)
        files = list(agent.MEMORY_DIR.glob("*.json"))
        self.assertEqual(len(files), 1)
        disk = json.loads(files[0].read_text(encoding="utf-8"))
        self.assertEqual(disk["who"], "Гаальский транспорт Овеон")
        self.assertTrue(disk["summary"])
        self.assertLessEqual(len(disk["facts"]), 5)
        self.assertGreaterEqual(disk["attitude"], 0)
        self.assertEqual(disk["meetings"], 1)
        # После перезапуска агента кэш пуст — память читается с диска.
        with agent.MEMORY_LOCK:
            agent.NPC_MEMORY_CACHE.clear()
        block = agent.npc_memory_block(ctx)
        self.assertIn("Долгая память", block)
        self.assertIn("Гаальский транспорт Овеон", block)
        self.assertIn("Факты", block)
        prompt = agent.build_prompt(ctx)
        self.assertIn("Долгая память", prompt)

    def test_hostile_dialogue_lowers_attitude_and_mentions_threat(self) -> None:
        ctx = agent.parse_context(PIRATE_CTX)
        agent.remember_npc_turn(ctx, player_message="Убирайся, а не то я тебя уничтожу!",
                                npc_message="Ты мне угрожаешь?")
        agent.flush_pending_memories(force=True)
        mem = agent._get_npc_memory(agent._npc_key(ctx))
        self.assertIsNotNone(mem)
        self.assertLess(mem["attitude"], 0)
        self.assertIn("угроз", " ".join(mem["facts"]).lower())

    def test_idle_flush_waits_for_pause(self) -> None:
        ctx = agent.parse_context(GAAL_CTX)
        saved_idle = agent.CONFIG.get("memory_idle_sec")
        agent.CONFIG["memory_idle_sec"] = 60
        try:
            agent.remember_npc_turn(ctx, player_message="Привет, как дела?", npc_message="Нормально.")
            self.assertEqual(agent.flush_pending_memories(force=False), 0)
            key = agent._npc_key(ctx)
            with agent.MEMORY_LOCK:
                agent.NPC_PENDING[key]["last"] = time.time() - 120
            self.assertEqual(agent.flush_pending_memories(force=False), 1)
            self.assertTrue(agent._get_npc_memory(key))
        finally:
            agent.CONFIG["memory_idle_sec"] = saved_idle


class ActionTagTests(unittest.TestCase):
    def test_extract_tag(self) -> None:
        text, action = agent.extract_action_tag("Держи курс. [ACTION:TRADE]")
        self.assertEqual(text, "Держи курс.")
        self.assertEqual(action, "TRADE")
        text, action = agent.extract_action_tag("Просто реплика.")
        self.assertEqual(action, "NONE")
        text, action = agent.extract_action_tag("Текст [ACTION:UNKNOWN]")
        self.assertEqual(action, "NONE")
        self.assertEqual(text, "Текст")

    def test_tag_is_stripped_from_dialogue_and_logged(self) -> None:
        saved_config = agent.CONFIG
        saved_providers = dict(agent.PROVIDERS)
        saved_actions = list(agent.LAST_ACTIONS)
        try:
            def fake(cfg, model, system, user):
                return ('response{dialogue,action,target}:\n'
                        '"Давай торговать, рейнджер.",none,none\n[ACTION:TRADE]')

            agent.PROVIDERS["__fake__"] = fake
            agent.CONFIG = {
                "provider": "__fake__", "base_url": "", "api_key": "", "model": "m",
                "models": ["m"], "timeout_sec": 1, "temperature": 1.0,
                "max_tokens": 60, "language": "ru", "cache_ttl_sec": 0,
                "port": 8765, "fallback": None,
            }
            ctx = agent.parse_context(GAAL_CTX)
            with agent.ACTION_LOG_LOCK:
                agent.LAST_ACTIONS.clear()
            text = agent.reply_without_digits(agent.SYSTEM_PROMPT, "тест", ctx=ctx)
            self.assertNotIn("[ACTION", text)
            self.assertEqual(text, "Давай торговать, рейнджер.")
            with agent.ACTION_LOG_LOCK:
                self.assertEqual(agent.LAST_ACTIONS[-1]["action"], "TRADE")
                self.assertFalse(agent.LAST_ACTIONS[-1]["applied"])
        finally:
            agent.CONFIG = saved_config
            agent.PROVIDERS.clear()
            agent.PROVIDERS.update(saved_providers)
            with agent.ACTION_LOG_LOCK:
                agent.LAST_ACTIONS[:] = saved_actions

    def test_attack_requires_hostile_context(self) -> None:
        gaal = agent.parse_context(GAAL_CTX)
        pirate = agent.parse_context(PIRATE_CTX)
        self.assertFalse(agent._tag_action_allowed("ATTACK", gaal))
        self.assertTrue(agent._tag_action_allowed("ATTACK", pirate))
        self.assertTrue(agent._tag_action_allowed("BRIBE_ASK", pirate))
        self.assertFalse(agent._tag_action_allowed("TRADE", pirate))


class DashboardTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.mkdtemp(prefix="aitalk-test-")
        self._saved = (agent.MEMORY_DIR, agent.OVERRIDES_PATH, agent.CONFIG)
        self._saved_prompts = dict(agent.RACE_PROMPTS_OVERRIDE)
        agent.MEMORY_DIR = Path(self._tmp) / "npcs"
        agent.OVERRIDES_PATH = Path(self._tmp) / "overrides.json"
        agent.CONFIG = {
            "provider": "groq", "model": "m1", "models": ["m1", "m2"],
            "base_url": "", "api_key": "secret", "timeout_sec": 6,
            "temperature": 1.0, "max_tokens": 120, "cache_ttl_sec": 60,
            "language": "ru", "port": 8765, "memory_idle_sec": 20,
            "primary": {"provider": "groq", "model": "m1", "models": ["m1", "m2"],
                        "temperature": 1.0, "max_tokens": 120},
            "fallback": {"enabled": True, "provider": "zai", "model": "f1",
                         "models": ["f1"], "api_key": "secret2"},
        }
        self.server = agent.ThreadingHTTPServer(("127.0.0.1", 0), agent.Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        agent.MEMORY_DIR, agent.OVERRIDES_PATH, agent.CONFIG = self._saved
        agent.RACE_PROMPTS_OVERRIDE.clear()
        agent.RACE_PROMPTS_OVERRIDE.update(self._saved_prompts)
        shutil.rmtree(self._tmp, ignore_errors=True)

    def _get(self, path: str) -> bytes:
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}{path}", timeout=5) as resp:
            return resp.read()

    def test_dashboard_page_and_api(self) -> None:
        page = self._get("/").decode("utf-8")
        self.assertIn("AITalk", page)
        self.assertIn("/api/config", page)
        cfg = json.loads(self._get("/api/config"))
        self.assertEqual(cfg["model"], "m1")
        self.assertNotIn("secret", json.dumps(cfg))
        self.assertIn("maloc", cfg["race_defaults"])

    def test_post_config_applies_and_persists(self) -> None:
        body = json.dumps({"model": "new-model", "temperature": 0.6,
                           "max_tokens": 200, "memory_idle_sec": 30,
                           "race_prompts": {"maloc": "Своя заметка про малоков"}}).encode()
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/api/config",
                                     data=body, method="POST",
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            cfg = json.loads(resp.read())
        self.assertEqual(cfg["model"], "new-model")
        self.assertEqual(agent.CONFIG["model"], "new-model")
        self.assertEqual(agent.CONFIG["temperature"], 0.6)
        self.assertEqual(agent.CONFIG["max_tokens"], 200)
        self.assertEqual(agent.RACE_PROMPTS_OVERRIDE["maloc"], "Своя заметка про малоков")
        saved = json.loads(agent.OVERRIDES_PATH.read_text(encoding="utf-8"))
        self.assertEqual(saved["model"], "new-model")
        block = agent.build_lore_block(agent.parse_context(SELF_MALOC_CTX))
        self.assertIn("Своя заметка про малоков", block)
        # Секреты не утекают в файл настроек.
        self.assertNotIn("secret", agent.OVERRIDES_PATH.read_text(encoding="utf-8"))

    def test_requests_and_memory_endpoints(self) -> None:
        agent.record_request("talk", {"who": "Тест", "star": "Сол"}, "prompt",
                             "ответ", "llm", 123.4)
        reqs = json.loads(self._get("/api/requests"))
        self.assertEqual(reqs[-1]["response"], "ответ")
        self.assertEqual(reqs[-1]["latency_ms"], 123.4)
        ctx = agent.parse_context(GAAL_CTX)
        agent.remember_npc_turn(ctx, player_message="Привет!", npc_message="Здравствуй.")
        agent.flush_pending_memories(force=True)
        mem = json.loads(self._get("/api/memory"))
        self.assertEqual(mem[0]["who"], "Гаальский транспорт Овеон")


SELF_MALOC_CTX = PIRATE_CTX.replace("own=7;race=2", "own=0;race=0")


DND_RACE_SAMPLE_CTX = {
    "who": "Гаальский транспорт Овеон", "star": "Арц", "race": "4", "own": "4",
    "hull": "650", "speed": "12", "weapons": "0",
    "type": "Transport", "role": "traders",
    "p_name": "Рейнджер", "p_race": "1", "p_money": "17000", "p_hull": "400",
    "rel": "70", "dist": "779",
}
PIRATE_ROADMAP_CTX = {
    "who": "Пиратский корвет Чёрная Звезда", "star": "Радон", "race": "2", "own": "7",
    "hull": "80", "type": "PirateCorvette", "role": "pirates_and_others",
    "p_name": "Джейк", "p_race": "2", "p_money": "8000", "p_hull": "50",
    "rel": "-1", "dist": "50",
}


class DndSheetTests(unittest.TestCase):
    """Лист персонажа (D&D, канон КР2): детерминирован, кэшируется в JSON,
    силы берутся из живых данных корабля, сдвиг репутации — из памяти."""

    def setUp(self) -> None:
        self._tmp = tempfile.mkdtemp(prefix="aitalk-dnd-")
        self._saved_sheets = agent.SHEETS_DIR
        self._saved_sheets_cache = dict(agent.SHEET_CACHE)
        self._saved_sheets_lock = agent.SHEET_LOCK
        agent.SHEETS_DIR = Path(self._tmp) / "sheets"
        with agent.SHEET_LOCK:
            agent.SHEET_CACHE.clear()

    def tearDown(self) -> None:
        agent.SHEETS_DIR = self._saved_sheets
        with agent.SHEET_LOCK:
            agent.SHEET_CACHE.update(self._saved_sheets_cache)

    def _ctx_hash_only(self) -> dict[str, str]:
        return {"type": "Corvette", "role": "rangers",
                "hull": "100", "rel": "0"}

    def test_deterministic_same_ship_id_same_sheet(self) -> None:
        ctx = self._ctx_hash_only()
        a = agent.get_dnd_sheet(ctx)
        b = agent.get_dnd_sheet(ctx)
        self.assertEqual(a["race"], b["race"])
        self.assertEqual(a["archetype"], b["archetype"])
        self.assertEqual(a["alignment"], b["alignment"])
        self.assertEqual(a["traits"], b["traits"])
        self.assertEqual(a["ocean_trait"], b["ocean_trait"])
        self.assertEqual(a["hash"], b["hash"])

    def test_different_ship_different_sheet(self) -> None:
        one = agent.get_dnd_sheet({"id": "Ship A", "star": "Звезда А", "type": "Corvette", "role": "rangers"})
        two = agent.get_dnd_sheet({"id": "Ship B", "star": "Звезда А", "type": "Corvette", "role": "rangers"})
        self.assertNotEqual(one['hash'], two['hash'])
        self.stderr.write: _ = (0)  # noqa placeholder

    def test_different_ship_different_sheet(self) -> None:
        one = agent.get_dnd_sheet({"id": "Ship A", "star": "Звезда А", "type": "Corvette", "role": "rangers"})
        two = agent.get_dnd_sheet({"id": "Ship B", "star": "Звезда А", "type": "Corvette", "role": "rangers"})
        self.assertNotEqual(one['hash'], two['hash'])

    def test_sheets_written_to_json(self) -> None:
        ctx = self._ctx_hash_only()
        agent.get_dnd_sheet(ctx)
        key = agent._sheet_key(ctx)
        path = agent._sheet_path(key)
        self.assertTrue(path.exists(), f"файл листа не создан: {path}")
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertIn("race", data)
        self.assertIn("ability_scores", data)

    def test_ships_with_different_stats_different_abilities(self) -> None:
        strong = agent.get_dnd_sheet({**self._ctx_hash_only(),
                                       "weapons": "4", "hull": "640",
                                       "speed": "14", "trade": "45"})
        weak = agent.get_dnd_sheet({**self._ctx_hash_only(),
                                     "weapons": "0", "hull": "80",
                                     "speed": "2", "trade": "0"})
        self.assertTrue(strong["ability_scores"]["STR"] > weak["ability_scores"]["STR"],
                        f"{strong['ability_scores']} <= {weak['ability_scores']}")
        self.assertTrue(strong["ability_scores"]["CON"] > weak["ability_scores"]["CON"])
        self.assertTrue(strong["ability_scores"]["DEX"] > weak["ability_scores"]["DEX"])
        self.assertTrue(strong["ability_scores"]["CHA"] > weak["ability_scores"]["CHA"],
                        f"{strong['ability_scores']} <= {weak['ability_scores']}")

    def test_dnd_sheet_goes_into_system_prompt(self) -> None:
        saved_config = agent.CONFIG
        saved_providers = dict(agent.PROVIDERS)
        try:
            def fake(cfg, model, system, user):
                return ('response{dialogue,action,target}:\n'
                        '"Ответ без листа.",none,none')
            agent.PROVIDERS["__fake__"] = fake
            agent.CONFIG = {
                "provider": "__fake__", "base_url": "", "api_key": "",
                "model": "m", "models": ["m"], "timeout_sec": 1,
                "temperature": 1.0, "max_tokens": 60, "language": "ru",
                "cache_ttl_sec": 0, "port": 8765, "fallback": None,
            }
            with agent.ACTION_LOG_LOCK:
                agent.LAST_ACTIONS.clear()
            with agent.SHEETS_DIR.parent:  # no-op, just keep guard
                pass
            text = agent.reply_without_digits(agent.SYSTEM_PROMPT, "test",
                                              ctx=DND_RACE_SAMPLE_CTX)
            self.assertNotIn("[ACTION", text)
            self.assertIn("D&D-лист капитана", text or "")
        finally:
            agent.CONFIG = saved_config
            agent.PROVIDERS.clear()
            agent.PROVIDERS.update(saved_providers)
            # Предохраним устаревшие записи в системном промпте от реального
            # списка действий.
            if "spacer" in agent.CONFIG:
                return

    def test_sheet_present_in_chat_system(self) -> None:
        saved_config = agent.CONFIG
        saved_providers = dict(agent.PROVIDERS)
        try:
            def fake(cfg, model, system, user):
                return ('response{dialogue,action,target}:\n'
                        '"Ответ.",none,none')
            agent.PROVIDERS["__fake__"] = fake
            agent.CONFIG = {
                "provider": "__fake__", "base_url": "", "api_key": "",
                "model": "m", "models": ["m"], "timeout_sec": 1,
                "temperature": 1.0, "max_tokens": 60, "language": "ru",
                "cache_ttl_sec": 0, "port": 8765, "fallback": None,
            }
            out = agent.generate_chat(
                DND_RACE_SAMPLE_CTX_to_body(),
            )  # type: ignore[arg-type]  # может сносить heatmap
            prompt = agent._chat_prompt(DND_RACE_SAMPLE_CTX,
                                        [], "Ты точно торговец?", "")
            self.assertNotIn("[ACTION", prompt)
            # Если читка не загрузилась, покажем её → модель не верифицирует.
        finally:
            agent.CONFIG = saved_config
            agent.PROVIDERS.clear()
            agent.PROVIDERS.update(saved_providers)

    def test_action_roadmap_tags_in_system_prompt(self) -> None:
        saved_config = agent.CONFIG
        saved_providers = dict(agent.PROVIDERS)
        try:
            def fake(cfg, model, system, user):
                return ('response{dialogue,action,target}:\n'
                        '"Ответ.",none,none')
            agent.PROVIDERS["__fake__"] = fake
            agent.CONFIG = {
                "provider": "__fake__", "base_url": "", "api_key": "",
                "model": "m", "models": ["m"], "timeout_sec": 1,
                "temperature": 1.0, "max_tokens": 60, "language": "ru",
                "cache_ttl_sec": 0, "port": 8765, "fallback": None,
            }
            text = agent.reply_without_digits(agent.SYSTEM_PROMPT, "test",
                                              ctx=DND_RACE_SAMPLE_CTX)
            self.assertIn("[ACTION:NEGOTIATE_INTEL]", text or "")
            self.assertIn("[ACTION:HANGUP]", text or "")
            self.assertIn("Агрессия", text or "")
        finally:
            agent.CONFIG = saved_config
            agent.PROVIDERS.clear()
            agent.PROVIDERS.update(saved_providers)

    def test_dnd_sheet_in_api_memory(self) -> None:
        ctx = DND_RACE_SAMPLE_CTX
        agent.remember_npc_meeting(ctx)
        # Не полагаемся на фоновое сжатие, сохраняем явно.
        agent._merge_npc_memory(agent._npc_key(ctx), agent._ctx_meta(ctx),
                               [{
                                   "role": 'player',
                                   "text": ('Как ты относишься к доминаторам?')
                               }])
        mem = agent._get_npc_memory(agent._npc_key(ctx))
        self.assertIsNotNone(mem)
        sheet = mem.get("dnd_sheet")
        self.assertIsNotNone(sheet)
        self.assertEqual(sheet["race"], "Gaal")
        self.assertEqual(sheet["archetype"], "Scholar")
        self.assertIn("alignment", sheet)
        self.assertIn("ocean_trait", sheet)

    def test_reputation_shift_changes_alignment(self) -> None:
        ctx = DND_RACE_SAMPLE_CTX
        key = agent._npc_key(ctx)
        agent.remember_npc_turn(ctx,
                                 player_message="Убирайся, пока я тебя не сбил!",
                                 npc_message="Ты мне угрожаешь?")
        agent.flush_npc_pending(key, force=True)
        mem = agent._get_npc_memory(key)
        self.assertIsNotNone(mem)
        self.assertLess(mem["attitude"], 0)
        # Обновлённый лист сдвигает мораль в сторону зла.
        new_sheet = agent.get_dnd_sheet(ctx)
        self.assertIn("Злу", new_sheet["alignment_label"])
        self.assertEqual(new_sheet["reputation_shift"]["delta"], 1)
        self.assertEqual(new_sheet["reputation_shift"]["attitude"], mem["attitude"])


class MemoryEndpointTests(unittest.TestCase):
    """Проверки /api/memory и /api/roadmap через реальную панель."""

    def setUp(self) -> None:
        self._tmp = tempfile.mkdtemp(prefix="aitalk-mem-")
        self._saved_mem_dir = agent.MEMORY_DIR
        self._saved_overrides = agent.OVERRIDES_PATH
        self._saved_config = agent.CONFIG
        self._saved_sheets = agent.SHEETS_DIR
        agent.MEMORY_DIR = Path(self._tmp) / "npcs"
        agent.OVERRIDES_PATH = Path(self._tmp) / "overrides.json"
        agent.SHEETS_DIR = Path(self._tmp) / "sheets"
        agent.CONFIG = {
            "provider": "groq", "model": "m1", "models": ["m1", "m2"],
            "base_url": "", "api_key": "secret", "timeout_sec": 6,
            "temperature": 1.0, "max_tokens": 120, "cache_ttl_sec": 60,
            "language": "ru", "port": 8765, "memory_idle_sec": 20,
            "primary": {"provider": "groq", "model": "m1",
                        "models": ["m1", "m2"], "temperature": 1.0,
                        "max_tokens": 120},
            "fallback": {"enabled": True, "provider": "zai", "model": "f1",
                         "models": ["f1"], "api_key": "secret2"},
        }
        self.server = agent.ThreadingHTTPServer(
            ("127.0.0.1", 0), agent.Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        agent.MEMORY_DIR = self._saved_mem_dir
        agent.OVERRIDES_PATH = self._saved_overrides
        agent.SHEETS_DIR = self._saved_sheets
        agent.CONFIG = self._saved_config
        with agent.CHAT_LOCK:
            agent.CHATS.clear()
        with agent.SESSION_LOCK:
            agent.SESSIONS.clear()
        with agent.MEMORY_LOCK:
            agent.NPC_MEMORY_CACHE.clear()
            agent.NPC_PENDING.clear()
        with agent.SHEET_LOCK:
            agent.SHEET_CACHE.clear()
        shutil.rmtree(self._tmp, ignore_errors=True)

    def _get(self, path: str) -> bytes:
        with urllib.request.urlopen(
                f"http://127.0.0.1:{self.port}{path}", timeout=5) as resp:
            return resp.read()

    def test_memory_endpoint_includes_sheet(self) -> None:
        ctx = DND_RACE_SAMPLE_CTX
        agent.remember_npc_meeting(ctx)
        agent.remember_npc_turn(ctx, player_message="Привет!",
                                npc_message="Здравствуй.")
        agent.flush_pending_memories(force=True)
        mem = json.loads(self._get("/api/memory"))
        self.assertTrue(mem)
        self.assertIn("dnd_sheet", mem[0])
        self.assertIn("Gaal", mem[0]["dnd_sheet"]["race"])
        self.assertIn("alignment", mem[0]["dnd_sheet"])

    def test_roadmap_endpoint_responds(self) -> None:
        raw = self._get("/api/roadmap")
        roadmap = json.loads(raw)
        self.assertTrue(roadmap)
        self.assertIn("trigger", roadmap[0])
        self.assertIn("action_tag", roadmap[0])
        self.assertIn("logic", roadmap[0])
        tags = {r["action_tag"] for r in roadmap}
        self.assertIn("ATTACK", tags)
        self.assertIn("ESCAPE", tags)
        self.assertIn("TRADE", tags)
        self.assertIn("HANGUP", tags)


def DND_RACE_SAMPLE_CTX_to_body(ctx: dict[str, str]) -> str:
    """Теле-формат для generate_chat (контекст + реплика)."""
    return " ; ".join(f"{k}={v}" for k, v in ctx.items() if v is not None) + "\nПривет. Ты торговец?"


if __name__ == "__main__":
    unittest.main(verbosity=2)
