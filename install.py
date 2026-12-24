"""Установка мода AITalk в установленную игру Space Rangers HD.

Что делает:
  1. копирует mod\\DATA и mod\\CFG в <игра>\\Mods\\Tweaks\\AITalk;
  2. один раз делает резервную копию Mods\\ModCFG.txt;
  3. дописывает Tweaks\\AITalk в список CurrentMod (если его там нет).

Повторный запуск безопасен: копирует заново, список не дублирует.

Запуск:  python install.py [--uninstall]
"""

from __future__ import annotations

import shutil
import sys
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
SRC_MOD = HERE / "mod"
GAME = Path(r"C:\GOG Games\Space Rangers HD A War Apart")
MODS_DIR = GAME / "Mods"
MOD_REL = r"Tweaks\AITalk"
TARGET = MODS_DIR / "Tweaks" / "AITalk"
MODCFG = MODS_DIR / "ModCFG.txt"
REPORT = HERE / "build" / "install_report.txt"


def copytree_files(src: Path, dst: Path) -> list[str]:
    copied: list[str] = []
    for item in sorted(src.rglob("*")):
        if not item.is_file():
            continue
        rel = item.relative_to(src)
        out = dst / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(item, out)
        copied.append(str(out))
    return copied


def patch_modcfg(enable: bool) -> str:
    raw = MODCFG.read_text(encoding="ascii")
    backup = MODCFG.with_suffix(".txt.bak-aitalk")
    if not backup.exists():
        shutil.copy2(MODCFG, backup)

    lines = raw.splitlines()
    idx = next((i for i, line in enumerate(lines) if line.startswith("CurrentMod=")), None)
    if idx is None:
        raise SystemExit("в ModCFG.txt нет строки CurrentMod=")

    entries = [part.strip() for part in lines[idx][len("CurrentMod="):].split(",") if part.strip()]
    present = MOD_REL in entries
    if enable and present:
        return "уже включён в ModCFG, ничего не менял"
    if not enable and not present:
        return "в ModCFG не было, снимать нечего"

    if enable:
        entries.append(MOD_REL)
    else:
        entries = [e for e in entries if e != MOD_REL]

    lines[idx] = "CurrentMod=" + ", ".join(entries)
    MODCFG.write_text("\r\n".join(lines) + "\r\n", encoding="ascii", newline="")
    return "добавил Tweaks\\AITalk в ModCFG" if enable else "убрал Tweaks\\AITalk из ModCFG"


def main() -> int:
    uninstall = "--uninstall" in sys.argv
    log: list[str] = []

    if not GAME.exists():
        raise SystemExit(f"не нашёл игру: {GAME}")
    log.append(f"игра: {GAME}")

    if uninstall:
        if TARGET.exists():
            shutil.rmtree(TARGET)
            log.append(f"удалён мод: {TARGET}")
        log.append(patch_modcfg(False))
    else:
        if not (SRC_MOD / "DATA").exists():
            raise SystemExit("нет собранных файлов мода: запусти build_script.py и build.ps1")

        TARGET.mkdir(parents=True, exist_ok=True)
        copied = copytree_files(SRC_MOD / "DATA", TARGET / "DATA")
        copied += copytree_files(SRC_MOD / "CFG", TARGET / "CFG")
        # Манифест: без него движок мод не поднимает.
        manifest = SRC_MOD / "ModuleInfo.txt"
        if not manifest.exists():
            raise SystemExit("нет mod\\ModuleInfo.txt — запусти src\\build_moduleinfo.py")
        shutil.copy2(manifest, TARGET / "ModuleInfo.txt")
        copied.append(str(TARGET / "ModuleInfo.txt"))
        log.append(f"скопировано файлов: {len(copied)}")
        for path in copied:
            log.append("  " + path)
        log.append(patch_modcfg(True))

    log.append("резервная копия ModCFG: " + str(MODCFG.with_suffix(".txt.bak-aitalk")))
    log.append("откат: python install.py --uninstall")

    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text("\n".join(log) + "\n", encoding="utf-8")
    print(REPORT)
    return 0


if __name__ == "__main__":
    sys.exit(main())
