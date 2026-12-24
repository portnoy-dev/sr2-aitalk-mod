"""Генерирует mod\\ModuleInfo.txt — манифест мода.

Без этого файла движок мод не поднимает вообще: он читает ModuleInfo.txt при
сканировании папки Mods, и мод, у которого его нет, просто пропускается
(симптом — игра запускается, но наши функции не работают).

Формат: UTF-16 с BOM, строки "Ключ=Значение", между блоками пустая строка.
Так же оформлены все рабочие моды (UtilityFunctionsPack, ExpAutoSearch).
"""

from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE.parent / "mod" / "ModuleInfo.txt"

FIELDS = [
    ("Name", "AITalk"),
    ("Author", "Lee Cooper"),
    ("Conflict", ""),
    ("Dependence", ""),
    ("Priority", "1"),
    ("Section", "Твики"),
    ("SectionEng", "Tweaks"),
    ("Languages", "Rus,Eng"),
    ("", ""),
    ("SmallDescription", "Живые реплики кораблей вместо шаблонных фраз"),
    ("FullDescription",
     "Корабли в космосе говорят своими словами: локальный ИИ-агент генерирует "
     "реплику по фракции, классу корабля, системе и ситуации встречи "
     "(вымогательство, атака, перемирие). В диалоге есть кнопка, чтобы ответить "
     "вручную и продолжить беседу."),
    ("", ""),
    ("SmallDescriptionEng", "Ships greet you in their own words instead of canned lines"),
    ("FullDescriptionEng",
     "Ships talk with generated lines based on their faction, hull class, star "
     "system and the situation (extortion, attack, truce). A dialog button lets "
     "you type a reply and keep the conversation going."),
]


def main() -> int:
    lines: list[str] = []
    for key, value in FIELDS:
        lines.append(f"{key}={value}" if key else "")
    text = "\r\n".join(lines) + "\r\n"

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(text, encoding="utf-16", newline="")
    print(f"{OUT}: {OUT.stat().st_size} bytes")
    return 0


if __name__ == "__main__":
    sys.exit(main())
