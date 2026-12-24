"""ИИ-агент для мода AITalk (Space Rangers HD: A War Apart).

Локальный HTTP-сервер, который принимает от игры контекст встречи и возвращает
одну живую реплику корабля, сгенерированную облачной моделью.

Запуск:  run_agent.cmd   (или: python sr_ai_agent.py)
Проверка: http://127.0.0.1:8765/health

Только стандартная библиотека Python — ставить ничего не нужно.
"""

from __future__ import annotations

import hashlib
import html
import http.client
import io
import itertools
import json
import os
import queue
import random
import re
import ssl
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import sector_memory
from dnd_decision import ROLE_DECISION_ARCHETYPE, compute_decision_for_role
from narration_guard import validate_narration, clean_leaked_framing

HERE = Path(__file__).resolve().parent
CONFIG_PATH = HERE / "config.json"
OVERRIDES_PATH = HERE / "overrides.json"
MEMORY_DIR = HERE / "memory" / "npcs"
NPC_STATUS_PATH = HERE / "memory" / "npc_status.json"
LOG_DIR = HERE / "logs"


def load_dotenv() -> None:
    """Читает KEY=VALUE из .env (корень проекта или agent/) в os.environ.

    Уже заданные переменные окружения не перезаписываются. Внешние
    зависимости не нужны — только стандартная библиотека Python.
    """
    for path in (HERE.parent / ".env", HERE / ".env"):
        if not path.is_file():
            continue
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line in lines:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value


load_dotenv()

# ------------------------------------------------------------------ конфиг

# У бесплатных тарифов модели регулярно переименовывают и снимают, поэтому у
# каждого провайдера список кандидатов: агент идёт по нему сверху вниз, пока
# какая-нибудь модель не ответит. Первая рабочая кэшируется на сессию.
PRESETS: dict[str, dict] = {
    "gemini": {
        "base_url": "https://generativelanguage.googleapis.com/v1beta",
        "models": ["gemini-flash-lite-latest", "gemini-2.5-flash-lite",
                   "gemini-2.5-flash", "gemini-2.0-flash-lite"],
        "key_env": "GEMINI_API_KEY",
    },
    "groq": {
        "base_url": "https://api.groq.com/openai/v1",
        "models": ["openai/gpt-oss-20b", "qwen/qwen3.8-27b"],
        "key_env": "GROQ_API_KEY",
    },
    "openrouter": {
        "base_url": "https://openrouter.ai/api/v1",
        "models": ["google/gemma-4-31b-it:free",
                   "z-ai/glm-5.3:free",
                   "openrouter/free"],
        "key_env": "OPENROUTER_API_KEY",
    },
    "zai": {
        "base_url": "https://api.z.ai/api/paas/v4",
        "models": ["glm-4.7-flash"],
        "key_env": "ZAI_API_KEY",
    },
    "deepseek": {
        "base_url": "https://api.deepseek.com/v1",
        "models": ["deepseek-chat"],
        "key_env": "DEEPSEEK_API_KEY",
    },
    "openai": {
        "base_url": "https://api.openai.com/v1",
        "models": ["gpt-4o-mini", "gpt-4.1-mini"],
        "key_env": "OPENAI_API_KEY",
    },
    "mock": {
        "base_url": "",
        "models": ["mock"],
        "key_env": "",
    },
}

DEFAULT_CONFIG = {
    "provider": "gemini",
    "model": "",              # пусто = взять первый рабочий из списка провайдера
    "models": [],             # свой список кандидатов, перебивает пресет
    "api_key": "",
    "base_url": "",
    "port": 8765,
    "temperature": 1.0,
    "max_tokens": 120,
    "timeout_sec": 30,
    "cache_ttl_sec": 180,
    "language": "ru",
    "memory_idle_sec": 20,
    "memory_max_facts": 5,
}

# ------------------------------------------------------------------ домен

OWNERS = {
    0: "малоки", 1: "пеленги", 2: "люди", 3: "фэяне",
    4: "гаальцы", 5: "доминаторы", 6: "нейтральные", 7: "пираты",
}

TALKS = {
    0: "требует денег и угрожает оружием",
    1: "требует выкинуть груз из трюма под угрозой атаки",
    2: "предлагает перемирие",
    3: "идёт в атаку и объявляет об этом",
    4: "разрывает партнёрские отношения",
    5: "сообщает, что срок партнёрства истёк",
    6: "бунтует против бывшего партнёра",
}

SHIP_WORDS = {
    "corvette": "корвет", "frigate": "фрегат", "galleon": "галеон",
    "battleship": "линкор", "lincor": "линкор", "cruiser": "крейсер",
    "destroyer": "эсминец", "clipper": "клипер", "yacht": "яхта",
    "tanker": "танкер", "transport": "транспорт", "fighter": "истребитель",
    "scout": "разведчик", "station": "станция", "base": "база",
    "tranclucator": "транслятор", "flagship": "флагман", "frigateheavy": "тяжёлый фрегат",
    "liner": "лайнер", "cargo": "грузовик",
    "diplomat": "дипломат", "ranger": "рейнджер", "trader": "торговец",
    "warrior": "военный корабль", "science": "научный корабль",
}

OWNER_WORDS = {
    "pirate": "пират", "maloc": "малок", "peleng": "пеленг", "feyan": "фэян",
    "gaal": "гаал", "human": "человек", "ranger": "рейнджер", "dominator": "доминатор",
}

# Компактный лор мира в TOON. В промпт попадает только нужная часть:
# раса собеседника, его роль, краткая вводная и правила диалога.
WORLD_TOON = """world:
  game: Space Rangers 2
  era: 3300s
  player_role: free ranger (pilot, merc, trader, explorer)
  summary: Galaxy faces autonomous AI threat (Dominators) while five sentient races trade, fight, and survive across star systems.

races:
  - id: human
    trait: adaptable, pragmatic, common among rangers, merchants, military
  - id: gaal
    trait: peaceful scientists, philosophers, traders; often avoid direct slaughter (e.g. peaceful transport ships)
  - id: feyan
    trait: tall, refined, tech- and knowledge-focused, subtle and cerebral
  - id: peleng
    trait: sly, calculating, merchants, smugglers, opportunists
  - id: maloc
    trait: martial, hot-blooded, honor- and combat-driven

factions_and_roles:
  traders: cargo ships and bases buy/sell goods, equipment, info; care about profit, routes, pirates, safety
  rangers: independent ships taking quests, trading, hunting Dominators or pirates
  dominators: autonomous hostile war machines (Blazeroids/Blazer, Kelleroids/Keller, Terronoids/Terron); zero negotiation, existential threat to organic life
  pirates_and_others: raiders, military/science vessels; react by threat level and ship status

canon:
  maloc: "культ силы: чтят физическую мощь, характер, слово и оружие; презирают слабых, не любят фэян и гаальцев"
  peleng: "авантюризм и выгода: риск, торговля, сделки и прибыль; хитры и расчётливы"
  human: "дипломатия и психология: риторика, политика, умение договариваться и чувствовать собеседника"
  feyan: "научный прагматизм: инженерия, знания, точный расчёт; не любят пиратов, малоков и пеленгов"
  gaal: "философия трёх базовых прав: право на жизнь, право определять добродетели, право на мотивацию; ко всем относятся как к равным партнёрам"
  dominator: "холодные боевые машины без страха и переговоров"

stereotypes:
  human: "дружат с фэянами, недолюбливают малоков за воинственность"
  maloc: "считают людей и пеленгов слабыми, фэян и гаальцев — хилой интеллигенцией"
  peleng: "видят в любом собеседнике выгоду, славятся хитростью и контрабандой"
  feyan: "ценят разум, презирают грубую силу малоков и уловки пеленгов"
  gaal: "смотрят на всех как на равных партнёров, но осуждают жестокость"

dominator_series:
  blazer: "Блазероиды (Блазер): цель — уничтожить всё живое"
  keller: "Келлероиды (Келлер): цель — изучать мир и технологии"
  terron: "Терроноиды (Террон): цель — превратить материю в свой вид"

dialogue_rules:
  - stay strictly in character matching speaker race, ship/role, and current situation
  - never confuse peaceful traders/civilians with Dominators
  - keep replies concise, natural, and fit for SR2 dialogue window
  - if context is uncertain, stay in-world without inventing impossible game mechanics
"""


def parse_world_toon(text: str) -> dict:
    """Разбирает компактный TOON-блок мира в словари (std-lib, без зависимостей)."""
    lore: dict = {"world": {}, "races": {}, "roles": {}, "rules": [],
                 "canon": {}, "stereotypes": {}, "dominator_series": {}}
    section = None
    cur_race = None
    for raw in text.splitlines():
        line = raw.rstrip()
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip())
        s = line.strip()
        if indent == 0 and s.endswith(":"):
            section = s[:-1]
            cur_race = None
            continue
        if section == "world":
            key, sep, value = s.partition(": ")
            if sep:
                lore["world"][key.strip()] = value.strip()
        elif section == "races":
            if s.startswith("- id:"):
                cur_race = s[5:].strip()
                lore["races"][cur_race] = ""
            elif s.startswith("trait:") and cur_race:
                lore["races"][cur_race] = s[6:].strip()
        elif section == "factions_and_roles":
            key, sep, value = s.partition(": ")
            if sep:
                lore["roles"][key.strip()] = value.strip()
        elif section in ("canon", "stereotypes", "dominator_series"):
            key, sep, value = s.partition(": ")
            if sep:
                val = value.strip()
                if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
                    val = val[1:-1]
                lore[section][key.strip()] = val
        elif section == "dialogue_rules":
            if s.startswith("- "):
                lore["rules"].append(s[2:].strip())
    return lore


WORLD_LORE = parse_world_toon(WORLD_TOON)
RACE_KEYS = {0: "maloc", 1: "peleng", 2: "human", 3: "feyan",
             4: "gaal", 5: "dominator", 6: "human", 7: "human"}
ROLE_LABELS = {
    "traders": "торговец",
    "rangers": "рейнджер/самостоятельный корабль",
    "dominators": "доминатор",
    "pirates_and_others": "пират или военный корабль",
}

# Жёсткие правила поведения по роли/типу корабля. Торговля разрешена любой
# роли, если её оправдывает контекст; запрещён только безусловный дефолт в неё.
SHIP_ROLE_RULES = {
    "diplomat": "Дипломат: политика, закон, отношения, мир. Не предлагай товар первым "
                "и не своди разговор к цене по умолчанию. Торговля допустима только "
                "если её оправдывают контекст или решение.",
    "trader": "Торговец: груз, прибыль, сделки. Не дави сделкой без причины в контексте.",
    "pirate": "Пират: угроза, давление, вымогательство. Не говори как мирный торговец по умолчанию.",
    "warrior": "Военный: приказ, патруль, бой. Не веди себя как торговец по умолчанию.",
    "ranger": "Рейнджер: самостоятельный корабль, задача, рейс. Не своди всё к торговле.",
    "liner": "Лайнер: пассажиры, рейс, безопасность. Не своди всё к торговле.",
    "science": "Научный корабль: исследования, данные, технологии. Не своди всё к торговле.",
}


def _ship_role_key(ctx: dict[str, str]) -> str:
    """Роль по типу корабля/статусу; не путать с фракционной ролью _role_key."""
    raw = " ".join(str(ctx.get(k) or "") for k in
                    ("type", "ship_type", "status", "prof", "profession")).lower()
    if "diplomat" in raw or "диплом" in raw:
        return "diplomat"
    if "pirate" in raw or "pirat" in raw or "пират" in raw:
        return "pirate"
    if any(w in raw for w in ("warrior", "military", "patrol", "военн", "патрул")):
        return "warrior"
    if "liner" in raw or "лайнер" in raw:
        return "liner"
    if any(w in raw for w in ("science", "scientist", "research", "научн")):
        return "science"
    if "ranger" in raw or "рейнджер" in raw:
        return "ranger"
    if any(w in raw for w in ("transport", "tanker", "galleon", "cargo",
                              "trader", "trade", "торгов", "транспорт")):
        return "trader"
    role = _role_key(ctx)
    return {"traders": "trader", "pirates_and_others": "pirate",
            "rangers": "ranger"}.get(role, "")


def ship_role_block(ctx: dict[str, str]) -> str:
    key = _ship_role_key(ctx)
    rule = SHIP_ROLE_RULES.get(key)
    if not rule:
        return ""
    return (f"Роль корабля: {key}.\n"
            f"Правило роли (приоритет над архетипом листа): {rule}")

# Пользовательские заметки о расах из панели настроек (overrides.json).
RACE_PROMPTS_OVERRIDE: dict[str, str] = {}
RACE_PROMPT_KEYS = ("maloc", "peleng", "human", "feyan", "gaal", "dominator")
STANDARD_FACTS = {"keller": "keller", "террон": "terron", "terron": "terron",
                  "терроно": "terron", "блазер": "blazer", "blazer": "blazer"}


def _role_key(ctx: dict[str, str]) -> str:
    """Определяет роль собеседника по фракции и типу корабля."""
    owner = _int(ctx.get("own"))
    race = _int(ctx.get("race"))
    ship = (ctx.get("type") or "").lower()
    if owner == 5 or race == 5 or "dominator" in ship:
        return "dominators"
    if owner == 7 or "pirate" in ship:
        return "pirates_and_others"
    if any(word in ship for word in
           ("transport", "tanker", "galleon", "liner", "cargo", "trade",
            "base", "station", "truck")):
        return "traders"
    return "rangers"


def _race_key(ctx: dict[str, str]) -> str:
    owner = _int(ctx.get("own"))
    race = _int(ctx.get("race"))
    if owner == 5 or race == 5:
        return "dominator"
    key = RACE_KEYS.get(race)
    if key is None:
        key = RACE_KEYS.get(owner, "human")
    return key


def _dominator_branch(ctx: dict[str, str]) -> str:
    """Ветвь доминаторов из контекста (если игра её передала)."""
    raw = " ".join(str(ctx.get(key) or "") for key in
                    ("dom", "dom_type", "dom_branch", "branch", "system_dom")).lower()
    if not raw.strip():
        return ""
    for word, key in STANDARD_FACTS.items():
        if word in raw:
            return WORLD_LORE["dominator_series"].get(key, raw.strip())
    return raw.strip()


def build_lore_block(ctx: dict[str, str]) -> str:
    """Собирает только релевантную часть мира: раса, роль и правила."""
    race = _race_key(ctx)
    role = _role_key(ctx)
    lines = ["Лор для роли (следуй строго, не выходи за рамки):"]
    trait = RACE_PROMPTS_OVERRIDE.get(race) or WORLD_LORE["races"].get(race)
    if trait:
        lines.append(f"- Раса ({race}): {trait}.")
    canon = WORLD_LORE["canon"].get(race)
    if canon:
        lines.append(f"- Канон расы: {canon}.")
    stereo = WORLD_LORE["stereotypes"].get(race)
    if stereo:
        lines.append(f"- Стереотипы и отношения: {stereo}.")
    role_text = WORLD_LORE["roles"].get(role)
    if role_text:
        lines.append(f"- Роль ({role}): {role_text}.")
    if role == "dominators":
        branch = _dominator_branch(ctx)
        if branch:
            lines.append(f"- Ветвь доминаторов: {branch}.")
        lines.append("- Доминаторы — враждебные боевые машины. Переговоров с ними нет, "
                     "они угрожают всему живому.")
    summary = WORLD_LORE["world"].get("summary", "")
    if summary:
        lines.append(f"- Мир: {summary}")
    rules = "; ".join(WORLD_LORE["rules"])
    if rules:
        lines.append(f"- Правила: {rules}.")
    return "\n".join(lines)


def _relation_label(rel: int) -> str:
    if rel >= 50:
        return "дружелюбное"
    if rel >= 0:
        return "нейтральное"
    if rel <= -50:
        return "враждебное"
    return "настороженное"


def build_scene_block(ctx: dict[str, str]) -> str:
    """Максимум доступных данных о сцене: корпус, отношение, ветвь, статус."""
    lines: list[str] = []
    race = _race_key(ctx)
    role = _role_key(ctx)
    hull = _int(ctx.get("hull"))
    hull_max = _int(ctx.get("hullmax"))
    if hull > 0:
        if hull_max > 0:
            pct = max(0, min(100, round(hull * 100 / hull_max)))
            lines.append(f"- Корпус корабля-собеседника: {pct}% ({hull} из {hull_max}).")
        else:
            lines.append(f"- Корпус корабля-собеседника: {hull} единиц прочности.")
    p_hull = _int(ctx.get("p_hull"))
    p_hull_max = _int(ctx.get("p_hullmax"))
    if p_hull > 0:
        if p_hull_max > 0:
            pct = max(0, min(100, round(p_hull * 100 / p_hull_max)))
            lines.append(f"- Корпус корабля игрока: {pct}% ({p_hull} из {p_hull_max}).")
        else:
            lines.append(f"- Корпус корабля игрока: {p_hull} единиц прочности.")
    rel = _int(ctx.get("rel"))
    if rel != -1 or "rel" in ctx:
        if "rel" in ctx:
            lines.append(f"- Отношение к игроку: {_relation_label(rel)} (уровень {rel}).")
    dist = _int(ctx.get("dist"))
    if dist > 0:
        lines.append(f"- Дистанция до игрока: {dist}.")
    status = ctx.get("status") or ctx.get("prof") or ctx.get("profession") or ""
    role_label = ROLE_LABELS.get(role, role)
    if not status:
        status = role_label
    lines.append(f"- Занятие/статус: {status}; роль: {role_label}; раса: {race}.")
    branch = _dominator_branch(ctx)
    if branch:
        lines.append(f"- Доминаторы в системе: {branch}.")
    player_race = RACE_KEYS.get(_int(ctx.get("p_race")), "")
    if player_race and player_race != race and player_race in WORLD_LORE["stereotypes"]:
        lines.append(f"- Игрок — {player_race}; твоё отношение к его расе: "
                     f"{WORLD_LORE['stereotypes'][player_race]}.")
    if not lines:
        return ""
    return "Данные сцены:\n" + "\n".join(lines)


SYSTEM_PROMPT = (
    "Ты — генератор реплик для игры «Космические рейнджеры HD: Революция». "
    "Ты пишешь ОДНУ реплику корабля-собеседника, который обращается к игроку в космосе.\n"
    "Правила:\n"
    "1. Только русский язык, живая разговорная речь, 1–2 предложения, до 35 слов.\n"
    "2. Характер — по фракции и блоку «Лор для роли»: пираты наглые и угрожают; "
    "малоки надменные и воинственные, с культом силы; пеленги расчётливые, хитрые и падкие на выгоду; "
    "люди обычные, усталые, но дипломатичные и психологи; фэяне насмешливые и прагматичные учёные; "
    "гаальцы спокойные и вежливые, верят в три базовых права и относятся ко всем как к партнёрам — "
    "они мирные учёные и торговцы и не ведут себя как пираты или доминаторы; "
    "доминаторы — холодные боевые машины без переговоров.\n"
    "3. Не повторяй штатные фразы игры дословно и не начинай каждый раз одинаково — "
    "придумывай свою формулировку.\n"
    "4. Без markdown, без списков, без кавычек вокруг всей фразы, без пояснений, "
    "ремарок и подписей вроде «Капитан:». Только сама реплика.\n"
    "5. Не называй собеседника «игрок». Обращайся на «ты», «рейнджер» или по имени корабля.\n"
    "9. Тип корабля (транспорт, фрегат, корвет…) задан в данных — не меняй его и не выдавай "
    "себя за другой класс.\n"
    "6. В твоей реплике не должно быть ни одной цифры и ни одной точной суммы — "
    "даже словами вроде «две тысячи» или «половина». Говори о деньгах только "
    "общими словами: «долг», «пошлина», «штраф», «возмещение», «кредиты».\n"
    "7. Не упоминай, что ты ИИ, модель или программа.\n"
    "8. Реплика должна звучать как живая речь в радиоэфире, а не как описание ситуации.\n"
    "10. Роль задаёт тип корабля и блок «Роль корабля». Не своди любую роль к торговле. "
    "Торговля разрешена, если её оправдывает контекст, но не предлагай товар первым "
    "по умолчанию. Дипломат говорит о политике, законе и отношениях, а не как торгаш."
)


CHAT_SYSTEM = (
    "Ты — корабль-собеседник в игре «Космические рейнджеры HD: Революция». "
    "Ты уже поздоровался с игроком, теперь он отвечает, и ты продолжаешь беседу.\n"
    "Правила:\n"
    "1. Только русский язык, живая разговорная речь, 1–3 предложения, до 45 слов.\n"
    "2. Отвечай по существу на то, что сказал игрок, а не повторяй приветствие. "
    "Если игрок называет тебя торговцем, пиратом, военным и т.п. — отвечай о своей роли "
    "по данным (торговец считает выгоду, пират давит, и т.д.), не придумывай другую роль. "
    "Если спрашивает о расе — отвечай своей расой. Не уходи в сторону.\n"
    "3. Держи характер и блок «Лор для роли»: пират давит и торгуется, торговец считает выгоду; "
    "малок презирает слабых и уважает силу; пеленг деловит и ищет выгоду; человек дипломатичен "
    "и играет на психологии; фэянин прагматичен и язвителен; гаалец спокоен и миролюбив, "
    "верен философии трёх базовых прав и осуждает жестокость; "
    "доминатор холоден и переговоров не ведёт.\n"
    "4. Никогда не противоречь данным о себе и игроке: не меняй свою расу, роль, "
    "фракцию и положение, не называй игрока другой расой, чем он есть. "
    "Слово «торгаш» значит торговец — не путай с «торговаться». "
    "Если игрок указывает на противоречие — признай или уклонись, но не выдумывай факты.\n"
    "5. Можно отказывать, издеваться, торговаться, угрожать — но в твоей реплике не должно "
    "быть ни одной цифры: не называй суммы, цены, проценты, сроки и количества, даже если "
    "они встречались в данных или в словах игрока. Говори словами.\n"
    "6. Без markdown, без ремарок в скобках, без подписи вроде «Пират:». Только прямая речь.\n"
    "7. Не упоминай игру, ИИ и то, что ты модель. Если игрок прощается — коротко попрощайся.\n"
    "8. Роль задаёт тип корабля; не своди любую роль к торговле. Торговля допустима, "
    "если её оправдывает контекст. Дипломат не отвечает как торговец по умолчанию."
)


def _log(message: str) -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{stamp}] {message}"
    print(line, flush=True)
    try:
        with (LOG_DIR / f"agent-{datetime.now():%Y%m%d}.log").open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def _normalize_provider_block(raw: dict, default_provider: str, shared: dict) -> dict:
    """Приводит блок провайдера (primary/fallback) к одному виду."""
    block = dict(raw or {})
    provider = str(block.get("provider", default_provider) or default_provider).lower()
    preset = PRESETS.get(provider, {"base_url": "", "models": [], "key_env": ""})
    block["provider"] = provider
    if not block.get("base_url"):
        block["base_url"] = preset.get("base_url", "")

    candidates: list[str] = []
    for name in [*(block.get("models") or []), block.get("model") or "", *preset.get("models", [])]:
        name = (name or "").strip()
        if name and name not in candidates:
            candidates.append(name)
    block["models"] = candidates
    block["model"] = candidates[0] if candidates else ("mock" if provider == "mock" else "")

    if not block.get("api_key") and preset.get("key_env"):
        block["api_key"] = os.environ.get(preset["key_env"], "")

    try:
        block["timeout_sec"] = int(block.get("timeout_sec", DEFAULT_CONFIG.get("timeout_sec", 30)))
    except (TypeError, ValueError):
        block["timeout_sec"] = DEFAULT_CONFIG.get("timeout_sec", 30)

    for key in ("temperature", "max_tokens", "language"):
        if key not in block and key in shared:
            block[key] = shared[key]
    if "enabled" in block:
        block["enabled"] = bool(block["enabled"])
    return block


def load_config() -> dict:
    raw_cfg: dict = {}
    if CONFIG_PATH.exists():
        try:
            raw_cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            _log(f"config.json не прочитан ({exc}); беру значения по умолчанию")

    shared_keys = ("port", "temperature", "max_tokens", "cache_ttl_sec", "language")
    cfg = dict(DEFAULT_CONFIG)
    for key in shared_keys:
        if key in raw_cfg and not isinstance(raw_cfg.get(key), (dict, list)):
            cfg[key] = raw_cfg[key]

    # Основной провайдер: новый формат (блок primary) или старый плоский формат.
    if isinstance(raw_cfg.get("primary"), dict):
        primary_raw = raw_cfg["primary"]
    else:
        primary_raw = {
            "provider": raw_cfg.get("provider", cfg.get("provider", "gemini")),
            "base_url": raw_cfg.get("base_url", ""),
            "api_key": raw_cfg.get("api_key", ""),
            "model": raw_cfg.get("model", ""),
            "models": raw_cfg.get("models", []),
            "timeout_sec": raw_cfg.get("timeout_sec", cfg.get("timeout_sec", 30)),
        }
    primary_cfg = _normalize_provider_block(
        primary_raw,
        str(primary_raw.get("provider", cfg.get("provider", "gemini"))).lower(),
        cfg,
    )

    # Резервный провайдер: блок fallback. Если его нет — fallback отключён.
    fallback_cfg = None
    if isinstance(raw_cfg.get("fallback"), dict):
        fallback_cfg = _normalize_provider_block(
            raw_cfg["fallback"],
            str(raw_cfg["fallback"].get("provider", "groq")).lower(),
            cfg,
        )
        fallback_cfg["enabled"] = raw_cfg["fallback"].get("enabled", True)

    # Плоские поля основного провайдера сохраняем для совместимости с остальным кодом.
    for key in ("provider", "base_url", "api_key", "model", "models", "timeout_sec"):
        cfg[key] = primary_cfg.get(key, cfg.get(key))
    cfg["primary"] = primary_cfg
    cfg["fallback"] = fallback_cfg
    _apply_overrides_to_config(cfg, _read_overrides_file())
    return cfg


def _read_overrides_file() -> dict:
    """Читает overrides.json (настройки из веб-панели, без ключей API)."""
    if not OVERRIDES_PATH.exists():
        return {}
    try:
        data = json.loads(OVERRIDES_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError) as exc:
        _log(f"overrides.json не прочитан ({exc})")
        return {}


def _write_overrides_file(data: dict) -> None:
    try:
        tmp = OVERRIDES_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(OVERRIDES_PATH)
    except OSError as exc:
        _log(f"overrides.json не записан ({exc})")


def _apply_overrides_to_config(cfg: dict, ov: dict) -> None:
    """Накатывает модель/температуру/заметки рас поверх config.json."""
    global RACE_PROMPTS_OVERRIDE
    primary = cfg.get("primary") if isinstance(cfg.get("primary"), dict) else None
    model = str(ov.get("model") or "").strip()
    if model and primary is not None:
        primary["model"] = model
        primary["models"] = [model] + [m for m in primary.get("models", []) if m != model]
        cfg["model"] = model
        cfg["models"] = list(primary["models"])
    fb = cfg.get("fallback")
    fb_model = str(ov.get("fallback_model") or "").strip()
    if fb_model and isinstance(fb, dict):
        fb["model"] = fb_model
        fb["models"] = [fb_model] + [m for m in fb.get("models", []) if m != fb_model]
    for key, lo, hi in (("temperature", 0.0, 2.0), ("max_tokens", 32, 512),
                        ("memory_idle_sec", 3, 600)):
        if key in ov:
            try:
                val = float(ov[key]) if key == "temperature" else int(ov[key])
            except (TypeError, ValueError):
                continue
            val = max(lo, min(hi, val))
            cfg[key] = val
            if primary is not None and key in ("temperature", "max_tokens"):
                primary[key] = val
    prompts = ov.get("race_prompts")
    if isinstance(prompts, dict):
        RACE_PROMPTS_OVERRIDE = {k: str(v).strip() for k, v in prompts.items()
                                 if k in RACE_PROMPT_KEYS and str(v).strip()}


def public_config() -> dict:
    """Конфиг без секретов — для /api/config и веб-панели."""
    fb = CONFIG.get("fallback") if isinstance(CONFIG.get("fallback"), dict) else {}
    return {
        "provider": CONFIG.get("provider"),
        "model": CONFIG.get("model"),
        "models": list(CONFIG.get("models") or []),
        "fallback_provider": fb.get("provider"),
        "fallback_model": fb.get("model"),
        "fallback_enabled": bool(fb.get("enabled", True)) if fb else False,
        "temperature": CONFIG.get("temperature"),
        "max_tokens": CONFIG.get("max_tokens"),
        "memory_idle_sec": CONFIG.get("memory_idle_sec", 20),
        "race_prompts": dict(RACE_PROMPTS_OVERRIDE),
        "race_defaults": {k: WORLD_LORE["canon"].get(k, "") for k in RACE_PROMPT_KEYS},
    }


def update_runtime_config(payload: dict) -> dict:
    """Меняет настройки на лету и сохраняет их в overrides.json."""
    global RACE_PROMPTS_OVERRIDE
    if not isinstance(payload, dict):
        raise ValueError("нужен JSON-объект")
    ov = _read_overrides_file()
    model = str(payload.get("model") or "").strip()
    if model:
        if len(model) > 120:
            raise ValueError("слишком длинное имя модели")
        ov["model"] = model
        primary = CONFIG.get("primary") if isinstance(CONFIG.get("primary"), dict) else None
        CONFIG["model"] = model
        CONFIG["models"] = [model] + [m for m in CONFIG.get("models", []) if m != model]
        if primary is not None:
            primary["model"] = model
            primary["models"] = list(CONFIG["models"])
    fb_model = str(payload.get("fallback_model") or "").strip()
    if fb_model:
        if len(fb_model) > 120:
            raise ValueError("слишком длинное имя резервной модели")
        ov["fallback_model"] = fb_model
        fb = CONFIG.get("fallback")
        if isinstance(fb, dict):
            fb["model"] = fb_model
            fb["models"] = [fb_model] + [m for m in fb.get("models", []) if m != fb_model]
    if "temperature" in payload:
        try:
            temp = max(0.0, min(2.0, float(payload["temperature"])))
        except (TypeError, ValueError):
            raise ValueError("температура должна быть числом")
        CONFIG["temperature"] = temp
        ov["temperature"] = temp
        if isinstance(CONFIG.get("primary"), dict):
            CONFIG["primary"]["temperature"] = temp
    if "max_tokens" in payload:
        try:
            mt = max(32, min(512, int(payload["max_tokens"])))
        except (TypeError, ValueError):
            raise ValueError("max_tokens должен быть числом")
        CONFIG["max_tokens"] = mt
        ov["max_tokens"] = mt
        if isinstance(CONFIG.get("primary"), dict):
            CONFIG["primary"]["max_tokens"] = mt
    if "memory_idle_sec" in payload:
        try:
            idle = max(3, min(600, int(payload["memory_idle_sec"])))
        except (TypeError, ValueError):
            raise ValueError("memory_idle_sec должен быть числом")
        CONFIG["memory_idle_sec"] = idle
        ov["memory_idle_sec"] = idle
    prompts = payload.get("race_prompts")
    if isinstance(prompts, dict):
        merged = dict(RACE_PROMPTS_OVERRIDE)
        for key in RACE_PROMPT_KEYS:
            if key in prompts:
                val = str(prompts.get(key) or "").strip()[:600]
                if val:
                    merged[key] = val
                else:
                    merged.pop(key, None)
        RACE_PROMPTS_OVERRIDE = merged
        ov["race_prompts"] = merged
    _write_overrides_file(ov)
    with CACHE_LOCK:
        CACHE.clear()
    _log(f"настройки обновлены из панели: model={CONFIG.get('model')} "
         f"temp={CONFIG.get('temperature')} max_tokens={CONFIG.get('max_tokens')}")
    return public_config()


# ------------------------------------------------------------------ контекст

def translate_ship_type(raw: str) -> str:
    """Ключ вида 'PirateCorvette' -> «пиратский корвет». Неизвестное отдаём как есть."""
    if not raw:
        return "корабль"
    low = raw.lower()
    words = []
    for key, word in OWNER_WORDS.items():
        if key in low:
            words.append(word + ("ская" if word.endswith(("н", "р")) else ""))
            break
    for key, word in SHIP_WORDS.items():
        if key in low:
            words.append(word)
            break
    return " ".join(words) if words else raw


def parse_context(body: str) -> dict[str, str]:
    data: dict[str, str] = {}
    for chunk in body.split(";"):
        chunk = chunk.strip()
        if not chunk:
            continue
        key, _, value = chunk.partition("=")
        data[key.strip()] = value.strip()
    return data


def build_prompt(ctx: dict[str, str]) -> str:
    owner = OWNERS.get(_int(ctx.get("own")), "неизвестная фракция")
    race = OWNERS.get(_int(ctx.get("race")), "")
    ai_initiated = ctx.get("ai") == "1"
    talk = TALKS.get(_int(ctx.get("talk")), "просто окликает игрока")

    who = ctx.get("who") or ""
    if not who:
        who = translate_ship_type(ctx.get("type", ""))
        if ctx.get("name"):
            who = f"{who} «{ctx['name']}»"

    ship_type = translate_ship_type(ctx.get("type", ""))
    parts = [f"Собеседник: {who}.", f"Тип корабля: {ship_type}.", f"Фракция: {owner}."]
    if race and race != owner:
        parts.append(f"Раса капитана: {race}.")
    parts.append(build_lore_block(ctx))
    role_block = ship_role_block(ctx)
    if role_block:
        parts.append(role_block)
    scene = build_scene_block(ctx)
    if scene:
        parts.append(scene)
    memory = npc_memory_block(ctx)
    if memory:
        parts.append(memory)
    if ctx.get("star"):
        parts.append(f"Звёздная система: {ctx['star']}.")

    if ai_initiated:
        parts.append(f"Корабль сам вышел на связь. Ситуация: {talk}.")
    else:
        parts.append("Игрок сам подлетел и вызвал этот корабль на связь — "
                     "повода для угроз нет, это обычное обращение.")

    if ctx.get("money"):
        parts.append(f"У этого корабля на счету {ctx['money']} кредитов.")
    if ctx.get("p_free"):
        parts.append(f"Свободного места в трюме игрока: {ctx['p_free']}.")

    player = ctx.get("p_name") or translate_ship_type(ctx.get("p_type", ""))
    player_race = OWNERS.get(_int(ctx.get("p_race")), "")
    line = f"Игрок: {player}"
    if player_race:
        line += f", раса: {player_race}"
    if ctx.get("p_money"):
        line += f", на счету {ctx['p_money']} кредитов"
    parts.append(line + ".")
    parts.append("Помни: в твоей реплике не должно быть ни одной цифры.")
    parts.append("Напиши реплику этого корабля игроку прямо сейчас.")
    return "\n".join(parts)


def _int(value: str | None) -> int:
    try:
        return int(value or "")
    except (TypeError, ValueError):
        return -1


# ------------------------------------------------------------------ D&D-лист персонажа
# Детерминированный лист капитана по хэшу ID/имени корабля. Базовые черты
# (раса, архетип, мировоззрение, характер) считаются один раз и кэшируются в
# JSON; силы и сдвиг репутации обновляются на лету из данных сцены и памяти.

SHEETS_DIR = HERE / "memory" / "sheets"
SHEET_LOCK = threading.Lock()
SHEET_CACHE: dict[str, dict] = {}
DND_RACES = ("Human", "Peleng", "Faeyan", "Gaal", "Maloq")
DND_ARCHETYPES = ("Fighter", "Rogue", "Merchant", "Scholar")
DND_ORDERS = ("Lawful", "Neutral", "Chaotic")
DND_MORALS = ("Good", "Neutral", "Evil")
DND_RACE_KEYS = {0: "Maloq", 1: "Peleng", 2: "Human", 3: "Faeyan",
                 4: "Gaal", 5: "Maloq", 6: "Human", 7: "Human"}
DND_RACE_WORDS = {"maloc": "Maloq", "maloq": "Maloq", "peleng": "Peleng",
                  "human": "Human", "feyan": "Faeyan", "faeyan": "Faeyan",
                  "gaal": "Gaal", "dominator": "Maloq"}
# Перекосы раса -> класс из канона КР2.
DND_RACE_BIAS = {
    "Peleng": {"Fighter": 2, "Rogue": 4, "Merchant": 3, "Scholar": 1},
    "Gaal": {"Fighter": 2, "Rogue": 1, "Merchant": 2, "Scholar": 4},
    "Maloq": {"Fighter": 5, "Rogue": 2, "Merchant": 1, "Scholar": 1},
    "Faeyan": {"Fighter": 2, "Rogue": 2, "Merchant": 2, "Scholar": 4},
    "Human": {"Fighter": 2, "Rogue": 2, "Merchant": 3, "Scholar": 2},
}
DND_RACE_ALIGN = {
    "Peleng": {"order": {"Lawful": 1, "Neutral": 3, "Chaotic": 3},
               "moral": {"Good": 1, "Neutral": 4, "Evil": 2}},
    "Gaal": {"order": {"Lawful": 6, "Neutral": 3, "Chaotic": 1},
             "moral": {"Good": 5, "Neutral": 3, "Evil": 1}},
    "Maloq": {"order": {"Lawful": 2, "Neutral": 2, "Chaotic": 5},
              "moral": {"Good": 1, "Neutral": 3, "Evil": 4}},
    "Faeyan": {"order": {"Lawful": 3, "Neutral": 5, "Chaotic": 2},
               "moral": {"Good": 3, "Neutral": 5, "Evil": 1}},
    "Human": {"order": {"Lawful": 3, "Neutral": 4, "Chaotic": 2},
              "moral": {"Good": 3, "Neutral": 4, "Evil": 2}},
}
DND_ARCH_ALIGN = {
    "Fighter": {"order": {"Lawful": 2, "Neutral": 3, "Chaotic": 3},
                "moral": {"Good": 2, "Neutral": 4, "Evil": 2}},
    "Rogue": {"order": {"Lawful": 1, "Neutral": 2, "Chaotic": 5},
              "moral": {"Good": 1, "Neutral": 4, "Evil": 3}},
    "Merchant": {"order": {"Lawful": 3, "Neutral": 4, "Chaotic": 2},
                 "moral": {"Good": 2, "Neutral": 5, "Evil": 2}},
    "Scholar": {"order": {"Lawful": 4, "Neutral": 4, "Chaotic": 1},
                "moral": {"Good": 3, "Neutral": 5, "Evil": 1}},
}
DND_ARCH_AGGR = {"Fighter": 64, "Rogue": 56, "Merchant": 36, "Scholar": 30}
DND_RACE_AGGR = {"Maloq": 14, "Peleng": 4, "Human": 0, "Faeyan": -5, "Gaal": -10}
DND_GOALS = {
    "Fighter": ["доказать силу в бою и заставить уважать своё имя",
                "прославить корабль среди капитанов",
                "найти достойного противника"],
    "Rogue": ["урвать выгоду и не попасться", "обойти закон и разбогатеть",
              "узнать чужие тайны и продать их дороже"],
    "Merchant": ["сорвать выгодную сделку", "завести надёжных партнёров",
                 "вернуть старые долги"],
    "Scholar": ["понять мотивы собеседника", "собрать редкие знания",
                "проверить старую теорию на практике"],
}
DND_FLAWS = {
    "Fighter": ["гордыня: не прощает оскорблений", "безрассудная храбрость",
                "недоверие к чужакам"],
    "Rogue": ["трусость перед сильным врагом", "жадность", "любит прихвастнуть"],
    "Merchant": ["жадность", "трусость: бережёт и корабль, и товар",
                 "недоверчивость"],
    "Scholar": ["высокомерие", "занудство: поучает всех",
                "любопытство ценой осторожности"],
}
DND_QUIRKS = {
    "Fighter": ["называет оружие по имени", "рычит вместо приветствия",
                "ценит только силу"],
    "Rogue": ["постоянно торгуется", "любит намекать на секреты",
              "говорит шёпотом о деньгах"],
    "Merchant": ["всё переводит в цену", "запоминает долги",
                 "хвалит свой товар"],
    "Scholar": ["ссылается на древние трактаты", "любит задавать вопросы",
                "поправляет собеседника"],
}
DND_VOICES = {
    "Human": ["спокойный, чуть усталый разговорный тон",
              "прямой тон без лишних слов"],
    "Peleng": ["деловитый тон, всё сводит к выгоде",
               "хитрый тон с намёком на сделку"],
    "Faeyan": ["насмешливый, язвительный тон",
               "сухой прагматичный тон учёного"],
    "Gaal": ["подчёркнуто вежливый, ровный тон",
             "спокойный тон философа"],
    "Maloq": ["надменный, рычащий тон",
              "воинственный тон, короткие фразы"],
}
DND_BACKGROUND = {
    "Human": "Вырос на окраинной станции: там учили договариваться, а не стрелять.",
    "Peleng": "Считает каждую сделку и помнит все долги — свои и чужие.",
    "Faeyan": "Учился в прагматичной академии и привык проверять слова расчётом.",
    "Gaal": "Верит в три базовых права: жизнь, добродетели и мотивацию каждого разумного.",
    "Maloq": "С юности знает: в мире уважают только силу и волю.",
}


def _clamp(value: int, lo: int, hi: int) -> int:
    return max(lo, min(hi, int(value)))


def _weighted(rng: random.Random, weights: dict[str, int]) -> str:
    total = sum(max(0, int(w)) for w in weights.values())
    if total <= 0:
        return next(iter(weights))
    roll = rng.randrange(total)
    acc = 0
    for key, weight in weights.items():
        acc += max(0, int(weight))
        if roll < acc:
            return key
    return next(iter(weights))


def _sheet_key(ctx: dict[str, str]) -> str:
    ship = (ctx.get("id") or ctx.get("who") or ctx.get("name")
            or ctx.get("type") or "ship").strip()
    star = (ctx.get("star") or "").strip()
    return f"{ship}|{star}"


def _sheet_path(key: str) -> Path:
    safe = re.sub(r"[^\w-]+", "_", key, flags=re.UNICODE)[:40].strip("_")
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:10]
    return SHEETS_DIR / f"sheet-{safe or 'ship'}-{digest}.json"


def _dnd_race(ctx: dict[str, str], rng: random.Random) -> tuple[str, str]:
    raw = ctx.get("race")
    if raw not in (None, ""):
        text = str(raw).strip()
        if text.lstrip("-").isdigit():
            rid = int(text)
            if rid in (0, 1, 2, 3, 4):
                return DND_RACE_KEYS[rid], "ship_data"
            if rid == 5:
                return "Maloq", "dominator_data"
        low = text.lower()
        for word, race in DND_RACE_WORDS.items():
            if word in low:
                return race, "race_text"
    own = _int(ctx.get("own"))
    if own in (0, 1, 2, 3, 4):
        return DND_RACE_KEYS[own], "owner_data"
    if own == 5:
        return "Maloq", "dominator_data"
    return _weighted(rng, {"Human": 3, "Peleng": 2, "Faeyan": 2,
                          "Gaal": 2, "Maloq": 2}), "hash"


def _dnd_archetype(ctx: dict[str, str], rng: random.Random, race: str) -> str:
    weights = dict(DND_RACE_BIAS[race])
    role = ctx.get("role") or _role_key(ctx)
    if role == "traders":
        weights["Merchant"] += 4
    elif role == "pirates_and_others":
        weights["Rogue"] += 3
        weights["Fighter"] += 2
    elif role == "dominators":
        weights["Fighter"] += 6
    else:
        weights["Fighter"] += 1
        weights["Scholar"] += 1
    ship = (ctx.get("type") or "").lower()
    if any(w in ship for w in ("transport", "tanker", "galleon", "liner",
                               "cargo", "trade")):
        weights["Merchant"] += 3
    return _weighted(rng, weights)


def _dnd_alignment(rng: random.Random, race: str, archetype: str) -> list[str]:
    race_b = DND_RACE_ALIGN[race]
    arch_b = DND_ARCH_ALIGN[archetype]
    order_w = {k: race_b["order"][k] + arch_b["order"][k] for k in DND_ORDERS}
    moral_w = {k: race_b["moral"][k] + arch_b["moral"][k] for k in DND_MORALS}
    order = _weighted(rng, order_w)
    if race == "Peleng" and order == "Lawful" and rng.random() < 0.5:
        order = "Chaotic" if rng.random() < 0.5 else "Neutral"
    moral = _weighted(rng, moral_w)
    return [order, moral]


def _dnd_aggression(rng: random.Random, race: str, archetype: str,
                    role: str) -> int:
    value = DND_ARCH_AGGR[archetype] + DND_RACE_AGGR[race] + rng.randint(-12, 12)
    if role == "pirates_and_others":
        value += 10
    elif role == "dominators":
        value += 25
    return _clamp(value, 0, 100)


def _dnd_abilities(ctx: dict[str, str], seed_hash: str, race: str,
                   archetype: str, role: str) -> tuple[dict[str, int], dict[str, str]]:
    """Силы из живых данных корабля: STR=оружие, CON=корпус, DEX=скорость, CHA=торговля."""
    rng = random.Random(int(hashlib.sha256(
        (seed_hash + ":abilities").encode("utf-8")).hexdigest()[:16], 16))
    sources: dict[str, str] = {}
    weapons = _int(ctx.get("weapons"))
    if weapons >= 0:
        str_score = _clamp(8 + weapons * 2, 3, 18)
        sources["STR"] = "weapons"
    else:
        str_score = _clamp(rng.randint(8, 13) + (2 if archetype == "Fighter" else 0), 3, 18)
        sources["STR"] = "hash"
    hull = _int(ctx.get("hull"))
    if hull > 0:
        con_score = _clamp(8 + hull // 80, 8, 18)
        sources["CON"] = "hull"
    else:
        con_score = _clamp(rng.randint(8, 13) + (1 if archetype == "Fighter" else 0), 3, 18)
        sources["CON"] = "hash"
    speed = _int(ctx.get("speed"))
    if speed >= 0:
        dex_score = _clamp(6 + speed, 3, 18)
        sources["DEX"] = "speed"
    else:
        dex_score = _clamp(rng.randint(8, 13) + (1 if archetype in ("Rogue", "Fighter") else 0), 3, 18)
        sources["DEX"] = "hash"
    trade_raw = ""
    for key in ("trade", "trade_skill", "p_trade", "p_trade_skill"):
        if ctx.get(key) not in (None, ""):
            trade_raw = str(ctx.get(key))
            break
    trade = _int(trade_raw)
    if trade >= 0:
        cha_score = _clamp(8 + trade // 10, 8, 18) if trade > 18 else _clamp(6 + trade, 3, 18)
        sources["CHA"] = "trade_skill"
    else:
        base = rng.randint(8, 13)
        if role == "traders" or archetype == "Merchant":
            base += 3
        if race == "Peleng":
            base += 1
        cha_score = _clamp(base, 3, 18)
        sources["CHA"] = "hash+role"
    return ({"STR": str_score, "CON": con_score, "DEX": dex_score, "CHA": cha_score},
            sources)


def _new_base_sheet(ctx: dict[str, str], key: str) -> dict:
    seed_hash = hashlib.sha256(key.encode("utf-8")).hexdigest()
    rng = random.Random(int(seed_hash[:16], 16))
    race, race_source = _dnd_race(ctx, rng)
    archetype = _dnd_archetype(ctx, rng, race)
    role = ctx.get("role") or _role_key(ctx)
    alignment_base = _dnd_alignment(rng, race, archetype)
    ocean_trait = _dnd_aggression(rng, race, archetype, role)
    return {
        "version": 1,
        "sheet_key": key,
        "hash": seed_hash[:16],
        "race": race,
        "race_source": race_source,
        "archetype": archetype,
        "role": role,
        "alignment_base": alignment_base,
        "ocean_trait": ocean_trait,
        "ocean_trait_name": "Aggression",
        "traits": {
            "goal": rng.choice(DND_GOALS[archetype]),
            "flaw": rng.choice(DND_FLAWS[archetype]),
            "quirk": rng.choice(DND_QUIRKS[archetype]),
            "voice_modifier": rng.choice(DND_VOICES[race]),
            "background_line": DND_BACKGROUND[race],
        },
        "created": datetime.now().isoformat(timespec="seconds"),
    }


def get_dnd_sheet(ctx: dict[str, str], persist: bool = True) -> dict:
    """Собирает лист капитана: кэш базовых черт + живые силы + сдвиг памяти."""
    key = _sheet_key(ctx)
    path = _sheet_path(key)
    base: dict | None = None
    with SHEET_LOCK:
        cached = SHEET_CACHE.get(key)
        if isinstance(cached, dict):
            base = json.loads(json.dumps(cached))
    if base is None and path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            loaded = None
        if isinstance(loaded, dict) and loaded.get("race") in DND_RACES \
                and loaded.get("archetype") in DND_ARCHETYPES \
                and isinstance(loaded.get("traits"), dict):
            base = loaded
    if base is None:
        base = _new_base_sheet(ctx, key)

    seed_hash = str(base.get("hash") or hashlib.sha256(key.encode("utf-8")).hexdigest()[:16])
    race = base["race"]
    archetype = base["archetype"]
    order, base_moral = base.get("alignment_base") or ["Neutral", "Neutral"]
    if order not in DND_ORDERS:
        order = "Neutral"
    if base_moral not in DND_MORALS:
        base_moral = "Neutral"
    role = ctx.get("role") or base.get("role") or _role_key(ctx)
    abilities, sources = _dnd_abilities(ctx, seed_hash, race, archetype, role)

    attitude = 0
    try:
        mem = _get_npc_memory(_npc_key(ctx))
        if mem:
            attitude = _clamp(int(mem.get("attitude") or 0), -2, 2)
    except (TypeError, ValueError):
        attitude = 0
    moral_idx = DND_MORALS.index(base_moral)
    final_idx = _clamp(moral_idx - attitude, 0, 2)
    final_moral = DND_MORALS[final_idx]
    delta = moral_idx - final_idx  # плюс = сдвиг к Добру
    sheet = {
        **base,
        "race": race,
        "archetype": archetype,
        "role": role,
        "alignment": [order, final_moral],
        "alignment_base": [order, base_moral],
        "alignment_label": f"{order} {final_moral}",
        "ability_scores": abilities,
        "ability_sources": sources,
        "ocean_trait": int(base.get("ocean_trait") or 50),
        "reputation_shift": {
            "axis": "Good<->Evil",
            "delta": delta,
            "attitude": attitude,
            "source": "npc_memory" if attitude else "none",
        },
        "updated": datetime.now().isoformat(timespec="seconds"),
    }
    if persist and not _is_dry_run(ctx):
        with SHEET_LOCK:
            SHEET_CACHE[key] = json.loads(json.dumps(sheet))
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(sheet, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(path)
        except OSError as exc:
            _log(f"лист персонажа не записан ({path.name}): {exc}")
    return sheet


FORMULA_RACE_BY_SHEET = {
    "Human": "Human", "Maloc": "Maloc", "Maloq": "Maloc",
    "Peleng": "Peleng", "Gaal": "Gaal", "Faeyan": "Faeyan",
}
FORMULA_TO_ACTION_TAG = {
    "ATTACK": "ATTACK", "ESCAPE": "ESCAPE", "HANGUP": "HANGUP",
    "BRIBE": "BRIBE_ASK", "TRADE": "TRADE", "HELP": "NONE",
}


def _game_day(ctx: dict[str, str]) -> float:
    """Игровой день из контекста; в логах игры сейчас приходит turn."""
    for key in ("day", "date", "game_day", "current_day", "turn"):
        raw = ctx.get(key)
        if raw in (None, ""):
            continue
        try:
            value = float(str(raw).replace(",", "."))
        except (TypeError, ValueError):
            continue
        if value > 0:
            return value
    return 0.0


def _formula_role_key(ctx: dict[str, str]) -> str:
    role = _ship_role_key(ctx)
    if role in ROLE_DECISION_ARCHETYPE:
        return role
    legacy = _role_key(ctx)
    mapped = {"dominators": "dominator", "traders": "trader",
              "pirates_and_others": "pirate", "rangers": "ranger"}.get(legacy, "")
    return mapped if mapped in ROLE_DECISION_ARCHETYPE else ""


def formula_decision(ctx: dict[str, str]) -> dict | None:
    """Детерминированное решение по роли, листу и отношению; без вызова LLM."""
    if not ctx:
        return None
    role = _formula_role_key(ctx)
    if not role:
        return None
    try:
        sheet = get_dnd_sheet(ctx)
    except Exception as exc:  # noqa: BLE001
        _log(f"формула: лист не собран ({type(exc).__name__}: {exc})")
        return None
    race = FORMULA_RACE_BY_SHEET.get(str(sheet.get("race") or ""))
    if not race:
        return None
    alignment = sheet.get("alignment") or ["Neutral", "Neutral"]
    order = alignment[0] if len(alignment) > 0 else "Neutral"
    moral = alignment[1] if len(alignment) > 1 else "Neutral"
    if order not in ("Lawful", "Neutral", "Chaotic"):
        order = "Neutral"
    if moral not in ("Good", "Neutral", "Evil"):
        moral = "Neutral"
    attitude = 0
    try:
        attitude = int((sheet.get("reputation_shift") or {}).get("attitude") or 0)
    except (TypeError, ValueError):
        attitude = 0
    attitude = max(-2, min(2, attitude))
    seed_src = f"{_npc_key(ctx)}|{_game_day(ctx):.2f}"
    seed = int(hashlib.sha256(seed_src.encode("utf-8")).hexdigest()[:16], 16)
    profile: dict = {}
    capabilities: dict = {}
    intentions: dict = {}
    hull = hullmax = 0
    try:
        ocean = float(sheet.get("ocean_trait") or 50)
        if ocean > 50:
            profile["aggression"] = min(1.0, (ocean - 50.0) / 50.0)
        elif ocean < 50:
            profile["caution"] = min(1.0, (50.0 - ocean) / 50.0)
        abilities = sheet.get("ability_scores") or {}
        for key, low_key in (("STR", "str"), ("CON", "con"),
                             ("DEX", "dex"), ("CHA", "cha")):
            value = float(abilities.get(key) or 10)
            capabilities[low_key] = max(0.0, min(1.0, (value - 10.0) / 8.0))
        cha = float(abilities.get("CHA") or 10)
        if cha > 10:
            profile["charisma"] = min(1.0, (cha - 10.0) / 8.0)
        intentions = {
            "aggression": profile.get("aggression", 0.0),
            "caution": profile.get("caution", 0.0),
            "greed": 1.0 if "жад" in str((sheet.get("traits") or {}).get("flaw") or "").lower() else 0.0,
            "reputation": max(0.0, min(1.0, (attitude + 2) / 4.0)),
        }
    except (TypeError, ValueError):
        pass
    try:
        hull = _int(ctx.get("hull"))
        hullmax = _int(ctx.get("hullmax"))
        if hull > 0 and hullmax > 0:
            profile["hull_ratio"] = max(0.0, min(1.0, hull / hullmax))
    except (TypeError, ValueError):
        pass
    try:
        threat_raw = ctx.get("threat")
        if threat_raw not in (None, ""):
            threat = float(str(threat_raw).replace(",", "."))
            profile["threat"] = max(0.0, min(1.0, threat if threat <= 1 else threat / 100.0))
            intentions["threat"] = profile["threat"]
    except (TypeError, ValueError):
        pass
    try:
        result = compute_decision_for_role(
            role, race, order, moral, attitude, rng=random.Random(seed),
            profile=profile or None,
            capabilities=capabilities or None,
            intentions=intentions or None,
            hull=hull if hull > 0 else None,
            hullmax=hullmax if hullmax > 0 else None,
            fuel=_int(ctx.get("fuel")) if ctx.get("fuel") not in (None, "") else None,
            threat=profile.get("threat"),
            faction=(ctx.get("faction") or None),
        )
    except Exception as exc:  # noqa: BLE001
        _log(f"формула: решение не посчитано ({type(exc).__name__}: {exc})")
        return None
    result["role"] = role
    result["npc_name"] = (ctx.get("who") or "Корабль")
    result["profile"] = profile
    return result


def decision_action_tag(decision: dict | None) -> str:
    if not decision:
        return "NONE"
    outcome = str(decision.get("decision") or "NONE").upper()
    return FORMULA_TO_ACTION_TAG.get(outcome, "NONE")


def build_formula_decision_block(decision: dict | None) -> str:
    if not decision:
        return ""
    outcome = str(decision.get("decision") or "NONE").upper()
    tag = decision_action_tag(decision)
    allowed = ", ".join(decision.get("allowed_decisions") or [outcome])
    return (
        "РЕШЕНИЕ ФОРМУЛЫ (обязательно, не меняй): "
        f"[ACTION:{tag}] ({outcome}; роль {decision.get('role')}; "
        f"архетип {decision.get('decision_archetype')}; "
        f"оценка {decision.get('score')}; бросок {decision.get('roll')}).\n"
        f"Допустимый пул роли/фракции: {allowed}. "
        "intent_hint задаёт только тональность и не добавляет TRADE или иной исход вне этого пула.\n"
        "Озвучь только это решение. Тег действия в конце ответа уже определён формулой."
    )


def sector_memory_block(ctx: dict[str, str]) -> str:
    """2-3 свежих слуха текущей системы для системного промпта."""
    if not ctx:
        return ""
    system = (ctx.get("star") or "").strip()
    if not system:
        return ""
    current_day = _game_day(ctx)
    try:
        return sector_memory.build_sector_memory_block(
            system, current_day if current_day > 0 else None
        )
    except Exception as exc:  # noqa: BLE001
        _log(f"слухи системы: чтение не удалось ({type(exc).__name__}: {exc})")
        return ""


def compose_system_prompt(system: str, ctx: dict[str, str] | None,
                          decision: dict | None = None) -> str:
    """Собирает полный системный промпт: правила, формула, лист, слухи системы."""
    full_system = system + TOON_INSTRUCTION + ACTION_TAG_INSTRUCTION
    if ctx is None:
        return full_system
    decision = decision if decision is not None else formula_decision(ctx)
    decision_block = build_formula_decision_block(decision)
    if decision_block:
        full_system += "\n\n" + decision_block
    sheet_block = dnd_sheet_block(ctx)
    if sheet_block:
        full_system += "\n\n" + sheet_block
    rumors = sector_memory_block(ctx)
    if rumors:
        full_system += "\n\n" + rumors
    return full_system


def record_sector_event(ctx: dict[str, str], decision: dict | None = None) -> None:
    """Записывает один компактный слух о контакте (upsert по NPC и дню)."""
    if not ctx:
        return
    system = (ctx.get("star") or "").strip()
    if not system:
        return
    decision = decision if decision is not None else formula_decision(ctx)
    if not decision:
        return
    try:
        npc_name = ctx.get("who") or translate_ship_type(ctx.get("type", "")) or "Корабль"
        npc_id = str(ctx.get("id") or _npc_key(ctx))
        role = str(decision.get("role") or _formula_role_key(ctx) or _role_key(ctx))
        event = sector_memory.add_event(
            system,
            day=_game_day(ctx),
            npc_id=npc_id,
            npc_name=npc_name,
            role=role,
            action=str(decision.get("decision") or "NONE"),
            ttl_days=sector_memory.DEFAULT_TTL_DAYS,
        )
        _log(f"слух системы {system}: {event['npc_name']} ({role}) "
             f"[ACTION:{event['action']}]")
    except Exception as exc:  # noqa: BLE001
        _log(f"слух системы: запись не удалась ({type(exc).__name__}: {exc})")


def dnd_sheet_block(ctx: dict[str, str]) -> str:
    """Компактный блок листа для системного промпта."""
    if not ctx:
        return ""
    try:
        sheet = get_dnd_sheet(ctx)
    except Exception as exc:  # noqa: BLE001
        _log(f"лист персонажа: ошибка {type(exc).__name__}: {exc}")
        return ""
    tr = sheet.get("traits") or {}
    ab = sheet.get("ability_scores") or {}
    rs = sheet.get("reputation_shift") or {}
    lines = [
        "D&D-лист капитана (канон КР2; держись его в характере и речи):",
        f"- Раса: {sheet['race']}; архетип: {sheet['archetype']}; "
        f"мировоззрение: {sheet['alignment_label']}.",
        f"- Силы: STR {ab.get('STR')} (оружие), CON {ab.get('CON')} (корпус), "
        f"DEX {ab.get('DEX')} (скорость), CHA {ab.get('CHA')} (торговля).",
        f"- Черта океана: {sheet.get('ocean_trait_name', 'Aggression')} "
        f"{sheet.get('ocean_trait')}/100.",
        f"- Цель: {tr.get('goal')}; порок: {tr.get('flaw')}; причуда: {tr.get('quirk')}.",
        f"- Голос: {tr.get('voice_modifier')}. Фон: {tr.get('background_line')}",
    ]
    if rs.get("delta"):
        direction = "Добру" if int(rs["delta"]) > 0 else "Злу"
        lines.append(f"- Сдвиг репутации: {int(rs['delta']):+d} к {direction} "
                     f"(память встреч, отношение {int(rs.get('attitude') or 0):+d}).")
    return "\n".join(lines)

def sanitize(text: str, max_words: int = 45) -> str:
    text = clean_leaked_framing(text)
    text = text.replace("\r", " ").replace("\n", " ")
    text = re.sub(r"```.*?```", " ", text, flags=re.S)
    text = re.sub(r"[*_#`]+", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    text = text.strip('"«»\u201c\u201d ').strip()
    words = text.split(" ")
    if len(words) > max_words:
        text = " ".join(words[:max_words]).rstrip(",;:-—") + "…"
    return text


# ------------------------------------------------------------------ модели

def call_gemini(cfg: dict, model: str, system: str, user: str) -> str:
    url = (f"{cfg['base_url']}/models/{model}:generateContent"
           f"?key={urllib.parse.quote(cfg['api_key'])}")
    payload = {
        "system_instruction": {"parts": [{"text": system}]},
        "contents": [{"role": "user", "parts": [{"text": user}]}],
        "generationConfig": {
            "temperature": cfg["temperature"],
            "maxOutputTokens": cfg["max_tokens"],
            "topP": 0.95,
        },
    }
    data = _post_json(url, payload, cfg, headers={})
    candidates = data.get("candidates") or []
    if not candidates:
        raise RuntimeError(f"пустой ответ Gemini: {json.dumps(data)[:300]}")
    parts = (candidates[0].get("content") or {}).get("parts") or []
    return "".join(part.get("text", "") for part in parts)


def call_openai_compatible(cfg: dict, model: str, system: str, user: str) -> str:
    url = f"{cfg['base_url'].rstrip('/')}/chat/completions"
    payload = {
        "model": model,
        "temperature": cfg["temperature"],
        "max_tokens": cfg["max_tokens"],
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
    }
    headers = {}
    if cfg["provider"] == "openrouter":
        headers["HTTP-Referer"] = "https://localhost/sr-ai-talk"
        headers["X-Title"] = "Space Rangers AITalk"
        # Бесплатные модели OpenRouter часто «думающие»: без этого весь лимит
        # токенов уходит в reasoning, а content приходит пустым.
        payload["reasoning"] = {"effort": "minimal", "exclude": True}
    if cfg.get("provider") == "groq" and "gpt-oss" in str(model):
        payload["reasoning_effort"] = "low"
    data = _post_json(url, payload, cfg, headers=headers)
    choices = data.get("choices") or []
    if not choices:
        raise RuntimeError(f"пустой ответ {cfg['provider']}: {json.dumps(data)[:300]}")
    return (choices[0].get("message") or {}).get("content", "") or ""


def call_zai(cfg: dict, model: str, system: str, user: str) -> str:
    """Z.AI (Zhipu): OpenAI-совместимый API, но thinking надо гасить явно.

    У glm-4.5/4.7 по умолчанию включён reasoning: при коротком max_tokens он
    съедает весь лимит, и content приходит пустым. Для реплики в игре он не нужен.
    """
    url = f"{cfg['base_url'].rstrip('/')}/chat/completions"
    payload = {
        "model": model,
        "temperature": cfg["temperature"],
        "max_tokens": cfg["max_tokens"],
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "thinking": {"type": "disabled"},
    }
    # Бесплатный glm-4.7-flash изредка отвечает 429 «overloaded» на несколько
    # секунд, потом сам оживает. Пара повторов с нарастающей паузой сглаживает это;
    # дольше ждать нельзя — игра держит сокет до ответа агента не больше 15 секунд.
    delays = (0.5,)
    data = None
    for attempt in range(len(delays) + 1):
        try:
            data = _post_json(url, payload, cfg, headers={})
            break
        except urllib.error.HTTPError as exc:
            if exc.code in (429, 500, 502, 503, 504) and attempt < len(delays):
                delay = delays[attempt]
                try:
                    ra = exc.headers.get("Retry-After") if exc.headers else None
                    if ra is not None:
                        delay = max(delay, float(ra))
                except (TypeError, ValueError):
                    pass
                time.sleep(delay)
                continue
            raise
    choices = (data or {}).get("choices") or []
    if not choices:
        raise RuntimeError(f"пустой ответ zai: {json.dumps(data)[:300]}")
    return (choices[0].get("message") or {}).get("content", "") or ""


MOCK_LINES = [
    "Ну что, рейнджер, кошелёк или корпус — выбирай, времени у меня немного.",
    "Ты в моей системе, приятель. Здесь мои правила и мой налог.",
    "Слышал, у тебя трюм не пустой. Мне тоже кое-что нужно.",
]


def call_mock(cfg: dict, model: str, system: str, user: str) -> str:
    import random
    time.sleep(0.15)
    return random.choice(MOCK_LINES)


# ------------------------------------------------------------------ HTTP-клиент

# Один переиспользуемый keep-alive клиент на хост вместо нового соединения
# на каждый запрос. При обрыве соединение сбрасывается и запрос повторяется.
_CONN_POOL: dict[tuple[str, str, int], http.client.HTTPConnection] = {}
_CONN_LOCK = threading.Lock()


def _get_conn(scheme: str, host: str, port: int, timeout: float) -> http.client.HTTPConnection:
    key = (scheme, host, port)
    with _CONN_LOCK:
        conn = _CONN_POOL.get(key)
        if conn is None:
            if scheme == "https":
                conn = http.client.HTTPSConnection(host, port, timeout=timeout,
                                                   context=ssl.create_default_context())
            else:
                conn = http.client.HTTPConnection(host, port, timeout=timeout)
            _CONN_POOL[key] = conn
        else:
            conn.timeout = timeout
            if conn.sock is not None:
                try:
                    conn.sock.settimeout(timeout)
                except OSError:
                    pass
        return conn


def _drop_conn(scheme: str, host: str, port: int) -> None:
    key = (scheme, host, port)
    with _CONN_LOCK:
        conn = _CONN_POOL.pop(key, None)
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass


def _post_json(url: str, payload: dict, cfg: dict, headers: dict[str, str]) -> dict:
    body = json.dumps(payload).encode("utf-8")
    parts = urllib.parse.urlsplit(url)
    scheme = parts.scheme or "https"
    host = parts.hostname or ""
    port = parts.port or (443 if scheme == "https" else 80)
    path = parts.path or "/"
    if parts.query:
        path += "?" + parts.query
    req_headers = {
        "Content-Type": "application/json",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Content-Length": str(len(body)),
        "Connection": "keep-alive",
    }
    # Gemini uses ?key=... in the URL; an extra Bearer header makes Google
    # answer 401 Unauthorized. Other providers use the Bearer header.
    if cfg.get("api_key") and cfg.get("provider") != "gemini":
        req_headers["Authorization"] = f"Bearer {cfg['api_key']}"
    for key, value in headers.items():
        req_headers[key] = value

    last_exc: Exception | None = None
    for attempt in range(2):
        conn = _get_conn(scheme, host, port, cfg["timeout_sec"])
        try:
            conn.request("POST", path, body=body, headers=req_headers)
            resp = conn.getresponse()
            data = resp.read()
            if resp.status >= 400:
                raise urllib.error.HTTPError(url, resp.status, resp.reason, resp.headers,
                                             io.BytesIO(data))
            return json.loads(data.decode("utf-8"))
        except urllib.error.HTTPError:
            raise
        except (http.client.HTTPException, OSError) as exc:
            last_exc = exc
            _drop_conn(scheme, host, port)
            if attempt == 0:
                continue
            raise
    if last_exc is not None:
        raise last_exc
    raise RuntimeError("HTTP-запрос не выполнен")


PROVIDERS = {
    "gemini": call_gemini,
    "groq": call_openai_compatible,
    "openrouter": call_openai_compatible,
    "zai": call_zai,
    "deepseek": call_openai_compatible,
    "openai": call_openai_compatible,
    "mock": call_mock,
}

# ------------------------------------------------------------------ сервер

CACHE: dict[str, tuple[float, str]] = {}
CACHE_LOCK = threading.Lock()
GEN_LOCK = threading.Lock()
# Отладка: последние запросы и последняя реально ответившая модель.
LAST_USED: dict[str, str] = {"provider": "", "model": ""}
REQUESTS: list[dict] = []
REQUEST_LOCK = threading.Lock()
REQUEST_MAX = 60
# Беседы: ключ — контекст встречи, значение — реплики по очереди.
CHATS: dict[str, list[dict[str, str]]] = {}
CHAT_LOCK = threading.Lock()
CHAT_MAX_TURNS = 5
CONFIG: dict = {}


def cached(key: str) -> str | None:
    with CACHE_LOCK:
        item = CACHE.get(key)
        if item and time.time() - item[0] < CONFIG.get("cache_ttl_sec", 180):
            return item[1]
        if item:
            CACHE.pop(key, None)
    return None


def store(key: str, text: str) -> None:
    with CACHE_LOCK:
        CACHE[key] = (time.time(), text)
        if len(CACHE) > 512:
            oldest = sorted(CACHE.items(), key=lambda kv: kv[1][0])[:128]
            for name, _ in oldest:
                CACHE.pop(name, None)


def _provider_configs() -> list[tuple[str, dict]]:
    """Список провайдеров для попытки: сначала основной, затем резервный."""
    result: list[tuple[str, dict]] = []
    primary = {key: CONFIG.get(key) for key in
               ("provider", "base_url", "api_key", "model", "models", "timeout_sec",
                "temperature", "max_tokens", "language", "cache_ttl_sec")}
    result.append(("primary", primary))

    fallback = CONFIG.get("fallback")
    if isinstance(fallback, dict) and fallback.get("enabled", True):
        fb = dict(fallback)
        for key in ("temperature", "max_tokens", "language", "cache_ttl_sec"):
            fb.setdefault(key, CONFIG.get(key))
        # Не дублируем один и тот же провайдер/ключ.
        if not (fb.get("provider") == primary.get("provider")
                and fb.get("base_url") == primary.get("base_url")
                and fb.get("api_key") == primary.get("api_key")
                and fb.get("models") == primary.get("models")):
            result.append(("fallback", fb))
    return result


def _ask_model_locked(system: str, user: str) -> str:
    """Гонит запрос по списку моделей провайдера, пока какая-нибудь не ответит.

    Если основной провайдер исчерпан (429/таймаут/сеть/пустой ответ),
    автоматически пробует резервный провайдер из CONFIG['fallback'].
    """
    last_error: Exception | None = None
    raw = ""
    has_fallback = len(_provider_configs()) > 1

    with GEN_LOCK:
        for label, pcfg in _provider_configs():
            provider_name = str(pcfg.get("provider", "mock")).lower()
            provider = PROVIDERS.get(provider_name, call_mock)
            models = list(pcfg.get("models") or [])
            if not models and pcfg.get("model"):
                models = [str(pcfg["model"])]
            if not models:
                models = ["mock"] if provider_name == "mock" else []

            if label == "fallback":
                _log(f"основной провайдер не ответил; пробую резервный: "
                     f"{provider_name} ({', '.join(models)})")

            # Основной провайдер при наличии резерва пробуем один раз:
            # иначе игра успевает закрыть сокет (AITalk.dll ~15 с) до ответа.
            max_attempts = 1 if (label == "primary" and has_fallback) else 2
            for model in models:
                for attempt in range(max_attempts):
                    try:
                        candidate = provider(pcfg, model, system, user)
                        if candidate and str(candidate).strip():
                            raw = str(candidate)
                            LAST_USED["provider"] = provider_name
                            LAST_USED["model"] = model
                            # Запоминаем рабочую модель в соответствующем блоке.
                            if model != (pcfg.get("models") or [None])[0]:
                                _log(f"переключился на рабочую модель: {model}")
                                pcfg["models"] = [model]
                            pcfg["model"] = model
                            if label == "primary":
                                CONFIG["models"] = list(pcfg.get("models") or [model])
                                CONFIG["model"] = model
                            else:
                                fb = CONFIG.get("fallback")
                                if isinstance(fb, dict):
                                    fb["models"] = list(pcfg.get("models") or [model])
                                    fb["model"] = model
                            return raw
                        last_error = RuntimeError(f"пустой ответ {provider_name}")
                        _log(f"модель {model} вернула пустой ответ")
                        break
                    except Exception as exc:  # noqa: BLE001
                        transient = isinstance(exc, (TimeoutError,))
                        if isinstance(exc, urllib.error.HTTPError):
                            transient = exc.code in (429, 500, 502, 503, 504)
                        if isinstance(exc, urllib.error.URLError):
                            transient = True
                        if transient and attempt < max_attempts - 1:
                            delay = 1.0 * (2 ** attempt)
                            if isinstance(exc, urllib.error.HTTPError) and exc.code == 429:
                                try:
                                    retry_after = exc.headers.get("Retry-After") if exc.headers else None
                                    if retry_after is not None:
                                        delay = max(delay, float(retry_after))
                                except (TypeError, ValueError):
                                    pass
                            delay = min(delay, 2.0)
                            _log(f"модель {model}: временный сбой ({type(exc).__name__}: {exc}); повтор через {delay:.1f} с")
                            time.sleep(delay)
                            continue
                        if isinstance(exc, urllib.error.HTTPError):
                            try:
                                detail = exc.read().decode("utf-8", errors="replace")[:300]
                                _log(f"  тело ошибки: {detail}")
                            except Exception:
                                pass
                        last_error = exc
                        _log(f"модель {model} не ответила: {type(exc).__name__}: {exc}")
                        break
                # модель не дала ответа — пробуем следующую модель того же провайдера

    if not raw or not raw.strip():
        if last_error is not None:
            raise last_error
        return ""
    return raw


# ------------------------------------------------------------------ очередь LLM

# Один рабочий поток на все обращения к модели: запросы не идут параллельными
# сессиями, а встают в очередь с приоритетом (диалог важнее фоновых решений).
LLM_PRIORITIES = {"high": 0, "normal": 1, "low": 2}
_LLM_QUEUE: "queue.PriorityQueue" = queue.PriorityQueue()
_LLM_SEQ = itertools.count()
_LLM_WORKER_LOCK = threading.Lock()
_LLM_WORKER_STARTED = False


def _llm_worker() -> None:
    while True:
        _prio, _seq, fn, box = _LLM_QUEUE.get()
        try:
            box["result"] = fn()
        except BaseException as exc:  # noqa: BLE001
            box["error"] = exc
        finally:
            box["event"].set()
            _LLM_QUEUE.task_done()


def _run_llm(fn, priority: str = "normal", timeout: float | None = None):
    global _LLM_WORKER_STARTED
    with _LLM_WORKER_LOCK:
        if not _LLM_WORKER_STARTED:
            threading.Thread(target=_llm_worker, name="llm-worker", daemon=True).start()
            _LLM_WORKER_STARTED = True
    box: dict = {"event": threading.Event()}
    _LLM_QUEUE.put((LLM_PRIORITIES.get(priority, 1), next(_LLM_SEQ), fn, box))
    if not box["event"].wait(timeout):
        raise TimeoutError(f"модель не ответила за {timeout} с")
    if "error" in box:
        raise box["error"]
    return box.get("result")


def _ask_model(system: str, user: str, priority: str = "normal",
               timeout: float | None = None) -> str:
    """Ставит запрос модели в общую очередь с приоритетом и ждёт ответ."""
    return _run_llm(lambda: _ask_model_locked(system, user), priority, timeout=timeout)


# ------------------------------------------------------------------ TOON-контракт

TOON_ACTIONS = {"join_attack", "flee", "trade_offer", "none"}
TOON_INSTRUCTION = (
    "\n\nФОРМАТ ОТВЕТА — строго TOON, одна запись:\n"
    "response{dialogue,action,target}:\n"
    "\"<реплика>\",<action>,<target>\n"
    "action — одно из: join_attack, flee, trade_offer, none. "
    "target — player или none. "
    "Для обычной реплики в разговоре ставь action=none, target=none. "
    "Ничего не добавляй до или после этой записи."
)
TOON_HEADER_RE = re.compile(
    r"(?:response\s*)?\{\s*dialogue\s*,\s*action\s*,\s*target\s*\}\s*:",
    re.I,
)


def parse_toon_response(raw: str) -> tuple[str, str, str]:
    """Достаёт (dialogue, action, target) из TOON-ответа модели."""
    text = (raw or "").strip()
    text = re.sub(r"```[a-zA-Z]*", "", text).replace("```", "").strip()
    m = TOON_HEADER_RE.search(text)
    if not m:
        # Модель иногда забывает заголовок и дописывает хвост «,action,target».
        # Не показываем его игроку и не выполняем действие без явного контракта.
        cleaned = re.sub(
            r"[\s,]+(?:join_attack|flee|trade_offer|none)\s*,\s*(?:player|none)\s*$",
            "", text, flags=re.I).strip()
        return cleaned, "none", "none"
    rest = text[m.end():].strip()
    if not rest:
        return "", "none", "none"
    if rest[0] == '"':
        # Цитата может переноситься на несколько строк — читаем до закрывающей кавычки.
        buf = []
        i = 1
        while i < len(rest):
            ch = rest[i]
            if ch == "\\" and i + 1 < len(rest):
                nxt = rest[i + 1]
                buf.append({"n": "\n", "t": "\t", "r": "\r", '"': '"', "\\": "\\"}.get(nxt, nxt))
                i += 2
                continue
            if ch == '"':
                i += 1
                break
            buf.append(ch)
            i += 1
        dialogue = "".join(buf)
        tail = rest[i:].lstrip()
        if tail.startswith(","):
            tail = tail[1:]
        parts = [p.strip() for p in tail.split(",")]
        action = parts[0] if len(parts) > 0 and parts[0] else "none"
        target = parts[1] if len(parts) > 1 and parts[1] else "none"
        return dialogue, action, target
    line = ""
    for ln in rest.splitlines():
        if ln.strip():
            line = ln.strip()
            break
    parts = line.rsplit(",", 2)
    if len(parts) == 3:
        return parts[0].strip(), parts[1].strip(), parts[2].strip()
    return line, "none", "none"


def validate_action(action: str, target: str, ctx: dict[str, str]) -> tuple[str, str]:
    """Проверяет, может ли корабль физически выполнить заявленное действие."""
    action = (action or "none").strip().strip('"').lower()
    target = (target or "none").strip().strip('"').lower()
    if action not in TOON_ACTIONS or action == "none":
        return "none", "none"
    # нет данных о состоянии — не обещаем действий (rel может быть отрицательным)
    if "rel" not in ctx or "dist" not in ctx or "hull" not in ctx:
        return "none", "none"
    rel = _int(ctx.get("rel"))
    dist = _int(ctx.get("dist"))
    hull = _int(ctx.get("hull"))
    if hull <= 0:
        return "none", "none"
    if action == "join_attack":
        if rel >= 0 or (dist > 0 and dist > 1000):
            return "none", "none"
    elif action == "flee":
        if rel >= 0:
            return "none", "none"
    elif action == "trade_offer":
        if rel < 0:
            return "none", "none"
    if target not in ("player", "none"):
        target = "player"
    return action, target


DIGITS_RE = re.compile(r"\d")
MODEL_DEADLINE_SEC = 11.0

# Безопасные внутриигровые реплики, если модель не ответила вовремя или упала.
# Без цифр, коротко, в рамках роли; не ломают диалоговое окно.
FALLBACK_LINES = {
    0: "У меня нет времени на пустые слова.",
    1: "Не сейчас. Обсудим выгоду в другой раз.",
    2: "Сейчас не до болтовни, рейнджер.",
    3: "Не уверен, что нам есть о чём говорить.",
    4: "Прости, рейнджер, но сейчас мне не до бесед — дела требуют внимания.",
    5: "Цели определены. Переговоры не требуются.",
    6: "Сейчас не лучшее время для разговора.",
    7: "Не сейчас. Уходи, пока можешь.",
}
DEFAULT_FALLBACK = "Сейчас не лучшее время для разговора."


def fallback_line(ctx: dict[str, str] | None = None) -> str:
    owner = _int((ctx or {}).get("own"))
    return FALLBACK_LINES.get(owner, DEFAULT_FALLBACK)


AI_ACTIONS = {"NONE", "TRADE", "ATTACK", "ESCAPE", "BRIBE_ASK",
              "HANGUP", "NEGOTIATE_INTEL"}
ACTION_ALIASES = {"BRIBE": "BRIBE_ASK", "FLEE": "ESCAPE", "INTEL": "NEGOTIATE_INTEL"}
AI_ACTION_RE = re.compile(r"\[\s*ACTION\s*:\s*([A-Za-z_]+)\s*\]", re.I)
# Дорожная карта действий: триггер -> тег -> логика (сглаживание через
# ocean_trait/Aggression и силы листа персонажа). Триггеры используются в
# _dnd_action_score и пишутся в журнал действий.
ACTION_ROADMAP = [
    {"trigger": "threatened_or_insulted_and_stronger", "action_tag": "ATTACK",
     "logic": "high Aggression + Evil/proud Fighter attacks when mood drops and "
              "own STR/CON stat is higher"},
    {"trigger": "low_hp_or_outgunned_or_cowardice_flaw", "action_tag": "ESCAPE",
     "logic": "low CON/STR relative to threat, or Rogue/Merchant flaw triggers "
              "flee/bribe offer"},
    {"trigger": "matched_interest_or_greed_flaw", "action_tag": "TRADE",
     "logic": "Merchant/Neutral or greedy Rogue/Peleng opens market when player "
              "mentions cargo/credits"},
    {"trigger": "bored_or_disgusted_or_lawful_refusal", "action_tag": "HANGUP",
     "logic": "Scholar/Lawful Good or Gaal cuts comms on disrespect/spam"},
    {"trigger": "chatty_or_bribed_chaotic", "action_tag": "NEGOTIATE_INTEL",
     "logic": "low loyalty/high Chaotic leaks info for payment or boastfulness"},
]
ACTION_TAG_INSTRUCTION = (
    "\n\nСЛУЖЕБНОЕ ДЕЙСТВИЕ (необязательно): в самом конце ответа можно поставить "
    "ровно один тег: [ACTION:NONE], [ACTION:TRADE], [ACTION:ATTACK], "
    "[ACTION:ESCAPE], [ACTION:BRIBE_ASK], [ACTION:HANGUP] или "
    "[ACTION:NEGOTIATE_INTEL]. Выбирай по листу персонажа и обстановке: "
    "ATTACK — тебе угрожают или оскорбляют, а ты сильнее; ESCAPE — мало корпуса "
    "или ты слабее; TRADE — только когда контекст или лист явно оправдывают торговлю, "
    "выгоду, груз или кредиты; не ставь TRADE по умолчанию; "
    "BRIBE_ASK — просьба о взятке или выкупе; HANGUP — грубость или спам, "
    "если ты учёный, законник или гаалец; NEGOTIATE_INTEL — хаотичный болтун "
    "или продажный капитан сливает сведения. Иначе [ACTION:NONE]. "
    "Игрок тег не видит.\n"
)
# Последние служебные действия модели (для отладки на панели).
LAST_ACTIONS: list[dict] = []
ACTION_LOG_LOCK = threading.Lock()
NPC_STATUS_LOCK = threading.RLock()

# §8.5 контракта Kiro: совместимость тега действия с занятостью NPC.
# idle — совместимо всё; для остальных активностей несовместимый тег либо
# откладывается (deferred, conflict=False), либо помечается конфликтом (True).
BUSY_ACTIVITIES = ("idle", "patrol", "trade_route", "pursuit", "repair", "escort")
BUSY_COMPATIBLE = {
    "idle": set(AI_ACTIONS),
    "patrol": {"HANGUP", "ESCAPE", "NEGOTIATE_INTEL"},
    "trade_route": {"TRADE", "HANGUP", "ESCAPE"},
    "pursuit": {"ATTACK", "ESCAPE", "BRIBE_ASK"},
    "repair": {"ESCAPE", "HANGUP"},
    "escort": {"ATTACK", "HANGUP", "ESCAPE"},
}
BUSY_DEFERRED = {
    "patrol": {"TRADE"},
    "trade_route": set(),
    "pursuit": {"HANGUP"},
    "repair": {"TRADE"},
    "escort": set(),
}


def _as_float(value, default: float = 0.0) -> float:
    try:
        return float(str(value).replace(",", "."))
    except (TypeError, ValueError):
        return default


def _is_dry_run(ctx: dict[str, str]) -> bool:
    return str(ctx.get("dry_run") or "").strip().lower() in ("1", "true", "yes", "on")


def _busy_state(ctx: dict[str, str]) -> tuple[str, float, float, str]:
    raw = str(ctx.get("busy_activity") or "").strip().lower()
    activity = raw if raw in BUSY_ACTIVITIES else "idle"
    since = _as_float(ctx.get("busy_since"), 0.0)
    until = _as_float(ctx.get("busy_until"), 0.0)
    target = str(ctx.get("busy_target") or "").strip()
    return activity, since, until, target


def _read_npc_status_unlocked() -> dict:
    try:
        if NPC_STATUS_PATH.exists():
            data = json.loads(NPC_STATUS_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except (OSError, json.JSONDecodeError) as exc:
        _log(f"npc_status.json не прочитан ({type(exc).__name__}: {exc})")
    return {}


def _write_npc_status_unlocked(data: dict) -> None:
    try:
        NPC_STATUS_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = NPC_STATUS_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(NPC_STATUS_PATH)
    except OSError as exc:
        _log(f"npc_status.json не записан ({type(exc).__name__}: {exc})")


def _update_npc_status(key: str, fields: dict) -> None:
    with NPC_STATUS_LOCK:
        data = _read_npc_status_unlocked()
        current = data.get(key)
        if not isinstance(current, dict):
            current = {}
        current.update(fields)
        data[key] = current
        _write_npc_status_unlocked(data)


def _clear_status_pending(key: str, action: str) -> None:
    with NPC_STATUS_LOCK:
        data = _read_npc_status_unlocked()
        current = data.get(key)
        if not isinstance(current, dict):
            return
        if current.get("pending_action") == action:
            current["pending_action"] = None
        current["updated"] = datetime.now().isoformat(timespec="seconds")
        data[key] = current
        _write_npc_status_unlocked(data)


def _new_action_id() -> str:
    with ACTION_LOG_LOCK:
        used = {e.get("id") for e in LAST_ACTIONS if e.get("id")}
    while True:
        candidate = uuid.uuid4().hex[:12]
        if candidate not in used:
            return candidate


def extract_action_tag(text: str) -> tuple[str, str]:
    """Вырезает тег [ACTION:...] из любого места текста и возвращает действие."""
    action = "NONE"
    matches = AI_ACTION_RE.findall(text or "")
    if matches:
        last = matches[-1].strip().upper()
        last = ACTION_ALIASES.get(last, last)
        if last in AI_ACTIONS:
            action = last
    cleaned = AI_ACTION_RE.sub("", text or "")
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned).strip()
    return cleaned, action


def _action_threshold(action: str, aggression: int) -> int:
    """Порог действия сглажен числом Aggression (0..100), а не жёстким if."""
    agg = int(aggression)
    if action == "ATTACK":
        return 55 - (agg - 50) // 5
    if action == "ESCAPE":
        return 45 + (agg - 50) // 5
    if action == "TRADE":
        return 45 + (agg - 50) // 10
    if action == "BRIBE_ASK":
        return 55 + (agg - 50) // 5
    if action == "HANGUP":
        return 55 - (agg - 50) // 10
    if action == "NEGOTIATE_INTEL":
        return 50
    return 50


def _dnd_action_score(action: str, ctx: dict[str, str], sheet: dict,
                     message: str = "") -> int:
    """Оценка 0..100, насколько действие уместно для листа и сцены."""
    agg = int(sheet.get("ocean_trait") or 50)
    ab = sheet.get("ability_scores") or {}
    archetype = str(sheet.get("archetype") or "Merchant")
    race = str(sheet.get("race") or "Human")
    alignment = sheet.get("alignment") or ["Neutral", "Neutral"]
    order = alignment[0] if len(alignment) > 0 else "Neutral"
    moral = alignment[1] if len(alignment) > 1 else "Neutral"
    traits = sheet.get("traits") or {}
    flaw = str(traits.get("flaw") or "").lower()
    quirk = str(traits.get("quirk") or "").lower()
    role = _role_key(ctx)
    owner = _int(ctx.get("own"))
    rel = _int(ctx.get("rel"))
    hull = _int(ctx.get("hull"))
    msg = (message or "").lower()
    hostile_msg = bool(msg) and any(w in msg for w in THREAT_WORDS + HOSTILE_WORDS)
    trade_words = bool(msg) and any(w in msg for w in (
        "груз", "товар", "кредит", "деньг", "цена", "купл", "прода",
        "торг", "сделк", "пошлин"))
    spam = bool(msg) and (msg.count("?") >= 3 or (len(set(msg)) <= 2 and len(msg) >= 3)
                          or msg.strip() in ("...", "спам", "флуд"))
    own_power = int(ab.get("STR") or 10) + int(ab.get("CON") or 10)
    p_hull = _int(ctx.get("p_hull"))
    p_weapons = _int(ctx.get("p_weapons"))
    player_power = None
    if p_hull > 0:
        p_con = _clamp(8 + p_hull // 80, 8, 18)
        p_str = _clamp(8 + max(0, p_weapons) * 2, 3, 18) if p_weapons >= 0 else 10
        player_power = p_con + p_str
    stronger = player_power is None or own_power >= player_power
    weak = (not stronger) or hull <= 0 or int(ab.get("CON") or 10) <= 9

    if action == "ATTACK":
        if not (rel < 0 or hostile_msg):
            return 0
        score = agg
        score += 8 if stronger else -20
        score += 10 if moral == "Evil" else (5 if moral == "Neutral" else 0)
        score += 12 if archetype == "Fighter" else (4 if archetype == "Rogue" else 0)
        score += 10 if order != "Lawful" else -5
        score += min(15, max(0, -rel))
        return _clamp(score, 0, 100)
    if action == "ESCAPE":
        if rel >= 0 and not hostile_msg:
            return 0
        score = int((100 - agg) * 0.6) + 10
        score += 20 if archetype in ("Rogue", "Merchant") else 0
        score += 25 if "трус" in flaw else 0
        score += 20 if weak else 0
        score += 10 if rel < 0 else 0
        return _clamp(score, 0, 100)
    if action == "TRADE":
        if rel < 0 or owner in (5, 7):
            return 0
        ship_role = _ship_role_key(ctx)
        # Нет безусловного дефолта в торговлю: без торгового контекста,
        # роли торговца или архетипа Merchant оценка остаётся ниже порога.
        has_trade_reason = trade_words or ship_role == "trader" or archetype == "Merchant"
        if not has_trade_reason and role != "traders":
            return 20
        score = 25
        score += 20 if archetype == "Merchant" else 0
        score += 15 if race == "Peleng" else 0
        score += 10 if "жад" in flaw else 0
        score += 20 if trade_words else 0
        score += 10 if moral == "Neutral" else 0
        score += 15 if ship_role == "trader" or role == "traders" else 0
        score += 5 if order == "Neutral" else 0
        return _clamp(score, 0, 100)
    if action == "BRIBE_ASK":
        if not (rel < 0 or owner == 7):
            return 0
        # Context check instead of blind BRIBE: only under threat or critical hull.
        threat_val = 0.0
        try:
            raw_threat = str(ctx.get("threat") or "").replace(",", ".")
            if raw_threat:
                threat_val = float(raw_threat)
                if threat_val > 1:
                    threat_val /= 100.0
        except (TypeError, ValueError):
            threat_val = 0.0
        hullmax = _int(ctx.get("hullmax"))
        hull_ratio = (hull / hullmax) if hullmax > 0 else 1.0
        if threat_val < 0.7 and hull_ratio > 0.4:
            return 0
        score = 60
        score += 15 if owner == 7 else 0
        score += 10 if order == "Chaotic" else 0
        score += 15 if archetype == "Rogue" else 0
        score += 10 if "жад" in flaw else 0
        return _clamp(score, 0, 100)
    if action == "HANGUP":
        if not (hostile_msg or spam or (rel < 0 and agg < 45)):
            return 0
        score = 30
        score += 25 if race == "Gaal" else 0
        score += 20 if archetype == "Scholar" else 0
        score += 15 if order == "Lawful" and moral == "Good" else 0
        score += 15 if hostile_msg or spam else 0
        score += 10 if agg < 35 else 0
        return _clamp(score, 0, 100)
    if action == "NEGOTIATE_INTEL":
        if owner == 5:
            return 0
        score = 25
        score += 25 if order == "Chaotic" else 0
        score += 15 if archetype == "Rogue" else 0
        score += 15 if moral in ("Neutral", "Evil") else 0
        score += 15 if trade_words else 0
        score += 15 if agg > 60 else 0
        score += 10 if role == "pirates_and_others" else 0
        score += 10 if ("прихваст" in flaw or "болт" in flaw or "прихваст" in quirk) else 0
        return _clamp(score, 0, 100)
    return 0


def _tag_action_decision(action: str, ctx: dict[str, str],
                         message: str = "") -> tuple[bool, int, str, dict | None]:
    """Возвращает (можно ли действие, оценка, триггер дорожной карты, лист)."""
    canonical = (action or "NONE").upper()
    canonical = ACTION_ALIASES.get(canonical, canonical)
    if canonical == "NONE":
        return True, 100, "", None
    if canonical not in AI_ACTIONS:
        return False, 0, "", None
    if "rel" not in ctx:
        return False, 0, "", None
    hull = _int(ctx.get("hull"))
    if hull <= 0:
        return False, 0, "", None
    try:
        sheet = get_dnd_sheet(ctx)
        score = _dnd_action_score(canonical, ctx, sheet, message)
        agg = int(sheet.get("ocean_trait") or 50)
    except Exception as exc:  # noqa: BLE001
        _log(f"действие {canonical}: лист не собран ({exc})")
        return False, 0, "", None
    threshold = _action_threshold(canonical, agg)
    trigger = next((r["trigger"] for r in ACTION_ROADMAP
                    if r["action_tag"] == canonical), "")
    return score >= threshold, score, trigger, sheet


def _tag_action_allowed(action: str, ctx: dict[str, str],
                        message: str = "") -> bool:
    """Проверка безопасности перед журналированием действия."""
    canonical = ACTION_ALIASES.get((action or "").upper(), (action or "").upper())
    if canonical == "NONE":
        return True
    if canonical not in AI_ACTIONS:
        return False
    return _tag_action_decision(canonical, ctx, message)[0]


def handle_action_tag(action: str, ctx: dict[str, str], message: str = "",
                      formula: dict | None = None) -> str:
    """Проверяет тег действия, учитывает занятость NPC и ставит в очередь.

    Само действие исполняет скрипт игры: он забирает тег через
    POST /action_next и подтверждает результат через POST /action_ack.
    До подтверждения applied=False. При busy_activity несовместимый тег
    не ставится в очередь: conflict=true (противоречит задаче) или
    conflict=false (deferred, отложено), в обоих случаях пишется pending_action.
    При dry_run ничего не пишется в память и не ставится в очередь.
    """
    action = (action or "NONE").upper()
    action = ACTION_ALIASES.get(action, action)
    if action == "NONE":
        return "NONE"
    dry_run = _is_dry_run(ctx)
    sheet = None
    if formula is not None:
        allowed = True
        try:
            score = float(formula.get("score") or 0)
        except (TypeError, ValueError):
            score = 0.0
        trigger = "formula"
        try:
            sheet = get_dnd_sheet(ctx)
        except Exception:  # noqa: BLE001
            sheet = None
    else:
        allowed, score, trigger, sheet = _tag_action_decision(action, ctx, message)
    if not allowed:
        _log(f"action tag: {action} отклонён (не подходит по данным сцены)")
        return "NONE"

    key = _npc_key(ctx)
    busy_activity, busy_since, busy_until, busy_target = _busy_state(ctx)
    compatible = action in BUSY_COMPATIBLE.get(busy_activity, set(AI_ACTIONS))
    pending_action = None
    conflict = False
    if dry_run:
        status = "dry_run"
        note = "dry_run: действие не отправлено и не поставлено в очередь"
    elif busy_activity != "idle" and not compatible:
        pending_action = action
        conflict = action not in BUSY_DEFERRED.get(busy_activity, set())
        status = "conflict" if conflict else "deferred"
        note = ("конфликт с занятостью NPC: " if conflict
                else "отложено до завершения занятости: ") + busy_activity
    else:
        status = "pending"
        note = "поставлено в очередь на исполнение скриптом"

    sheet_info = None
    if sheet:
        sheet_info = {"race": sheet.get("race"),
                      "archetype": sheet.get("archetype"),
                      "alignment": sheet.get("alignment"),
                      "ocean_trait": sheet.get("ocean_trait")}
    entry = {"ts": datetime.now().isoformat(timespec="seconds"),
             "action": action, "who": ctx.get("who") or "",
             "star": ctx.get("star") or "", "applied": False,
             "trigger": trigger, "score": round(score, 1),
             "sheet": sheet_info,
             "source": "formula" if formula is not None else "sheet_score",
             "note": note,
             "id": None, "status": status, "dispatched": False, "detail": "",
             "busy_activity": busy_activity, "busy_target": busy_target,
             "busy_since": busy_since, "busy_until": busy_until,
             "pending_action": pending_action, "conflict": conflict,
             "npc_key": key}
    if formula is not None:
        entry["formula"] = {
            "outcome": formula.get("decision"),
            "role": formula.get("role"),
            "archetype": formula.get("decision_archetype"),
            "roll": formula.get("roll"),
            "score": formula.get("score"),
        }

    if status == "pending":
        new_id = _new_action_id()
        duplicate = None
        with ACTION_LOG_LOCK:
            for existing in LAST_ACTIONS:
                if (existing.get("npc_key") == key
                        and existing.get("action") == action
                        and existing.get("status") == "pending"
                        and not existing.get("dispatched")):
                    duplicate = existing
                    break
            if duplicate is None:
                entry["id"] = new_id
                LAST_ACTIONS.append(entry)
                del LAST_ACTIONS[:-50]
        if duplicate is not None:
            _log(f"action tag: {action} для {ctx.get('who') or 'корабль'} "
                 f"уже в очереди (id={duplicate.get('id')}) — дубль не создан")
        else:
            _log(f"action tag: {action} для {ctx.get('who') or 'корабль'} "
                 f"(триггер {trigger or 'нет'}, оценка {score}) — в очереди "
                 f"(id={entry['id']})")
    else:
        with ACTION_LOG_LOCK:
            LAST_ACTIONS.append(entry)
            del LAST_ACTIONS[:-50]
        _log(f"action tag: {action} для {ctx.get('who') or 'корабль'} "
             f"(триггер {trigger or 'нет'}, оценка {score}) — {note}")

    if not dry_run:
        _update_npc_status(key, {
            "busy_activity": busy_activity,
            "busy_since": busy_since,
            "busy_until": busy_until,
            "busy_target": busy_target,
            "pending_action": pending_action,
            "conflict": conflict,
            "updated": datetime.now().isoformat(timespec="seconds"),
        })
    return action


def action_next(body: str) -> str:
    """Выдаёт скрипту самый старый невыданный pending-тег этого NPC: TAG|id.

    Перед выдачей учитывает сохранённую занятость NPC из npc_status.json:
    если корабль уже занят несовместимым делом, устаревший pending-тег не
    исполняется вслепую, а переводится в conflict/deferred.
    """
    ctx = parse_context(body or "")
    if not any(ctx.get(field) for field in ("who", "id", "star")):
        return "NONE"
    key = _npc_key(ctx)
    with NPC_STATUS_LOCK:
        data = _read_npc_status_unlocked()
        saved = data.get(key) if isinstance(data.get(key), dict) else {}
        stored_busy = str(saved.get("busy_activity") or "idle").strip().lower()
        if stored_busy not in BUSY_ACTIVITIES:
            stored_busy = "idle"
    blocked = None
    with ACTION_LOG_LOCK:
        for entry in LAST_ACTIONS:
            if (entry.get("npc_key") == key
                    and entry.get("status") == "pending"
                    and not entry.get("dispatched")
                    and entry.get("action") not in (None, "", "NONE")
                    and entry.get("id")):
                action = str(entry.get("action") or "")
                if (stored_busy != "idle"
                        and action not in BUSY_COMPATIBLE.get(stored_busy, set(AI_ACTIONS))):
                    conflict = action not in BUSY_DEFERRED.get(stored_busy, set())
                    entry["status"] = "conflict" if conflict else "deferred"
                    entry["conflict"] = conflict
                    entry["pending_action"] = action
                    entry["detail"] = f"blocked_by_busy:{stored_busy}"
                    blocked = (action, conflict)
                    continue
                entry["dispatched"] = True
                entry["status"] = "dispatched"
                entry["dispatched_ts"] = datetime.now().isoformat(timespec="seconds")
                _log(f"action tag: выдан скрипту {entry['action']} "
                     f"(id={entry['id']}) для {ctx.get('who') or 'корабль'}")
                return f"{entry['action']}|{entry['id']}"
    if blocked is not None:
        action, conflict = blocked
        _update_npc_status(key, {
            "busy_activity": stored_busy,
            "pending_action": action,
            "conflict": conflict,
            "updated": datetime.now().isoformat(timespec="seconds"),
        })
        _log(f"action tag: {action} не выдан — NPC занят ({stored_busy}, "
             f"{'конфликт' if conflict else 'отложено'})")
    return "NONE"


def action_ack(body: str) -> str:
    """Подтверждение исполнения от скрипта: id=...;applied=1|0;detail=..."""
    fields = parse_context(body or "")
    action_id = (fields.get("id") or "").strip()
    applied_flag = str(fields.get("applied") or "").strip().lower() in (
        "1", "true", "yes", "on")
    detail = (fields.get("detail") or "").strip()
    if not action_id:
        return "ERR"
    applied_now = False
    action = ""
    key = ""
    with ACTION_LOG_LOCK:
        found = None
        for entry in LAST_ACTIONS:
            if entry.get("id") == action_id:
                found = entry
                break
        if found is None:
            return "ERR"
        applied_now = bool(applied_flag and found.get("action") != "NONE")
        found["applied"] = applied_now
        found["detail"] = detail
        found["acked"] = True
        found["ack_ts"] = datetime.now().isoformat(timespec="seconds")
        if found.get("status") == "dispatched":
            found["status"] = "applied" if applied_now else "failed"
        action = str(found.get("action") or "")
        key = str(found.get("npc_key") or "")
    if applied_now and key:
        _clear_status_pending(key, action)
    _log(f"action ack: id={action_id} action={action} applied={int(applied_now)} "
         f"detail={detail or 'нет'}")
    return "OK"


def reply_without_digits(system: str, user: str, max_words: int = 45,
                         ctx: dict[str, str] | None = None,
                         timeout: float | None = MODEL_DEADLINE_SEC,
                         message: str = "",
                         decision: dict | None = None) -> str:
    """Просит реплику в TOON; возвращает только текст реплики без цифр."""
    if ctx is not None and decision is None:
        decision = formula_decision(ctx)
    full_system = compose_system_prompt(system, ctx, decision=decision)
    raw = _ask_model(full_system, user, priority="high", timeout=timeout)
    raw, tag_action = extract_action_tag(raw)
    dialogue, action, target = parse_toon_response(raw)
    if ctx is not None:
        action, target = validate_action(action, target, ctx)
        if action != "none":
            _log(f"toon: action={action} target={target}")
    if decision is not None:
        # Формула решает исход; LLM только озвучивает его.
        tag_action = decision_action_tag(decision)
    if tag_action != "NONE" and ctx is not None:
        handle_action_tag(tag_action, ctx, message=message, formula=decision)
    # Модель иногда повторяет тег уже внутри реплики — режем ещё раз.
    dialogue, _late_action = extract_action_tag(dialogue)
    text = sanitize(dialogue, max_words=max_words)
    if text and DIGITS_RE.search(text):
        text = re.sub(r"\d+", "", text)
        text = re.sub(r"\s+", " ", text).strip()
        text = text or ""
    # Hard check: narration must not contradict the action tag.
    # On contradiction the text is replaced by a safe template; the tag stays.
    guard_tag = decision_action_tag(decision) if decision is not None else tag_action
    if text and guard_tag != "NONE":
        text, narration_ok, narration_error = validate_narration(text, guard_tag, ctx)
        if not narration_ok:
            _log(f"narration guard: {narration_error}; текст заменён шаблоном для {guard_tag}")
    return text


def generate(body: str) -> str:
    hit = cached(body)
    if hit is not None:
        return hit

    ctx = parse_context(body)
    dry_run = _is_dry_run(ctx)
    _log(f"talk request: {body}")
    # Незавершённая прошлая беседа с этим капитаном идёт в долгую память сразу.
    if not dry_run:
        flush_npc_pending(_npc_key(ctx), force=True)
    prompt = build_prompt(ctx)
    decision = formula_decision(ctx)
    started = time.time()
    source = "llm"
    try:
        text = reply_without_digits(SYSTEM_PROMPT, prompt, max_words=45, ctx=ctx,
                                    decision=decision)
    except Exception as exc:  # noqa: BLE001
        _log(f"talk: модель не ответила ({type(exc).__name__}: {exc}); безопасный фолбэк")
        text = ""
    latency_ms = (time.time() - started) * 1000.0
    if not text:
        text = fallback_line(ctx)
        source = "fallback"
        _log(f"talk: fallback -> {text}")
        if not dry_run:
            record_sector_event(ctx, decision)
        record_request("talk", ctx, prompt, text, source, latency_ms)
        return text

    if not dry_run:
        store(body, text)
        seed_chat(body, text)
        update_session(_session_key(body, ctx), ctx, greeting=text)
        remember_npc_meeting(ctx)
        remember_npc_turn(ctx, npc_message=text)
        record_sector_event(ctx, decision)
    record_request("talk", ctx, prompt, text, source, latency_ms)
    _log(f"ctx={body} -> {text}")
    return text


# ------------------------------------------------------------------ память встречи

# Лёгкая память сессии: кто собеседник, о чём уже говорили, тон игрока и
# отношение. Обновляется без отдельного вызова модели, чтобы не тратить время.
SESSIONS: dict[str, dict] = {}
SESSION_LOCK = threading.Lock()
RACE_LABELS = {
    "human": "люди", "gaal": "гаальцы", "feyan": "фэяне",
    "peleng": "пеленги", "maloc": "малоки", "dominator": "доминаторы",
}
TONE_LABELS = {
    "hostile": "враждебный", "wary": "настороженный",
    "friendly": "дружелюбный", "neutral": "нейтральный",
}
HOSTILE_WORDS = (
    "угрож", "убью", "убей", "сдохн", "застрел", "атак", "напал",
    "уничтож", "взорв", "собью", "конец тебе", "проваливай", "убирайся",
    "дурак", "труп", "стреля",
)
FRIENDLY_WORDS = (
    "спасиб", "привет", "здравств", "добр", "друг", "помог", "мир",
    "согласен", "купл", "прода", "предлаг", "цена", "торг", "сколько",
)
WARY_WORDS = (
    "доминатор", "пират", "почему", "зачем", "правда", "врёшь", "врешь",
    "сомнев", "докажи", "кто ты", "что тебе",
)


def _session_key(ctx_key: str, ctx: dict[str, str]) -> str:
    """Ключ памяти не зависит от номера хода: та же встреча — та же память."""
    who = ctx.get("who") or ""
    star = ctx.get("star") or ""
    player = ctx.get("p_name") or ""
    if who:
        return f"{who}|{star}|{player}"
    return ctx_key


def _detect_tone(message: str) -> str:
    low = (message or "").lower()
    if any(word in low for word in HOSTILE_WORDS):
        return "hostile"
    if any(word in low for word in FRIENDLY_WORDS):
        return "friendly"
    if any(word in low for word in WARY_WORDS):
        return "wary"
    return "neutral"


def update_session(key: str, ctx: dict[str, str], player_message: str | None = None,
                   npc_message: str | None = None, greeting: str | None = None) -> None:
    """Дополняет память встречи после приветствия или очередной реплики."""
    who = ctx.get("who") or "Корабль"
    owner = OWNERS.get(_int(ctx.get("own")), "неизвестная фракция")
    with SESSION_LOCK:
        session = SESSIONS.setdefault(key, {
            "who": who, "owner": owner, "role": _role_key(ctx), "race": _race_key(ctx),
            "player": ctx.get("p_name") or "игрок", "topics": [],
            "tone": "neutral", "attitude": 0, "turns": 0,
        })
        session["who"] = who
        session["owner"] = owner
        session["role"] = _role_key(ctx)
        session["race"] = _race_key(ctx)
        session["player"] = ctx.get("p_name") or "игрок"
        if player_message:
            topic = re.sub(r"\s+", " ", player_message).strip()[:80]
            if topic and topic not in session["topics"]:
                session["topics"].append(topic)
                session["topics"] = session["topics"][-5:]
            tone = _detect_tone(player_message)
            session["tone"] = tone
            delta = {"hostile": -1, "wary": -1, "friendly": 1, "neutral": 0}[tone]
            session["attitude"] = max(-2, min(2, session["attitude"] + delta))
            session["turns"] += 1
        if len(SESSIONS) > 64:
            for old in list(SESSIONS)[:16]:
                SESSIONS.pop(old, None)


def _session_summary(key: str) -> str:
    """Краткое саммари встречи для промпта (кто, о чём говорили, тон)."""
    with SESSION_LOCK:
        session = SESSIONS.get(key)
        if not session:
            return ""
        snap = {name: (list(value) if isinstance(value, list) else value)
                for name, value in session.items()}
    role = ROLE_LABELS.get(snap["role"], snap["role"])
    race = RACE_LABELS.get(snap["race"], snap["race"])
    attitude = snap["attitude"]
    if attitude <= -2:
        attitude_label = "враждебное"
    elif attitude < 0:
        attitude_label = "настороженное"
    elif attitude > 0:
        attitude_label = "дружелюбное"
    else:
        attitude_label = "нейтральное"
    lines = [f"Память встречи: собеседник {snap['who']} ({role}, раса {race}), "
             f"игрок {snap['player']}."]
    if snap["topics"]:
        lines.append("Уже обсуждали: " + "; ".join(f"«{t}»" for t in snap["topics"]) + ".")
    lines.append(f"Тон игрока: {TONE_LABELS.get(snap['tone'], 'нейтральный')}. "
                 f"Отношение: {attitude_label}.")
    return " ".join(lines)


# ------------------------------------------------------------------ долгая память NPC

# История по каждому капитану лежит отдельным JSON-файлом в MEMORY_DIR.
# В конце/паузе разговора реплики сжимаются локально (без вызова LLM и без
# задержки игры) в 1–2 коротких факта и сохраняются.
MEMORY_LOCK = threading.Lock()
NPC_MEMORY_CACHE: dict[str, dict] = {}
NPC_PENDING: dict[str, dict] = {}
MEMORY_FLUSHER_STARTED = False
MEMORY_FLUSHER_LOCK = threading.Lock()
THREAT_WORDS = ("угрож", "убью", "уничтож", "разберусь", "пожалеешь", "запомни",
                "собью", "взорву", "конец тебе", "проваливай")
PROMISE_WORDS = ("обеща", "сделаю", "привезу", "пригоню", "помогу", "доставлю")
HELP_WORDS = ("помог", "помощ", "сделк", "торг", "купл", "прода", "груз", "деньг", "кредит")
ATTITUDE_LABELS = {-2: "враждебное", -1: "настороженное", 0: "нейтральное",
                   1: "дружелюбное", 2: "дружелюбное"}


def _npc_key(ctx: dict[str, str]) -> str:
    """Уникальный ключ капитана: имя/ID корабля и система."""
    who = (ctx.get("who") or ctx.get("id") or "корабль").strip()
    star = (ctx.get("star") or "").strip()
    return f"{who}|{star}"


def _npc_memory_path(key: str) -> Path:
    safe = re.sub(r"[^\w-]+", "_", key, flags=re.UNICODE)[:40].strip("_")
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:10]
    return MEMORY_DIR / f"{safe or 'npc'}-{digest}.json"


def _get_npc_memory(key: str) -> dict | None:
    with MEMORY_LOCK:
        cached_mem = NPC_MEMORY_CACHE.get(key)
        if cached_mem is not None:
            return json.loads(json.dumps(cached_mem))
    path = _npc_memory_path(key)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        _log(f"память NPC не прочитана ({path.name}): {exc}")
        return None
    if not isinstance(data, dict):
        return None
    with MEMORY_LOCK:
        NPC_MEMORY_CACHE[key] = data
    return json.loads(json.dumps(data))


def _put_npc_memory(key: str, mem: dict) -> None:
    path = _npc_memory_path(key)
    with MEMORY_LOCK:
        NPC_MEMORY_CACHE[key] = json.loads(json.dumps(mem))
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(mem, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
    except OSError as exc:
        _log(f"память NPC не записана ({path.name}): {exc}")


def _new_npc_memory(key: str, meta: dict[str, str]) -> dict:
    return {
        "id": key,
        "who": meta.get("who") or "Корабль",
        "star": meta.get("star") or "",
        "race": meta.get("race") or "human",
        "role": meta.get("role") or "rangers",
        "player": meta.get("player") or "игрок",
        "attitude": 0,
        "facts": [],
        "summary": "",
        "meetings": 0,
        "last_seen": "",
        "updated": "",
    }


def _ctx_meta(ctx: dict[str, str]) -> dict[str, str]:
    meta = {
        "who": ctx.get("who") or "Корабль",
        "star": ctx.get("star") or "",
        "race": _race_key(ctx),
        "role": _role_key(ctx),
        "player": ctx.get("p_name") or "игрок",
    }
    stat_keys = ("own", "race", "type", "role", "hull", "hullmax",
                 "weapons", "speed", "trade", "trade_skill", "p_trade",
                 "money", "p_hull", "p_weapons", "rel", "dist")
    stats = {k: ctx[k] for k in stat_keys if k in ctx}
    if stats:
        meta["stats"] = stats
    return meta


def npc_memory_block(ctx: dict[str, str]) -> str:
    """Блок долгой памяти о капитане для системного промпта."""
    mem = _get_npc_memory(_npc_key(ctx))
    if not mem:
        return ""
    facts = [f for f in (mem.get("facts") or []) if f][-3:]
    summary = str(mem.get("summary") or "").strip()
    if not summary and facts:
        summary = " ".join(facts[-2:])
    if not summary:
        return ""
    attitude = int(mem.get("attitude") or 0)
    label = ATTITUDE_LABELS.get(max(-2, min(2, attitude)), "нейтральное")
    who = mem.get("who") or ctx.get("who") or "капитан"
    lines = ["Долгая память о прошлых встречах с этим капитаном (учитывай её):",
             f"- Капитан {who} помнит прошлые встречи; отношение к игроку: {label}.",
             f"- Факты: {summary}"]
    return "\n".join(lines)


def remember_npc_meeting(ctx: dict[str, str]) -> None:
    """Отмечает новую встречу с капитаном и обновляет файл памяти."""
    key = _npc_key(ctx)
    meta = _ctx_meta(ctx)
    mem = _get_npc_memory(key) or _new_npc_memory(key, meta)
    for name in ("who", "star", "race", "role", "player"):
        if meta.get(name):
            mem[name] = meta[name]
    mem["meetings"] = int(mem.get("meetings") or 0) + 1
    mem["last_seen"] = datetime.now().isoformat(timespec="seconds")
    _put_npc_memory(key, mem)


def remember_npc_turn(ctx: dict[str, str], player_message: str | None = None,
                      npc_message: str | None = None) -> None:
    """Копит реплики встречи; сжатие идёт в фоне после паузы."""
    key = _npc_key(ctx)
    with MEMORY_LOCK:
        slot = NPC_PENDING.setdefault(key, {"meta": _ctx_meta(ctx), "lines": [], "last": 0.0})
        slot["meta"] = _ctx_meta(ctx)
        if player_message:
            slot["lines"].append({"role": "player", "text": player_message[:300]})
        if npc_message:
            slot["lines"].append({"role": "npc", "text": npc_message[:300]})
        slot["last"] = time.time()


def _compact_dialogue(lines: list[dict[str, str]]) -> list[str]:
    """Сжимает разговор в 1–2 коротких факта без вызова модели."""
    player_text = " ".join(str(l.get("text") or "") for l in lines
                           if l.get("role") == "player").lower()
    all_text = " ".join(str(l.get("text") or "") for l in lines).lower()
    full_text = " ".join(str(l.get("text") or "") for l in lines)
    facts: list[str] = []
    if lines:
        tone = _detect_tone(player_text)
        if tone == "hostile":
            facts.append("Игрок вёл себя враждебно, разговор был на повышенных тонах.")
        elif tone == "friendly":
            facts.append("Игрок был дружелюбен, разговор прошёл мирно.")
        elif tone == "wary":
            facts.append("Игрок был насторожен и задавал неудобные вопросы.")
        else:
            facts.append("Обсуждали обычные дела.")
    event = ""
    if any(w in all_text for w in THREAT_WORDS):
        event = "Звучали угрозы."
    elif any(w in all_text for w in PROMISE_WORDS):
        event = "Звучало обещание помочь или что-то сделать."
    elif any(w in all_text for w in HELP_WORDS):
        event = "Говорили о сделке, помощи или деньгах."
    if event:
        facts.append(event)
    elif full_text.strip():
        # Короткая цитата темы — чтобы капитан помнил, о чём шла речь.
        quote = re.sub(r"\s+", " ", full_text).strip()
        if len(quote) > 90:
            quote = quote[:87].rstrip() + "…"
        facts.append(f"Тема разговора: «{quote}».")
    return facts[:2]


def _merge_npc_memory(key: str, meta: dict[str, str],
                      lines: list[dict[str, str]]) -> dict:
    mem = _get_npc_memory(key) or _new_npc_memory(key, meta)
    for name in ("who", "star", "race", "role", "player"):
        if meta.get(name):
            mem[name] = meta[name]
    player_text = " ".join(str(l.get("text") or "") for l in lines
                           if l.get("role") == "player")
    if player_text:
        delta = {"hostile": -1, "wary": -1, "friendly": 1, "neutral": 0}[_detect_tone(player_text)]
        mem["attitude"] = max(-2, min(2, int(mem.get("attitude") or 0) + delta))
    facts_new = _compact_dialogue(lines)
    existing = [str(f) for f in (mem.get("facts") or []) if f]
    for fact in facts_new:
        if fact in existing:
            existing.remove(fact)
        existing.append(fact)
    limit = int(CONFIG.get("memory_max_facts", 5) or 5)
    existing = existing[-limit:]
    mem["facts"] = existing
    mem["summary"] = " ".join(existing[-2:])
    mem["updated"] = datetime.now().isoformat(timespec="seconds")
    sheet_ctx = dict(meta)
    stats = meta.get("stats")
    if isinstance(stats, dict):
        sheet_ctx.update(stats)
    if sheet_ctx.get("who"):
        try:
            mem["dnd_sheet"] = get_dnd_sheet(sheet_ctx)
        except Exception as exc:  # noqa: BLE001
            _log(f"лист персонажа для памяти не собран ({exc})")
    _put_npc_memory(key, mem)
    return mem


def flush_npc_pending(key: str, force: bool = True) -> dict | None:
    """Сжимает накопленные реплики одного капитана в его файл памяти."""
    with MEMORY_LOCK:
        slot = NPC_PENDING.get(key)
        if not slot or not slot.get("lines"):
            return None
        if not force and time.time() - float(slot.get("last") or 0) < float(
                CONFIG.get("memory_idle_sec", 20)):
            return None
        NPC_PENDING.pop(key, None)
        meta = dict(slot.get("meta") or {})
        lines = list(slot.get("lines") or [])
    mem = _merge_npc_memory(key, meta, lines)
    _log(f"память NPC сохранена: {meta.get('who')} — {mem.get('summary')}")
    return mem


def flush_pending_memories(force: bool = False) -> int:
    """Проходит по всем ожидающим капитанам; force=True — сжать сразу."""
    with MEMORY_LOCK:
        keys = list(NPC_PENDING)
    count = 0
    for key in keys:
        if flush_npc_pending(key, force=force) is not None:
            count += 1
    return count


def list_npc_memories() -> list[dict]:
    """Все сохранённые капитаны (для веб-панели)."""
    items: dict[str, dict] = {}
    with MEMORY_LOCK:
        for key, mem in NPC_MEMORY_CACHE.items():
            items[key] = json.loads(json.dumps(mem))
    if MEMORY_DIR.exists():
        for path in sorted(MEMORY_DIR.glob("*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(data, dict):
                key = str(data.get("id") or path.stem)
                items.setdefault(key, data)
    result = sorted(items.values(), key=lambda m: str(m.get("last_seen") or ""), reverse=True)
    # Старые записи без листа: подтягиваем кэш листа, если он уже есть.
    for mem in result:
        if isinstance(mem.get("dnd_sheet"), dict):
            continue
        try:
            ctx_like = {"who": mem.get("who") or "", "star": mem.get("star") or "",
                        "race": mem.get("race") or "", "role": mem.get("role") or ""}
            sheet_path = _sheet_path(_sheet_key(ctx_like))
            if sheet_path.exists():
                loaded = json.loads(sheet_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    mem["dnd_sheet"] = loaded
        except (OSError, json.JSONDecodeError):
            pass
    return result


def _memory_flush_loop() -> None:
    while True:
        time.sleep(1.0)
        try:
            flush_pending_memories(force=False)
        except Exception as exc:  # noqa: BLE001
            _log(f"фоновое сжатие памяти: ошибка {type(exc).__name__}: {exc}")


def start_memory_flusher() -> None:
    global MEMORY_FLUSHER_STARTED
    with MEMORY_FLUSHER_LOCK:
        if MEMORY_FLUSHER_STARTED:
            return
        threading.Thread(target=_memory_flush_loop, name="npc-memory", daemon=True).start()
        MEMORY_FLUSHER_STARTED = True


def record_request(kind: str, ctx: dict[str, str], prompt: str, response: str,
                   source: str, latency_ms: float) -> None:
    """Сохраняет последний запрос для отладочной панели."""
    entry = {
        "ts": datetime.now().strftime("%H:%M:%S"),
        "kind": kind,
        "who": ctx.get("who") or "",
        "star": ctx.get("star") or "",
        "model": LAST_USED.get("model") or CONFIG.get("model") or "",
        "provider": LAST_USED.get("provider") or CONFIG.get("provider") or "",
        "source": source,
        "latency_ms": round(latency_ms, 1),
        "prompt": (prompt or "")[:1800],
        "response": (response or "")[:600],
    }
    with REQUEST_LOCK:
        REQUESTS.append(entry)
        del REQUESTS[:-REQUEST_MAX]


# ------------------------------------------------------------------ чат

def seed_chat(ctx_key: str, greeting: str) -> None:
    """Первая реплика корабля открывает беседу — она же её и начинает."""
    with CHAT_LOCK:
        CHATS[ctx_key] = [{"role": "npc", "text": greeting}]


def _transcript(ctx: dict[str, str], entries: list[dict[str, str]]) -> str:
    who = (ctx.get("who") or "Корабль").split("«")[0].strip() or "Корабль"
    lines = []
    for entry in entries:
        if entry["role"] == "npc":
            lines.append(f"<color=0,0,130>{who}</color>: {entry['text']}")
        else:
            lines.append(f"<color=130,0,0>Вы</color>: {entry['text']}")
    return "\r\n\r\n".join(lines)


def _transcript_plain(ctx: dict[str, str], entries: list[dict[str, str]]) -> str:
    """Тот же диалог без цветовых тегов — для модели, чтобы разметка не путала."""
    who = (ctx.get("who") or "Корабль").split("«")[0].strip() or "Корабль"
    lines = []
    for entry in entries:
        name = who if entry["role"] == "npc" else "Игрок"
        lines.append(f"{name}: {entry['text']}")
    return "\n".join(lines)


def _chat_prompt(ctx: dict[str, str], history: list[dict[str, str]], message: str,
                 session_summary: str = "") -> str:
    who = ctx.get("who") or "Корабль"
    owner = OWNERS.get(_int(ctx.get("own")), "неизвестная фракция")
    ship_type = translate_ship_type(ctx.get("type", ""))
    parts = [f"Ты — {who}, тип корабля: {ship_type}, фракция: {owner}."]
    if ctx.get("star"):
        parts.append(f"Система: {ctx['star']}.")
    if ctx.get("ai") == "1":
        parts.append(f"Разговор начал ты. Ситуация: {TALKS.get(_int(ctx.get('talk')), 'обычный разговор')}.")
    player = ctx.get("p_name") or "игрок"
    ptype = ctx.get("p_type") or ""
    player_race = OWNERS.get(_int(ctx.get("p_race")), "")
    line = f"Игрок: {player}" + (f" ({ptype})" if ptype else "")
    if player_race:
        line += f", раса: {player_race}"
    parts.append(line + ".")
    parts.append(build_lore_block(ctx))
    role_block = ship_role_block(ctx)
    if role_block:
        parts.append(role_block)
    scene = build_scene_block(ctx)
    if scene:
        parts.append(scene)
    memory = npc_memory_block(ctx)
    if memory:
        parts.append(memory)
    if session_summary:
        parts.append(session_summary)
    if history:
        parts.append("")
        parts.append("Беседа до этого:")
        parts.append(_transcript_plain(ctx, history))
    parts.append("")
    parts.append(f"Игрок только что сказал: «{message}»")
    parts.append("Ответь ему одной репликой в своём характере. Не противоречь данным выше.")
    return "\n".join(parts)


def generate_chat(body: str) -> str:
    """Тело: контекст встречи \\n реплика игрока. Возврат: лента беседы."""
    ctx_key, _, message = body.partition("\n")
    message = message.strip()
    if not message:
        return ""

    ctx = parse_context(ctx_key)
    session_key = _session_key(ctx_key, ctx)
    _log(f"chat request: «{message}»")
    with CHAT_LOCK:
        history = list(CHATS.get(ctx_key, []))
    update_session(session_key, ctx, player_message=message)
    summary = _session_summary(session_key)
    prompt = _chat_prompt(ctx, history, message, summary)
    decision = formula_decision(ctx)

    reply = ""
    started = time.time()
    source = "llm"
    try:
        reply = reply_without_digits(CHAT_SYSTEM, prompt, max_words=60, ctx=ctx,
                                     message=message, decision=decision)
    except Exception as exc:  # noqa: BLE001
        _log(f"chat: модель не ответила ({type(exc).__name__}: {exc}); безопасный фолбэк")
    latency_ms = (time.time() - started) * 1000.0
    if not reply:
        reply = fallback_line(ctx)
        source = "fallback"
        _log(f"chat: fallback -> {reply}")
    update_session(session_key, ctx, npc_message=reply)
    # Копим реплики для долгой памяти; сжатие уйдёт в фон после паузы.
    remember_npc_turn(ctx, player_message=message, npc_message=reply)
    record_sector_event(ctx, decision)
    record_request("chat", ctx, prompt, reply, source, latency_ms)

    entries = history + [{"role": "player", "text": message},
                         {"role": "npc", "text": reply}]
    entries = entries[-2 * CHAT_MAX_TURNS:]
    with CHAT_LOCK:
        CHATS[ctx_key] = entries
        if len(CHATS) > 64:
            for old in list(CHATS)[:16]:
                CHATS.pop(old, None)

    _log(f"chat: «{message}» -> {reply}")
    return _transcript(ctx, entries)


# ------------------------------------------------------------------ решения ботов (JSON-контракт)

PERSONAS_PATH = HERE / "personas.json"
DRIVES_PATH = HERE / "drives.json"
DECISIONS_LOG = LOG_DIR / "decisions.log"

DEFAULT_PERSONAS = {
    "version": "1.0",
    "personas": {
        "peleng": "Ты — пеленг-капитан. Деловит, расчётлив, говорит о выгоде и долгах. Не противоречь данным.",
        "maloc": "Ты — малок-воин. Надменен, презирает слабых, воинственен. Не противоречь данным.",
        "human": "Ты — человек-рейнджер. Усталый, обычный, говорит прямо. Не противоречь данным.",
        "faeyan": "Ты — фэянин. Насмешлив, язвителен. Не противоречь данным.",
        "gaal": "Ты — гаалец. Высокомерен, считает себя выше других. Не противоречь данным.",
    },
}

DEFAULT_DRIVES = {
    "peleng": {"survival_drive": 0.6, "anti_dominator_drive": 0.4},
    "maloc": {"survival_drive": 0.4, "anti_dominator_drive": 0.7},
    "human": {"survival_drive": 0.5, "anti_dominator_drive": 0.5},
    "faeyan": {"survival_drive": 0.5, "anti_dominator_drive": 0.5},
    "gaal": {"survival_drive": 0.3, "anti_dominator_drive": 0.6},
}


def _load_json_file(path: Path, default: dict) -> dict:
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            pass
    return default


def _persona_prompt(ctx: dict) -> str:
    personas = _load_json_file(PERSONAS_PATH, DEFAULT_PERSONAS)
    race = (ctx.get("race") or "human").lower()
    ship_class = ctx.get("ship_class") or ""
    base = (personas.get("personas") or {}).get(race, DEFAULT_PERSONAS["personas"].get(race, ""))
    return (
        f"{base}\n"
        f"Ты принимаешь решения для корабля (раса: {race}, класс: {ship_class}).\n"
        "Верни ТОЛЬКО JSON по схеме (имена полей точные):\n"
        "{\"action_type\":\"combat|trade|dialogue_only\",\"confidence\":0.0,\n"
        " \"combat_decision\":{\"action\":\"attack|maneuver|flee\",\"target_weapon\":null,\"maneuver_type\":\"evade|close_distance|retreat_to_jump|null\",\"reasoning_tag\":\"survival_priority|tactical_advantage|drive_driven|scripted_fallback\"},\n"
        " \"trade_decision\":{\"action\":\"offer|accept|reject|counter\",\"goods\":null,\"credits_offered\":0,\"credits_requested\":0,\"counter_credits\":0},\n"
        " \"dialogue_reply\":{\"text\":\"\",\"tone\":\"neutral|hostile|friendly|fearful\"}}\n"
        "Заполняется только блок, соответствующий action_type, остальные null.\n"
        "Без текста до и после JSON. Без markdown."
    )


def _decision_user_prompt(ctx: dict) -> str:
    history = (ctx.get("dialogue_history") or [])[-8:]
    hist_lines = "\n".join(f"{e.get('speaker')}: {e.get('text')}" for e in history)
    drives = _load_json_file(DRIVES_PATH, {"drives": DEFAULT_DRIVES}).get("drives", DEFAULT_DRIVES)
    race = (ctx.get("race") or "human").lower()
    d = drives.get(race, DEFAULT_DRIVES.get(race, {}))
    sv = ctx.get("state_vector") or {}
    ss = ctx.get("ship_status") or {}
    ec = ctx.get("encounter_context") or {}
    parts = [
        f"bot_id: {ctx.get('bot_id')}",
        f"race: {race}",
        f"ship_class: {ctx.get('ship_class')}",
        f"state_vector: {json.dumps(sv, ensure_ascii=False)}",
        f"ship_status: {json.dumps(ss, ensure_ascii=False)}",
        f"encounter_context: {json.dumps(ec, ensure_ascii=False)}",
        f"drives: {json.dumps(d, ensure_ascii=False)}",
    ]
    if hist_lines:
        parts.append("dialogue_history:\n" + hist_lines)
    parts.append("Верни JSON-решение.")
    return "\n".join(parts)


def _empty_decision() -> dict:
    return {
        "action_type": "dialogue_only",
        "confidence": 0.0,
        "combat_decision": None,
        "trade_decision": None,
        "dialogue_reply": {"text": "", "tone": "neutral"},
    }


def _decision_fallback(ctx: dict) -> dict:
    ss = ctx.get("ship_status") or {}
    ec = ctx.get("encounter_context") or {}
    hull = ss.get("hull_hp") or 0
    hull_max = ss.get("hull_max") or 1
    hostile = bool(ec.get("opponent_hostile"))
    low_hp = hull_max > 0 and (hull / hull_max) < 0.25
    if hostile and low_hp:
        return {
            "action_type": "combat",
            "confidence": 0.4,
            "combat_decision": {"action": "flee", "target_weapon": None,
                                 "maneuver_type": "retreat_to_jump",
                                 "reasoning_tag": "survival_priority"},
            "trade_decision": None,
            "dialogue_reply": None,
        }
    if hostile:
        return {
            "action_type": "combat",
            "confidence": 0.5,
            "combat_decision": {"action": "attack", "target_weapon": None,
                                 "maneuver_type": None,
                                 "reasoning_tag": "tactical_advantage"},
            "trade_decision": None,
            "dialogue_reply": None,
        }
    return {
        "action_type": "dialogue_only",
        "confidence": 0.3,
        "combat_decision": None,
        "trade_decision": None,
        "dialogue_reply": {"text": "Говорим по делу.", "tone": "neutral"},
    }


VALID_COMBAT_ACTIONS = {"attack", "maneuver", "flee"}
VALID_MANEUVERS = {"evade", "close_distance", "retreat_to_jump", None}
VALID_REASONS = {"survival_priority", "tactical_advantage", "drive_driven", "scripted_fallback"}
VALID_TRADE_ACTIONS = {"offer", "accept", "reject", "counter"}
VALID_TONES = {"neutral", "hostile", "friendly", "fearful"}


def _validate_decision(obj: dict) -> dict | None:
    if not isinstance(obj, dict):
        return None
    if obj.get("action_type") not in ("combat", "trade", "dialogue_only"):
        return None
    at = obj.get("action_type")
    if at != "combat":
        obj["combat_decision"] = None
    else:
        cd = obj.get("combat_decision")
        if not isinstance(cd, dict):
            return None
        if cd.get("action") not in VALID_COMBAT_ACTIONS:
            return None
        if cd.get("maneuver_type") not in VALID_MANEUVERS:
            return None
        if cd.get("reasoning_tag") not in VALID_REASONS:
            return None
        cd.setdefault("target_weapon", None)
    if at != "trade":
        obj["trade_decision"] = None
    else:
        td = obj.get("trade_decision")
        if not isinstance(td, dict):
            return None
        if td.get("action") not in VALID_TRADE_ACTIONS:
            return None
        td.setdefault("goods", None)
        td.setdefault("credits_offered", 0)
        td.setdefault("credits_requested", 0)
        td.setdefault("counter_credits", 0)
    if at != "dialogue_only":
        obj["dialogue_reply"] = None
    else:
        dr = obj.get("dialogue_reply")
        if not isinstance(dr, dict):
            return None
        if not isinstance(dr.get("text"), str):
            return None
        if dr.get("tone") not in VALID_TONES:
            return None
    if not isinstance(obj.get("confidence"), (int, float)):
        obj["confidence"] = 0.5
    obj["confidence"] = max(0.0, min(1.0, float(obj["confidence"])))
    return obj


RACE_SLUGS = {0: "maloc", 1: "peleng", 2: "human", 3: "faeyan",
               4: "gaal", 5: "dominator", 6: "human", 7: "human"}


def _ctx_to_decision_input(ctx: dict[str, str]) -> dict:
    """Переводит игровой контекст (;-формат) в JSON-схему решения."""
    race_id = _int(ctx.get("race"))
    race = RACE_SLUGS.get(race_id, "human")
    if ctx.get("race") and ctx["race"].isalpha():
        race = ctx["race"].lower()
    owner = OWNERS.get(_int(ctx.get("own")), "")
    # состояние корабля
    hull = _int(ctx.get("hull"))
    hull_max = _int(ctx.get("hullmax"))
    if hull_max <= 0:
        hull_max = hull if hull > 0 else 100
    try:
        shield = float(ctx.get("shield") or 0)
    except (TypeError, ValueError):
        shield = 0.0
    if shield > 1:
        shield = shield / 100.0
    weapons_raw = ctx.get("weapons") or ""
    weapon_types = [w for w in weapons_raw.split(",") if w.strip()]
    try:
        speed = float(ctx.get("speed") or 0)
    except (TypeError, ValueError):
        speed = 0.0
    droid = ctx.get("droid") in ("1", "true", "yes", "True")
    try:
        race_bonus = float(ctx.get("racebonus") or 0)
    except (TypeError, ValueError):
        race_bonus = 0.0
    # окружение: оппонент — игрок
    try:
        rel = int(ctx.get("rel") or 0)
    except (TypeError, ValueError):
        rel = 0
    try:
        dist = float(ctx.get("dist") or 0)
    except (TypeError, ValueError):
        dist = 0.0
    try:
        rep = float(ctx.get("rep") or rel)
    except (TypeError, ValueError):
        rep = float(rel)
    return {
        "bot_id": ctx.get("who") or ctx.get("id") or "ship",
        "race": race,
        "ship_class": ctx.get("type") or "",
        "state_vector": {
            "tech_progress": 0.0,
            "local_system_state": ctx.get("star") or "",
            "global_map_state": "",
            "survival_drive": 0.5,
            "anti_dominator_drive": 0.5,
        },
        "ship_status": {
            "hull_hp": hull,
            "hull_max": hull_max,
            "shield_pct": shield,
            "weapon_types": weapon_types,
            "speed_current": speed,
            "droid_present": droid,
            "race_hull_bonus": race_bonus,
        },
        "encounter_context": {
            "opponent_class": ctx.get("p_type") or None,
            "opponent_hostile": rel < 0,
            "player_reputation": rep,
            "distance_to_player": dist,
        },
        "dialogue_history": [],
        "request_id": ctx.get("request_id"),
    }


def generate_decision(body: str) -> str:
    body = body or ""
    if body.strip() and not body.lstrip().startswith("{"):
        ctx = parse_context(body)
        ctx = _ctx_to_decision_input(ctx)
    else:
        try:
            ctx = json.loads(body or "{}")
        except json.JSONDecodeError:
            ctx = {}
        if not isinstance(ctx, dict):
            ctx = {}

    system = _persona_prompt(ctx)
    user = _decision_user_prompt(ctx)

    # правило 7: для решений низкая температура
    saved_temp = CONFIG.get("temperature", 0.7)
    CONFIG["temperature"] = 0.35
    try:
        raw = _ask_model(system, user, priority="low")
    except Exception as exc:  # noqa: BLE001
        _log(f"решение: модель не ответила ({exc}); fallback")
        obj = _decision_fallback(ctx)
        if ctx.get("request_id") is not None:
            obj["request_id"] = ctx["request_id"]
        _log_decision(ctx, obj, "fallback")
        return json.dumps(obj, ensure_ascii=False)
    finally:
        CONFIG["temperature"] = saved_temp

    obj = None
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError:
        # попытка вытащить JSON-объект из ответа
        m = re.search(r"\{.*\}", raw, re.S)
        if m:
            try:
                obj = json.loads(m.group(0))
            except json.JSONDecodeError:
                obj = None

    if obj is None:
        _log(f"решение: невалидный JSON от модели: {raw[:200]}; fallback")
        obj = _decision_fallback(ctx)
        if ctx.get("request_id") is not None:
            obj["request_id"] = ctx["request_id"]
        _log_decision(ctx, obj, "fallback")
        return json.dumps(obj, ensure_ascii=False)

    obj = _validate_decision(obj)
    if obj is None:
        _log(f"решение: схема не совпала: {raw[:200]}; fallback")
        obj = _decision_fallback(ctx)
        if ctx.get("request_id") is not None:
            obj["request_id"] = ctx["request_id"]
        _log_decision(ctx, obj, "fallback")
        return json.dumps(obj, ensure_ascii=False)

    if ctx.get("request_id") is not None:
        obj["request_id"] = ctx["request_id"]
    _log_decision(ctx, obj, "llm")
    return json.dumps(obj, ensure_ascii=False)


def _log_decision(ctx: dict, obj: dict, source: str) -> None:
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        line = json.dumps({"source": source, "input": ctx, "output": obj}, ensure_ascii=False)
        with DECISIONS_LOG.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


DASHBOARD_HTML = """<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>AITalk — панель отладки</title>
<style>
  body { font-family: Segoe UI, Arial, sans-serif; margin: 0; padding: 18px; background: #11161f; color: #dce3ee; }
  h1 { font-size: 20px; margin: 0 0 12px; }
  h2 { font-size: 15px; margin: 20px 0 8px; color: #9fd2ff; }
  .card { background: #1a2230; border: 1px solid #2b3748; border-radius: 8px; padding: 12px; margin-bottom: 12px; }
  .row { display: flex; flex-wrap: wrap; gap: 10px; align-items: flex-end; }
  .field { display: flex; flex-direction: column; gap: 4px; font-size: 12px; color: #9aa9be; }
  input, textarea { background: #0f141d; color: #e8eef7; border: 1px solid #33415a; border-radius: 5px; padding: 6px 8px; font: inherit; font-size: 13px; }
  input { width: 190px; }
  textarea { width: 100%; min-height: 46px; box-sizing: border-box; }
  button { background: #2f6fed; color: #fff; border: 0; border-radius: 5px; padding: 8px 14px; cursor: pointer; font-size: 13px; }
  button:hover { background: #4682ff; }
  .muted { color: #8796ac; font-size: 12px; }
  table { width: 100%; border-collapse: collapse; font-size: 12px; }
  th, td { border-bottom: 1px solid #2a3648; padding: 6px; text-align: left; vertical-align: top; }
  th { color: #9fd2ff; font-weight: 600; }
  .pill { display: inline-block; padding: 1px 7px; border-radius: 10px; background: #253145; font-size: 11px; }
  .ok { color: #67e08a; } .bad { color: #ff7b7b; } .warn { color: #ffd166; }
  .mem { display: grid; grid-template-columns: repeat(auto-fill, minmax(280px, 1fr)); gap: 10px; }
  .mem .card { margin: 0; }
  pre { white-space: pre-wrap; word-break: break-word; font-size: 11px; margin: 0; color: #b8c5d8; }
</style>
</head>
<body>
<h1>AITalk — отладка и настройки</h1>
<div class="card" id="status">Загрузка…</div>

<h2>Настройки (сохраняются в agent/overrides.json, перезапуск игры не нужен)</h2>
<div class="card">
  <div class="row">
    <label class="field">Основная модель<input id="model"></label>
    <label class="field">Резервная модель<input id="fallback_model"></label>
    <label class="field">Температура<input id="temperature" type="number" step="0.05" min="0" max="2"></label>
    <label class="field">Лимит токенов<input id="max_tokens" type="number" step="8" min="32" max="512"></label>
    <label class="field">Пауза памяти, сек<input id="memory_idle_sec" type="number" min="3" max="600"></label>
    <button onclick="saveConfig()">Сохранить</button>
    <span class="muted" id="saveMsg"></span>
  </div>
  <div id="racePrompts" style="margin-top:12px"></div>
</div>

<h2>Память капитанов</h2>
<div class="mem" id="memory">Загрузка…</div>

<h2>Последние запросы и задержка LLM</h2>
<div class="card" style="overflow-x:auto">
  <table>
    <thead><tr><th>Время</th><th>Тип</th><th>Собеседник</th><th>Задержка</th><th>Модель</th><th>Источник</th><th>Реплика</th><th>Промпт</th></tr></thead>
    <tbody id="requests"><tr><td colspan="8">Загрузка…</td></tr></tbody>
  </table>
</div>

<script>
const RACE_LABELS = {maloc: 'Малоки', peleng: 'Пеленги', human: 'Люди', feyan: 'Фэяне', gaal: 'Гаальцы', dominator: 'Доминаторы'};
let cfg = {};
function esc(s) { return String(s == null ? '' : s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }
function loadConfig() {
  return fetch('/api/config').then(r => r.json()).then(d => {
    cfg = d;
    document.getElementById('model').value = d.model || '';
    document.getElementById('fallback_model').value = d.fallback_model || '';
    document.getElementById('temperature').value = d.temperature;
    document.getElementById('max_tokens').value = d.max_tokens;
    document.getElementById('memory_idle_sec').value = d.memory_idle_sec;
    const box = document.getElementById('racePrompts');
    if (!box.dataset.done) {
      box.innerHTML = Object.keys(RACE_LABELS).map(k =>
        '<label class="field" style="margin-top:8px">' + RACE_LABELS[k] + ' — заметка для промпта (пусто = канон по умолчанию)</label>' +
        '<textarea id="race_' + k + '" placeholder="' + esc((d.race_defaults || {})[k] || '') + '"></textarea>'
      ).join('');
      Object.keys(RACE_LABELS).forEach(k => {
        document.getElementById('race_' + k).value = (d.race_prompts || {})[k] || '';
      });
      box.dataset.done = '1';
    }
    document.getElementById('status').innerHTML =
      '<span class="ok">Сервер работает</span> · провайдер: <b>' + esc(d.provider) + '</b>' +
      ' · модель: <b>' + esc(d.model) + '</b> · резерв: <b>' + esc(d.fallback_model || 'нет') + '</b>' +
      ' · температура: <b>' + esc(d.temperature) + '</b>';
  });
}
function saveConfig() {
  const body = {
    model: document.getElementById('model').value.trim(),
    fallback_model: document.getElementById('fallback_model').value.trim(),
    temperature: parseFloat(document.getElementById('temperature').value),
    max_tokens: parseInt(document.getElementById('max_tokens').value, 10),
    memory_idle_sec: parseInt(document.getElementById('memory_idle_sec').value, 10),
    race_prompts: {}
  };
  Object.keys(RACE_LABELS).forEach(k => { body.race_prompts[k] = document.getElementById('race_' + k).value; });
  fetch('/api/config', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(body)})
    .then(r => r.json().then(d => ({ok: r.ok, d})))
    .then(res => {
      const msg = document.getElementById('saveMsg');
      if (res.ok) { msg.className = 'ok'; msg.textContent = 'Сохранено'; loadConfig(); loadRequests(); }
      else { msg.className = 'bad'; msg.textContent = res.d.error || 'Ошибка'; }
    });
}
function loadMemory() {
  fetch('/api/memory').then(r => r.json()).then(items => {
    const el = document.getElementById('memory');
    if (!items.length) { el.innerHTML = '<div class="muted">Пока нет записей памяти.</div>'; return; }
    el.innerHTML = items.map(m =>
      '<div class="card"><b>' + esc(m.who) + '</b> <span class="pill">' + esc(m.star || '') + '</span>' +
      '<div class="muted">раса: ' + esc(m.race) + ' · роль: ' + esc(m.role) + ' · отношение: ' + esc(m.attitude) + '</div>' +
      '<div style="margin-top:6px">' + esc(m.summary || (m.facts || []).join(' ')) + '</div>' +
      (m.dnd_sheet ? '<div class="muted">лист: ' + esc(m.dnd_sheet.race) + ' ' + esc(m.dnd_sheet.archetype) +
        ' · ' + esc((m.dnd_sheet.alignment || []).join(' ')) + ' · агрессия ' + esc(m.dnd_sheet.ocean_trait) + '</div>' : '') +
      '<div class="muted">встреч: ' + esc(m.meetings) + ' · обновлено: ' + esc(m.updated || m.last_seen || '') + '</div></div>'
    ).join('');
  });
}
function loadRequests() {
  fetch('/api/requests').then(r => r.json()).then(items => {
    const el = document.getElementById('requests');
    if (!items.length) { el.innerHTML = '<tr><td colspan="8" class="muted">Запросов ещё нет.</td></tr>'; return; }
    el.innerHTML = items.slice().reverse().map(q =>
      '<tr><td>' + esc(q.ts) + '</td><td>' + esc(q.kind) + '</td><td>' + esc(q.who) + '</td><td>' +
      (q.latency_ms != null ? esc(q.latency_ms) + ' мс' : '') + '</td><td>' + esc(q.provider || '') + ' / ' + esc(q.model || '') +
      '</td><td>' + esc(q.source) + '</td><td>' + esc(q.response) + '</td><td><details><summary class="muted">показать</summary><pre>' +
      esc(q.prompt) + '</pre></details></td></tr>'
    ).join('');
  });
}
loadConfig(); loadMemory(); loadRequests();
setInterval(loadRequests, 4000); setInterval(loadMemory, 8000);
</script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _send_bytes(self, code: int, payload: bytes, content_type: str) -> None:
        try:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            # Keep-alive для persistent-клиента DLL: закрываем соединение только
            # если клиент сам попросил Connection: close.
            if self.headers.get("Connection", "").lower() == "close":
                self.send_header("Connection", "close")
                self.close_connection = True
            self.end_headers()
            self.wfile.write(payload)
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError, OSError):
            # Игра закрыла сокет по таймауту — это штатная ситуация.
            self.close_connection = True

    def _send(self, code: int, text: str) -> None:
        self._send_bytes(code, (text or "").encode("utf-8", errors="replace"),
                         "text/plain; charset=utf-8")

    def _send_json(self, code: int, obj) -> None:
        payload = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self._send_bytes(code, payload, "application/json; charset=utf-8")

    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            self._send_bytes(200, DASHBOARD_HTML.encode("utf-8"), "text/html; charset=utf-8")
            return
        if path == "/api/requests":
            with REQUEST_LOCK:
                self._send_json(200, list(REQUESTS))
            return
        if path == "/api/memory":
            self._send_json(200, list_npc_memories())
            return
        if path == "/api/actions":
            with ACTION_LOG_LOCK:
                self._send_json(200, list(LAST_ACTIONS))
            return
        if path == "/api/roadmap":
            self._send_json(200, list(ACTION_ROADMAP))
            return
        if path == "/api/config":
            self._send_json(200, public_config())
            return
        if self.path.startswith("/health"):
            fallback = CONFIG.get("fallback")
            info = {
                "ok": True,
                "provider": CONFIG["provider"],
                "model": CONFIG["model"],
                "has_key": bool(CONFIG.get("api_key")),
                "fallback": None if not isinstance(fallback, dict) else {
                    "enabled": bool(fallback.get("enabled", True)),
                    "provider": fallback.get("provider"),
                    "model": fallback.get("model"),
                    "has_key": bool(fallback.get("api_key")),
                },
            }
            self._send(200, json.dumps(info, ensure_ascii=False))
        else:
            self._send(404, "not found")

    def do_POST(self) -> None:  # noqa: N802
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length < 0 or length > 128 * 1024:
                self._send(400, "")
                return
            body = self.rfile.read(length).decode("utf-8", errors="replace") if length else ""
        except (ValueError, OSError):
            self._send(400, "")
            return

        if self.path.startswith("/api/config"):
            try:
                payload = json.loads(body or "{}")
                self._send_json(200, update_runtime_config(payload))
            except (ValueError, json.JSONDecodeError) as exc:
                self._send_json(400, {"error": str(exc)})
            except Exception as exc:  # noqa: BLE001
                _log(f"ошибка сохранения настроек: {exc}")
                self._send_json(500, {"error": "не удалось сохранить настройки"})
            return
        if self.path.startswith("/ping"):
            self._send(200, "pong")
            return
        if self.path.startswith("/chat"):
            try:
                self._send(200, generate_chat(body))
            except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
                _log("клиент разорвал соединение до отправки ответа (таймаут DLL)")
            except Exception as exc:  # noqa: BLE001
                _log(f"ошибка чата: {exc}\n{traceback.format_exc(limit=3)}")
                try:
                    self._send(200, "")
                except Exception:
                    pass
            return
        if self.path.startswith("/decide"):
            try:
                self._send(200, generate_decision(body))
            except Exception as exc:  # noqa: BLE001
                _log(f"ошибка решения: {exc}\n{traceback.format_exc(limit=3)}")
                self._send(200, json.dumps(_decision_fallback({}), ensure_ascii=False))
            return
        if self.path.startswith("/action_next"):
            try:
                self._send(200, action_next(body))
            except Exception as exc:  # noqa: BLE001
                _log(f"ошибка action_next: {exc}\n{traceback.format_exc(limit=3)}")
                self._send(200, "NONE")
            return
        if self.path.startswith("/action_ack"):
            try:
                self._send(200, action_ack(body))
            except Exception as exc:  # noqa: BLE001
                _log(f"ошибка action_ack: {exc}\n{traceback.format_exc(limit=3)}")
                self._send(200, "ERR")
            return
        if not self.path.startswith("/talk"):
            self._send(404, "")
            return

        try:
            self._send(200, generate(body))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:400]
            _log(f"HTTP {exc.code} от провайдера: {detail}")
            self._send(200, "")
        except Exception as exc:  # noqa: BLE001
            _log(f"ошибка генерации: {exc}\n{traceback.format_exc(limit=3)}")
            self._send(200, "")

    def log_message(self, fmt: str, *args) -> None:
        return


SELFTEST_CONTEXTS = [
    # пират вымогает деньги
    "who=Пиратский корвет Чёрная Звезда;type=PirateCorvette;own=7;race=2;talk=0;ai=1;"
    "star=Радон;money=1500;p_name=Джейк;turn=120;p_money=8000;p_free=40",
    # игрок сам окликнул торговца (talk намеренно устаревший — агент должен его игнорировать)
    "who=Торговый транспорт Тихий Порт;type=TransportGalleon;own=2;race=2;talk=3;ai=0;"
    "star=Соларис;money=42000;p_name=Джейк;turn=120;p_money=8000;p_free=40",
    # малок объявляет атаку
    "who=Малокский фрегат Кровавый Клык;type=MalocFrigate;own=0;race=0;talk=3;ai=1;"
    "star=Таркан;money=900;p_name=Джейк;turn=120;p_money=8000;p_free=40",
]


def selftest() -> int:
    global CONFIG
    CONFIG = load_config()
    if CONFIG["provider"] != "mock" and not CONFIG.get("api_key"):
        print("ключ не задан — прогоняю на заглушках")
        CONFIG["provider"] = "mock"
    for ctx in SELFTEST_CONTEXTS:
        print("\n--- контекст ---")
        print(build_prompt(parse_context(ctx)))
        print("--- реплика ---")
        print(generate(ctx) or "<пусто>")
    return 0


def main() -> int:
    global CONFIG
    CONFIG = load_config()

    if CONFIG["provider"] != "mock" and not CONFIG.get("api_key"):
        _log("ВНИМАНИЕ: API-ключ не задан. Задай ключ в .env "
             "(пример: .env.example) или в переменной окружения провайдера. "
             "Пока отвечаю заглушками.")
        CONFIG["provider"] = "mock"

    port = int(CONFIG.get("port", 8765))
    start_memory_flusher()
    sector_memory.ensure_memory_file()
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    _log(f"агент слушает 127.0.0.1:{port}, провайдер={CONFIG['provider']}, модель={CONFIG['model']}, "
         f"панель: http://127.0.0.1:{port}/")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        _log("остановлен")
    return 0


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        sys.exit(selftest())
    sys.exit(main())
