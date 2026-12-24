"""Собирает CFG-файлы мода: src\\cfg\\*.txt -> mod\\CFG\\*.dat.

Main.dat     — блок ScriptLibs: какие нативные функции отдаёт AITalk.dll.
CacheData.dat — список скриптов мода: движок подхватывает Mod_AITalk.scr.

Кодировщик берём из SRHD-XenoModKit: он проверяет дерево блоков и пишет
ровно тот формат, который читает движок.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
PYTHON = Path(r"C:\Users\asus\AppData\Local\Temp\opencode\py312\python.exe")
TOOLS_ROOT = Path(r"C:\Users\asus\AppData\Local\Temp\opencode")
MODKIT = TOOLS_ROOT / "srhd-xenomodkit"

FILES = [("Main.txt", "Main.dat"), ("CacheData.txt", "CacheData.dat")]


def main() -> int:
    out_dir = ROOT / "mod" / "CFG"
    out_dir.mkdir(parents=True, exist_ok=True)

    for src_name, dst_name in FILES:
        src = HERE / "cfg" / src_name
        dst = out_dir / dst_name
        cmd = [
            str(PYTHON), "-B", str(MODKIT / "srhd.py"), "dat", "encode",
            str(src), str(dst), "--overwrite",
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", cwd=str(MODKIT))
        print(proc.stdout.strip()[:600])
        if proc.stderr.strip():
            print("stderr:", proc.stderr.strip()[:600])
        if proc.returncode != 0 or not dst.exists():
            print(f"не собрался {dst_name}")
            return 1
        print(f"{dst_name}: {dst.stat().st_size} bytes")
    return 0


if __name__ == "__main__":
    sys.exit(main())
