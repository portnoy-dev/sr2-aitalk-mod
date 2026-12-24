"""Собирает MOD-скрипт AITalk: RSON -> .scr через SRHD-XenoModKit.

RSON — JSON-проект редактора RScript. Рисовать граф руками не нужно: берём
рабочий скелет (глобальный мод-скрипт UtilityFunctionsPack) и перекладываем из
него объекты «звезда/планета/корабль/группа/состояние», добавляя свои переменные
и блоки кода.

Важные ограничения формата (проверено валидатором ModKit):
  * идентификаторы узлов "#" обязаны быть плотными: 0..N-1 без дырок;
  * ссылки вроде "+Planet"/"+Star" задаются именем объекта.

Ключевое: блок с Code.Type == "DialogBegin" исполняется движком в момент сборки
диалога с кораблём (fTalk.pas -> TfTalk.BuildStandardChoices -> RunDialogCode).
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent                            # sr-ai-talk/
PYTHON = Path(r"C:\Users\asus\AppData\Local\Temp\opencode\py312\python.exe")
TOOLS_ROOT = Path(r"C:\Users\asus\AppData\Local\Temp\opencode")
MODKIT = TOOLS_ROOT / "srhd-xenomodkit"
SKELETON = HERE / "script" / "skeleton.rson"
BUILD = ROOT / "build"
SCR_OUT = ROOT / "mod" / "DATA" / "Script" / "Mod_AITalk.scr"

SCRIPT_NAME = "Mod_AITalk"

INIT_CODE = [
    "// AITalk: подключаем нативную библиотеку моста к ИИ-агенту.",
    "// ImportAll забирает все функции, объявленные в CFG-блоке ScriptLibs.AITalk.",
    "ImportAll('AITalk');",
    "",
    "// Пустая строка нужна для сравнений внутри диалогового кода.",
    "Empty = '';",
]

DIALOG_NAME = "AITalk"
CHAT_BUTTON = "- Сказать своё..."
CHAT_BUTTON_MORE = "- Сказать ещё..."

DIALOG_CODE = [
    "// AITalk: подмена приветствия корабля живой репликой от LLM и показ чата.",
    "// Вызывается движком при каждой сборке диалога (BuildStandardChoices),",
    "// в том числе повторно после каждого выбранного ответа и после чата.",
    "// Защита от дублей экземпляров: после загрузки сейва с уже сохранённым",
    "// скриптом движок поднимает второй экземпляр. Работает только активный",
    "// экземпляр (на который указывает движок), дубликат молчит.",
    "if(Stamp == 0) Stamp = LLM_NewStamp();",
    "int active_stamp = GetValueFromScript('Mod_AITalk', 'Stamp');",
    "if(active_stamp == Stamp)",
    "{",
    "cur_ship = GetTalkShip();",
    "if(cur_ship)",
    "{",
    "    // Чат привязан к кораблю: при смене собеседника лента сбрасывается.",
    "    if(ChatShip != Id(cur_ship))",
    "    {",
    "        ChatActive = 0;",
    "        ChatText = '';",
    "        ChatFailed = 0;",
    "    }",
    "    if(ChatActive == 1)",
    "    {",
    "        // Лента беседы после чата. Показываем её только в этой сборке:",
    "        // флаг сбрасывается, чтобы при следующем открытии диалога снова",
    "        // показать свежее приветствие, а не старую переписку.",
    "        AddDialogInject('" + DIALOG_NAME + "', ChatText, '', 1000, 1);",
    "        AddDialogInject('" + DIALOG_NAME + "', '', '" + CHAT_BUTTON + "', 1000, 0);",
    "        ChatActive = 0;",
    "    }",
    "    else",
    "    {",
    "        // Name() даёт локализованное имя с классом: «Пиратский корвет Чёрная Звезда».",
    "        // ctx пересобирается с нуля: переменные скрипта живут между вызовами.",
    "        ctx = 'who=' + Name(cur_ship);",
    "        ctx = ctx + ';type=' + ShipType(cur_ship);",
    "        ctx = ctx + ';own=' + ShipOwner(cur_ship);",
    "        ctx = ctx + ';race=' + ShipPilotRace(cur_ship);",
    "        ctx = ctx + ';money=' + ShipMoney(cur_ship);",
    "        ctx = ctx + ';star=' + StarName(ShipStar(cur_ship));",
    "        // TalkByAI() = 1, если разговор начал корабль (вымогательство, ультиматум).",
    "        ctx = ctx + ';ai=' + TalkByAI();",
    "        ctx = ctx + ';talk=' + GetTalkType();",
    "        ctx = ctx + ';turn=' + CurTurn();",
    "        ctx = ctx + ';p_name=' + Name(Player());",
    "        ctx = ctx + ';p_type=' + ShipType(Player());",
    "        ctx = ctx + ';hull=' + HullHP(cur_ship);",
    "        ctx = ctx + ';speed=' + ShipSpeed(cur_ship);",
    "        ctx = ctx + ';weapons=' + ShipCntWeapon(cur_ship);",
    "        ctx = ctx + ';rel=' + RelationToShip(cur_ship, Player());",
    "        ctx = ctx + ';dist=' + Dist(cur_ship, Player());",
    "        ctx = ctx + ';p_race=' + ShipPilotRace(Player());",
    "        ctx = ctx + ';p_money=' + ShipMoney(Player());",
    "        ctx = ctx + ';p_free=' + ShipFreeSpace(Player());",
    "        // Корпус игрока: в скриптовом API есть только текущие HP, без максимума.",
    "        ctx = ctx + ';p_hull=' + HullHP(Player());",
    "",
    "        // LLM_Ask заодно запоминает ctx в DLL для последующего LLM_Chat.",
    "        reply = LLM_Ask(ctx);",
    "        // 1000 = высокий приоритет, 1 = заменить приветствие, а не дописать.",
    "        // Если агент не ответил за wait_ms — пустая строка, остаётся штатная фраза.",
    "        if(reply != Empty) AddDialogInject('" + DIALOG_NAME + "', reply, '', 1000, 1);",
    "        // Кнопка чата: движок вызовет TDialog " + DIALOG_NAME + " по имени.",
    "        AddDialogInject('" + DIALOG_NAME + "', '', '" + CHAT_BUTTON + "', 1000, 0);",
    "        // Очередь действий: скрипт забирает ровно один pending-тег для этого",
    "        // NPC (LLM_Action -> POST /action_next), исполняет ветку и подтверждает",
    "        // результат (LLM_Ack -> POST /action_ack). Повторно тег не выдаётся.",
    "        action = LLM_Action(ctx);",
    "        if(action == 'ATTACK')",
    "        {",
    "            ShipSetBad(cur_ship, Player());",
    "            LLM_Ack('1:attack_set_bad');",
    "        }",
    "        else if(action == 'ESCAPE')",
    "        {",
    "            // Ищем ближайшую соседнюю звезду (в списке 0 — текущая звезда).",
    "            act_star = ShipStar(cur_ship);",
    "            act_near = 0;",
    "            if(act_star)",
    "            {",
    "                for(act_i = 1; act_i < GalaxyStars(); act_i = act_i + 1)",
    "                {",
    "                    if(act_near == 0)",
    "                    {",
    "                        act_cand = StarNearbyStars(act_star, act_i);",
    "                        if(act_cand && act_cand != act_star) act_near = act_cand;",
    "                    }",
    "                }",
    "            }",
    "            if(act_near)",
    "            {",
    "                OrderJump(cur_ship, act_near, 1);",
    "                LLM_Ack('1:order_jump');",
    "            }",
    "            else",
    "            {",
    "                LLM_Ack('0:no_jump_target');",
    "            }",
    "        }",
    "        else if(action == 'BRIBE_ASK')",
    "        {",
    "            act_pm = ShipMoney(Player());",
    "            if(act_pm < 100)",
    "            {",
    "                LLM_Ack('0:not_enough_money');",
    "            }",
    "            else",
    "            {",
    "                act_cm = ShipMoney(cur_ship);",
    "                ShipMoney(Player(), act_pm - 100);",
    "                ShipMoney(cur_ship, act_cm + 100);",
    "                LLM_Ack('1:bribe_100');",
    "            }",
    "        }",
    "        else if(action == 'TRADE')",
    "        {",
    "            // Торговое окно из DialogBegin скриптом не открывается.",
    "            LLM_Ack('0:trade_open_unreachable_from_script');",
    "        }",
    "        else if(action == 'HANGUP')",
    "        {",
    "            // DAnswer('exit~...') реально добавляет выбор «выйти» только в",
    "            // космосе: не в доке (GetShipRuins(Player()) == 0) и не на планете.",
    "            if(ShipInPlanet(Player(), 0) == 1 && GetShipRuins(Player()) == 0)",
    "            {",
    "                DAnswer('exit~Закончить разговор');",
    "                LLM_Ack('1:exit_choice_added');",
    "            }",
    "            else",
    "            {",
    "                LLM_Ack('0:exit_choice_not_added');",
    "            }",
    "        }",
    "    }",
    "}",
    "}",
]

# Код TDialog AITalk. Запускается движком из RunInjectedAnswer ->
# CallDialogByVariable('AITalk'). Обработчик не двигает ScriptDialogIndex
# (никаких DChange/DText), поэтому RunInjectedAnswer затем зовёт
# BuildStandardChoices, где DIALOG_CODE покажет ChatText и кнопку снова.
#
# Ввод — штатный TextBox движка (модальное окно поверх игры, рисуется
# самой игрой): работает в полноэкранном режиме и не требует WinAPI-окна.
HANDLER_CODE = [
    "// AITalk: ввод реплики игрока и получение ответа корабля.",
    "dword talk_ship = GetTalkShip();",
    "str user_msg = TextBox('Сказать пилоту корабля:', '', 180);",
    "str transcript = '';",
    "if(talk_ship)",
    "{",
    "    if(user_msg != Empty)",
    "    {",
    "        ChatFailed = 0;",
    "        transcript = LLM_Chat(user_msg);",
    "        if(transcript != Empty)",
    "        {",
    "            ChatText = transcript;",
    "            ChatFailed = 0;",
    "        }",
    "        else",
    "        {",
    "            // Агент не ответил (таймаут/сеть): оставляем ленту на месте",
    "            // и один раз дописываем пометку, чтобы игрок видел результат.",
    "            if(ChatFailed == 0)",
    "            {",
    "                if(ChatText != Empty)",
    "                {",
    "                    ChatText = ChatText + ' Корабль не ответил. Нажми «- Сказать ещё...».';",
    "                }",
    "                else",
    "                {",
    "                                            ChatText = 'Корабль не ответил. Нажми «- Сказать ещё...».';",
    "                }",
    "                ChatFailed = 1;",
    "            }",
    "        }",
    "        ChatActive = 1;",
    "        ChatShip = Id(talk_ship);",
    "    }",
    "    else",
    "    {",
    "        // Игрок отменил ввод (Esc): возвращаем прежнюю ленту, если она была.",
    "        if(ChatText != Empty)",
    "        {",
    "            ChatActive = 1;",
    "            ChatShip = Id(talk_ship);",
    "        }",
    "    }",
    "}",
]

VARIABLES = [
    # Глобальные (Init-область): их видит и DialogBegin, и код TDialog-обработчика.
    # Stamp — переменная инстанса (Global=False): лежит в InitCode.LocalVar,
    # её видит GetValueFromScript('Mod_AITalk', 'Stamp').
    ("Stamp", "Int", "0", False),
    ("ChatShip", "Dword", "0", True),
    ("ChatActive", "Int", "0", True),
    ("ChatFailed", "Int", "0", True),
    ("ChatText", "Str", "", True),
    ("Empty", "Str", "", True),
    # Локальные диалогового кода.
    ("cur_ship", "Dword", "0", False),
    ("ctx", "Str", "", False),
    ("reply", "Str", "", False),
    ("action", "Str", "", False),
    ("act_star", "Dword", "0", False),
    ("act_near", "Dword", "0", False),
    ("act_cand", "Dword", "0", False),
    ("act_i", "Int", "0", False),
    ("act_pm", "Int", "0", False),
    ("act_cm", "Int", "0", False),
]


def pick(skeleton_obj: dict, key: str, name: str | None = None) -> dict:
    for item in skeleton_obj.get(key, []):
        if name is None or item.get("Name") == name:
            return dict(item)
    raise SystemExit(f"в скелете нет объекта {key}/{name}")


def build_rson() -> Path:
    data = json.loads(SKELETON.read_text(encoding="utf-8-sig"))
    sk = data["Visual.Objects"][0]

    star = pick(sk, "Stars", "InitStar")
    planet = pick(sk, "Planets", "InitPlanet")
    ship = pick(sk, "Ships")
    group = pick(sk, "Groups", "PlayerGroup")
    state = pick(sk, "States", "PlayerState")

    objects_rson = [
        {
            "Type": "TVar",
            "Name": name,
            "Pos.x": 0,
            "Pos.y": 0,
            "Parent": -1,
            "#": 0,
            "Var.Type": vtype,
            "Init": init,
            "Global": is_global,
        }
        for name, vtype, init, is_global in VARIABLES
    ]
    objects_rson += [star, ship, planet, group, state]
    init_obj = {"Type": "Top", "Name": "", "Pos.x": 0, "Pos.y": 300, "Parent": -1,
                "Code.Type": "Init", "Code": INIT_CODE}
    begin_obj = {"Type": "Top", "Name": "", "Pos.x": 60, "Pos.y": 300, "Parent": -1,
                 "Code.Type": "DialogBegin", "Code": DIALOG_CODE}
    handler_obj = {"Type": "Top", "Name": "AITalkHandler", "Pos.x": 120, "Pos.y": 300,
                   "Parent": -1, "Code.Type": "Turn", "Code": HANDLER_CODE}
    dialog_obj = {"Type": "TDialog", "Name": DIALOG_NAME, "Pos.x": 120, "Pos.y": 240,
                  "Parent": -1}
    objects_rson += [init_obj, begin_obj, handler_obj, dialog_obj]

    for idx, item in enumerate(objects_rson):
        item["#"] = idx

    # Графовые связи обязаны совпадать с полями "+Star"/"+Planet"/"+State",
    # иначе валидатор ReScript ругается на «связь с несуществующим объектом».
    # Индексы считаем от фактического порядка, а не хардкодом: количество
    # переменных меняется, и прибитые номера ломают проверку.
    n = len(VARIABLES)
    star_idx, ship_idx, planet_idx, group_idx, state_idx = (
        n, n + 1, n + 2, n + 3, n + 4,
    )
    handler_idx = n + 7
    dialog_idx = n + 8
    links = [
        {"Type": "TGraphLink", "Begin": ship_idx, "End": star_idx, "Nom": 0, "Arrow": True},
        {"Type": "TGraphLink", "Begin": planet_idx, "End": star_idx, "Nom": 0, "Arrow": True},
        {"Type": "TGraphLink", "Begin": group_idx, "End": planet_idx, "Nom": 0, "Arrow": True},
        {"Type": "TGraphLink", "Begin": group_idx, "End": state_idx, "Nom": 0, "Arrow": True},
        # TDialog -> объект с кодом обработчика: именно эту связь RScript
        # кладёт в SCR как код диалога, а CallDialogByVariable находит по имени.
        {"Type": "TGraphLink", "Begin": dialog_idx, "End": handler_idx, "Nom": 0, "Arrow": True},
    ]

    data["ScriptName"] = SCRIPT_NAME
    data["Visual.Links"] = links
    data["Rect.Text"] = []
    data["Visual.Objects"] = [{
        "ConstellationCount": sk.get("ConstellationCount", 0),
        "DialogAnswers": [], "DialogMessages": [], "Dialogs": [dialog_obj],
        "Groups": [group],
        "Items": [],
        "Operations": [init_obj, begin_obj, handler_obj],
        "Places": [],
        "Planets": [planet],
        "Ships": [ship],
        "Stars": [star],
        "States": [state],
        "Variables": objects_rson[:len(VARIABLES)],
    }]

    BUILD.mkdir(parents=True, exist_ok=True)
    out = BUILD / "Mod_AITalk.rson"
    out.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    return out


def compile_scr(rson: Path) -> None:
    """Собирает .scr через SRHD-XenoModKit: он знает правильную обвязку RScript CLI."""
    SCR_OUT.parent.mkdir(parents=True, exist_ok=True)
    txt = BUILD / "Mod_AITalk.lang.txt"
    cmd = [
        str(PYTHON), "-B", str(MODKIT / "srhd.py"), "script", "build", str(rson),
        "--scr", str(SCR_OUT),
        "--lang", str(txt),
        "--overwrite",
        "--tools-root", str(TOOLS_ROOT),
        # Осознанные исключения линтера, см. пояснения в README:
        #  * LLM_Ask — своя функция из ScriptLibs, линтер про мод-DLL не знает;
        #  * DialogName у AddDialogInject в обычном диалоге не матчится движком;
        #  * cur_ship — временная переменная на один вызов, а не сохраняемый хэндл.
        "--allow", "runtime-unresolved-user-function",
        "--allow", "dialog-inject-target-missing",
        "--allow", "runtime-persistent-world-object-handle",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                          cwd=str(MODKIT))
    print(proc.stdout.strip()[:3000])
    if proc.stderr.strip():
        print("stderr:", proc.stderr.strip()[:3000])
    if proc.returncode != 0 or not SCR_OUT.exists():
        sys.exit("сборка .scr не удалась")
    print("scr:", SCR_OUT, SCR_OUT.stat().st_size, "bytes")


def main() -> None:
    rson = build_rson()
    print("rson:", rson)
    compile_scr(rson)


if __name__ == "__main__":
    main()
