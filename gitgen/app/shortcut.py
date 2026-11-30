"""Windows 바탕화면 바로가기 만들기.

바로가기는 콘솔 창이 뜨지 않는 pythonw.exe 로 `main.py app` 을 실행한다.
만들 때 쓴 파이썬(패키지가 설치된 파이썬)을 그대로 가리킨다.
"""

from __future__ import annotations

import os
import subprocess
import sys
from typing import Optional

from .. import config

NAME = "ai-gitgen"

# 값은 환경변수로 넘긴다. 경로에 따옴표·공백·한글이 있어도 스크립트 문법과 섞이지 않는다.
_SCRIPT = """
$ErrorActionPreference = 'Stop'
$folder = $env:AIGITGEN_LNK_DIR
if (-not $folder) { $folder = [Environment]::GetFolderPath('Desktop') }
$path = Join-Path $folder ($env:AIGITGEN_LNK_NAME + '.lnk')
$lnk = (New-Object -ComObject WScript.Shell).CreateShortcut($path)
$lnk.TargetPath = $env:AIGITGEN_LNK_TARGET
$lnk.Arguments = $env:AIGITGEN_LNK_ARGS
$lnk.WorkingDirectory = $env:AIGITGEN_LNK_CWD
$lnk.IconLocation = $env:AIGITGEN_LNK_ICON
$lnk.Description = 'ai-gitgen - commit / PR draft'
$lnk.Save()
[Console]::OutputEncoding = [Text.UTF8Encoding]::new()
[Console]::Out.Write($path)
"""


class ShortcutError(Exception):
    """바로가기를 만들 수 없을 때."""


def gui_python() -> str:
    """콘솔 창 없이 실행되는 파이썬(pythonw.exe). 없으면 지금 쓰는 파이썬."""
    candidate = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    return candidate if os.path.isfile(candidate) else sys.executable


def create_desktop_shortcut(folder: Optional[str] = None) -> str:
    """바로가기를 만들고 경로를 돌려준다. folder 를 주지 않으면 바탕화면에 만든다(같은 이름은 덮어씀)."""
    if sys.platform != "win32":
        raise ShortcutError("바탕화면 바로가기는 Windows 에서만 만들 수 있습니다. `python main.py app` 으로 실행하세요.")
    from . import ASSETS_DIR

    env = dict(os.environ)
    env.update(
        {
            "AIGITGEN_LNK_DIR": folder or "",
            "AIGITGEN_LNK_NAME": NAME,
            "AIGITGEN_LNK_TARGET": gui_python(),
            "AIGITGEN_LNK_ARGS": f'"{os.path.join(config.PROJECT_DIR, "main.py")}" app',
            "AIGITGEN_LNK_CWD": config.PROJECT_DIR,
            "AIGITGEN_LNK_ICON": os.path.join(ASSETS_DIR, "ai-gitgen.ico"),
        }
    )
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", _SCRIPT],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=60,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ShortcutError(f"바로가기를 만들지 못했습니다. ({type(exc).__name__})") from exc
    path = proc.stdout.decode("utf-8", errors="replace").lstrip("﻿").strip()
    if proc.returncode != 0 or not os.path.isfile(path):
        raise ShortcutError("바로가기를 만들지 못했습니다. 바탕화면 폴더에 쓸 수 있는지 확인하세요.")
    return path
