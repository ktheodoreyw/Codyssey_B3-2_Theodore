"""데스크톱 앱 (추가 보완 사항 3: 앱으로 사용할 수 있게끔 제작하기).

CLI 와 같은 기능을 창에서 쓴다. 웹 화면이 아니라 파이썬 표준 라이브러리 tkinter 로 만든 창이며,
터미널에서 `python main.py app` 으로 열거나 ai-gitgen.bat / 바탕화면 바로가기를 더블클릭해 연다.

  service.py  : 화면과 무관한 로직 (옵션 → CLI 인자, generate() 실행, API Key 저장, 재검증)
  settings.py : 최근 프로젝트와 마지막 옵션 저장 (API Key·변경 내용은 저장하지 않음)
  shortcut.py : Windows 바탕화면 바로가기
  window.py   : tkinter 화면
"""

from __future__ import annotations

import os
import sys
from typing import Optional

from .. import config, console

ASSETS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets")


def launch(project: Optional[str] = None, install_shortcut: bool = False) -> int:
    """앱을 연다. 종료 코드를 돌려준다(0: 정상, 1: 열 수 없음)."""
    if install_shortcut:
        from .shortcut import ShortcutError, create_desktop_shortcut

        try:
            path = create_desktop_shortcut()
        except ShortcutError as exc:
            return _fail(str(exc))
        console.done(f"바탕화면 바로가기를 만들었습니다: {path}")
        return 0

    try:
        import tkinter
    except ImportError:
        return _fail(
            "이 파이썬에는 tkinter 가 없어 앱을 열 수 없습니다. 같은 기능을 CLI(commit/pr/all)로 쓸 수 있습니다.\n"
            "Ubuntu/Debian: sudo apt install python3-tk   |   macOS(Homebrew): brew install python-tk"
        )

    from . import settings, window

    if project is not None:
        project = os.path.abspath(os.path.expanduser(project))
        if not os.path.isdir(project):
            return _fail(f"프로젝트 폴더를 찾을 수 없습니다: {project}")
    try:
        return window.run(choose_start_project(project, os.getcwd(), settings.load().recent))
    except tkinter.TclError as exc:
        return _fail(f"창을 열 수 없습니다. 화면(디스플레이)이 있는 환경에서 실행하세요. ({exc})")
    except Exception as exc:  # 콘솔 없이 실행했을 때도 오류가 조용히 사라지지 않게 한다
        return _fail(f"앱을 여는 중 예상하지 못한 오류가 발생했습니다: {type(exc).__name__}: {exc}")


def _fail(message: str) -> int:
    """오류를 알린다. 콘솔 없이 실행한 경우(바로가기, pythonw)에는 터미널 대신 알림 창으로 보여 준다."""
    console.error(message)
    if sys.stderr is None:
        try:
            from tkinter import messagebox

            messagebox.showerror("ai-gitgen", message)
        except Exception:  # 창도 띄울 수 없는 환경이면 더 할 수 있는 일이 없다
            pass
    return 1


def choose_start_project(explicit: Optional[str], cwd: str, recent: "list[str]") -> str:
    """처음에 열 프로젝트: --project → 현재 폴더(Git 루트일 때) → 최근에 연 폴더.

    바로가기·bat 은 ai-gitgen 폴더에서 실행되므로, 그때는 최근에 연 폴더를 먼저 연다.
    """
    if explicit:
        return explicit
    existing = [p for p in recent if os.path.isdir(p)]
    is_tool_dir = os.path.normcase(os.path.abspath(cwd)) == os.path.normcase(config.PROJECT_DIR)
    if os.path.exists(os.path.join(cwd, ".git")) and not (is_tool_dir and existing):
        return os.path.abspath(cwd)
    return existing[0] if existing else ""
