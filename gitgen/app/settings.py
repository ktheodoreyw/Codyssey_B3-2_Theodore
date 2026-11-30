"""앱 설정 저장: 최근 프로젝트와 마지막으로 쓴 옵션.

저장하지 않는 것
- API Key (.env 에만 둔다)
- 변경 이유(context), 생성된 문구, diff
- safe-mode 끔 상태: 끈 것을 잊고 쓰지 않도록 앱을 열 때마다 켠 상태로 시작한다.
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import asdict, dataclass, field, fields
from typing import Any, List

MAX_RECENT = 8


@dataclass
class Settings:
    recent: List[str] = field(default_factory=list)
    kind: str = "commit"
    convention: str = ""
    model: str = ""
    temperature: str = ""
    max_tokens: str = ""
    effort: str = ""
    timeout: str = ""
    save_dir: str = ""

    def remember_project(self, path: str) -> None:
        key = os.path.normcase(os.path.abspath(path))
        rest = [p for p in self.recent if os.path.normcase(os.path.abspath(p)) != key]
        self.recent = [path, *rest][:MAX_RECENT]


def settings_path() -> str:
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
    elif sys.platform == "darwin":
        base = os.path.expanduser("~/Library/Application Support")
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(base, "ai-gitgen", "app.json")


def load() -> Settings:
    """설정 파일이 없거나 깨졌으면 기본값을 쓴다(앱이 열리지 않는 일은 없어야 한다)."""
    settings = Settings()
    try:
        with open(settings_path(), encoding="utf-8") as fh:
            data: Any = json.load(fh)
    except (OSError, ValueError):
        return settings
    if not isinstance(data, dict):
        return settings
    for f in fields(Settings):
        value = data.get(f.name)
        if f.name == "recent":
            if isinstance(value, list):
                settings.recent = [p for p in value if isinstance(p, str) and p][:MAX_RECENT]
        elif isinstance(value, str):
            setattr(settings, f.name, value)
    return settings


def save(settings: Settings) -> bool:
    """임시 파일에 쓴 뒤 바꿔치기한다. 저장에 실패해도 앱 사용에는 지장이 없다."""
    path = settings_path()
    tmp = path + ".tmp"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(asdict(settings), fh, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except OSError:
        return False
    return True
