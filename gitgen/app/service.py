"""앱의 화면과 무관한 로직.

앱은 기능을 새로 구현하지 않는다. 화면에서 고른 값을 CLI 인자로 바꿔 같은 파서로 검사하고,
같은 cli.generate() 를 실행한다. 그래서 CLI 와 앱의 결과·검증 규칙이 항상 같다.

  AppOptions ──to_argv──▶ ["commit", "--temperature=0.2", ...] ──파서──▶ args ──generate──▶ Outcome

tkinter 를 쓰지 않으므로 화면 없이 테스트할 수 있다.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import threading
from dataclasses import dataclass, field
from typing import Callable, Dict, Iterator, List, Optional

from .. import cli, config, console
from ..ai_client import AIClientError, api_key_problem, get_api_key
from ..convention import ConventionError, load_convention
from ..env_loader import load_env_file
from ..formatter import (
    WARN,
    Check,
    validate_commit_conv,
    validate_commit_text,
    validate_pr,
    validate_pr_conv,
)
from ..git_collector import GitError, collect_status, ensure_repo_root
from ..safe_mode import mask_output
from ..safe_policy import PolicyError

KINDS = ("commit", "pr", "all")
COMMIT, PR_TITLE, PR_BODY = "Commit Message", "PR Title", "PR Body"  # Outcome.texts 의 키

LogSink = Callable[[str, str], None]


class AppError(Exception):
    """화면에 그대로 보여 줄 오류."""

    def __init__(self, title: str, message: str, *, kind: str = "error", attempts: int = 0) -> None:
        super().__init__(message)
        self.title = title
        self.message = message
        self.kind = kind  # option / project / api_key / api / config / error
        self.attempts = attempts  # 실패하기까지 실제로 보낸 API 요청 횟수


# ---------------------------------------------------------------------------
# 옵션 → CLI 인자
# ---------------------------------------------------------------------------
@dataclass
class AppOptions:
    """화면의 입력값. 숫자도 입력한 글자 그대로 두고, 검사는 CLI 파서에 맡긴다. 빈 값은 기본값을 쓴다."""

    project: str = ""
    kind: str = "commit"
    context: str = ""
    convention: str = ""
    issue: str = ""
    base: str = ""
    safe_mode: bool = True
    model: str = ""
    temperature: str = ""
    max_tokens: str = ""
    effort: str = ""
    timeout: str = ""
    safe_mode_config: str = ""
    max_files: str = ""
    max_lines: str = ""
    max_lines_per_file: str = ""
    mask_patterns: List[str] = field(default_factory=list)
    exclude_files: List[str] = field(default_factory=list)


_API_FLAGS = ("model", "temperature", "max_tokens", "effort", "timeout")
_POLICY_FLAGS = ("safe_mode_config", "max_files", "max_lines", "max_lines_per_file")


def _flags(options: AppOptions, names: "tuple[str, ...]") -> List[str]:
    argv = []
    for name in names:
        value = getattr(options, name).strip()
        if value:
            # '--이름=값' 한 덩어리로 넘겨 '-' 로 시작하는 값도 옵션으로 오해되지 않게 한다.
            argv.append(f"--{name.replace('_', '-')}={value}")
    return argv


def _policy_argv(options: AppOptions) -> List[str]:
    argv = _flags(options, _POLICY_FLAGS)
    argv += [f"--mask-pattern={p.strip()}" for p in options.mask_patterns if p.strip()]
    argv += [f"--exclude-file={p.strip()}" for p in options.exclude_files if p.strip()]
    return argv


def to_argv(options: AppOptions, dry_run: bool = False) -> List[str]:
    """화면의 입력값과 똑같이 동작하는 CLI 인자."""
    if options.kind not in KINDS:
        raise AppError("옵션 오류", f"알 수 없는 작업입니다: {options.kind}", kind="option")
    argv = [options.kind, *_flags(options, _API_FLAGS + ("convention",))]
    if options.kind in ("pr", "all"):
        argv += _flags(options, ("issue", "base"))
    argv += _policy_argv(options)
    if not options.safe_mode:
        argv.append("--no-safe-mode")
    if options.context.strip():
        argv.append(f"--context={options.context.strip()}")
    if dry_run:
        argv.append("--dry-run")
    return argv


class _RaisingParser(argparse.ArgumentParser):
    """오류 때 프로그램을 끝내는 대신 AppError 를 던지는 파서."""

    def error(self, message: str) -> "None":  # type: ignore[override]
        raise AppError("옵션 오류", _readable(message), kind="option")


def _readable(message: str) -> str:
    """'argument --temperature: 숫자가 아닙니다: abc' → '--temperature: 숫자가 아닙니다: abc'"""
    return message[len("argument "):] if message.startswith("argument ") else message


def build_args(argv: List[str]) -> argparse.Namespace:
    return cli.build_parser(_RaisingParser).parse_args(argv)


# ---------------------------------------------------------------------------
# 실행
# ---------------------------------------------------------------------------
_JOB_LOCK = threading.Lock()  # 작업 폴더·환경변수는 프로세스 전체가 공유하므로 한 번에 하나만 실행한다


@contextlib.contextmanager
def _as_cli_process(project: str) -> Iterator[None]:
    """CLI 를 그 폴더에서 새로 실행한 것과 같은 조건(작업 폴더, 환경변수)을 만들고, 끝나면 되돌린다.

    앱은 오래 켜 두므로 .env 에서 불러온 값을 남겨 두면, 나중에 .env 를 고쳐도 예전 값이
    'OS 환경변수'로 취급되어 새 값이 적용되지 않는다. 그래서 실행마다 환경변수를 원래대로 돌린다.
    """
    with _JOB_LOCK:
        cwd = os.getcwd()
        before = dict(os.environ)
        try:
            os.chdir(project)
        except OSError as exc:
            raise AppError("프로젝트 폴더", f"폴더를 열 수 없습니다: {project} ({type(exc).__name__})", kind="project")
        try:
            yield
        finally:
            os.chdir(cwd)
            _restore_env(before)


@contextlib.contextmanager
def _temporary_env() -> Iterator[None]:
    with _JOB_LOCK:
        before = dict(os.environ)
        try:
            yield
        finally:
            _restore_env(before)


def _restore_env(before: Dict[str, str]) -> None:
    for name in set(os.environ) - set(before):
        del os.environ[name]
    for name, value in before.items():
        if os.environ.get(name) != value:
            os.environ[name] = value


@contextlib.contextmanager
def _readable_errors() -> Iterator[None]:
    """CLI 가 종료 코드와 함께 보여 주는 오류를 같은 문구의 AppError 로 바꾼다."""
    try:
        yield
    except AppError:
        raise
    except PolicyError as exc:
        raise AppError("safe-mode 정책 설정 오류", str(exc), kind="config") from exc
    except ConventionError as exc:
        raise AppError("팀 컨벤션 설정 오류", str(exc), kind="config") from exc
    except GitError as exc:
        raise AppError("Git 오류", str(exc), kind="project") from exc
    except cli.ApiKeyError as exc:
        raise AppError("API Key 설정 필요", str(exc), kind="api_key") from exc
    except AIClientError as exc:
        raise AppError("AI API 호출 실패", exc.describe(), kind="api", attempts=exc.attempts) from exc
    except Exception as exc:  # 마지막 안전망: 작업 스레드가 조용히 죽지 않게 한다
        raise AppError("예상하지 못한 오류", f"{type(exc).__name__}: {exc}") from exc


def _require_project(options: AppOptions) -> str:
    project = options.project.strip()
    if not project:
        raise AppError("프로젝트 폴더", "커밋/PR 초안을 만들 프로젝트 폴더를 먼저 선택하세요.", kind="project")
    if not os.path.isdir(project):
        raise AppError("프로젝트 폴더", f"폴더를 찾을 수 없습니다: {project}", kind="project")
    return project


def run_job(options: AppOptions, dry_run: bool, log: LogSink) -> cli.Outcome:
    """초안 생성(dry_run=False, API 1회) 또는 전송 내용 미리보기(dry_run=True, API 0회)."""
    project = _require_project(options)
    args = build_args(to_argv(options, dry_run))
    with _readable_errors(), _as_cli_process(project), console.capture(log=log):
        return cli.generate(args)


def request_preview(outcome: cli.Outcome) -> str:
    """외부 API 로 나가는 내용 전체. CLI 의 --dry-run 출력에서 머리글만 뺀 것과 같다."""
    lines: List[str] = []
    with console.capture(lines=lines):
        cli.print_request(outcome.payload, outcome.user_prompt, outcome.convention)
    return "\n".join(lines).strip("\n")


def describe(options: AppOptions, what: str) -> str:
    """`python main.py policy` / `python main.py convention` 과 같은 내용."""
    project = _require_project(options)
    argv = ["policy", *_policy_argv(options)] if what == "policy" else ["convention", *_flags(options, ("convention",))]
    args = build_args(argv)
    lines: List[str] = []
    with _readable_errors(), _as_cli_process(project), console.capture(log=lambda *_: None, lines=lines):
        (cli.run_policy if what == "policy" else cli.run_convention)(args)
    return "\n".join(lines).strip("\n")


def revalidate(outcome: cli.Outcome, texts: Dict[str, str]) -> List[Check]:
    """사용자가 고친 문구를 생성 때와 같은 규칙으로 다시 검사한다(고치지는 않음, API 호출 없음)."""
    conv = outcome.convention
    team = not conv.is_default
    paths = [f.path for f in outcome.diff.files]
    checks: List[Check] = []
    if COMMIT in texts:
        text = texts[COMMIT]
        checks += validate_commit_conv(text, paths, conv) if team else validate_commit_text(text, paths)
    if PR_TITLE in texts:
        title, body = texts[PR_TITLE], texts.get(PR_BODY, "")
        checks += validate_pr_conv(title, body, conv) if team else validate_pr(title, body)
    if outcome.report is not None and outcome.report.enabled:
        found = sum(mask_output(text, outcome.report.policy)[1] for text in texts.values())
        if found:
            checks.append(Check(WARN, f"문구에 민감정보 의심 패턴 {found}건이 있습니다 - 확인 필요"))
    checks += cli.branch_checks(conv, outcome.status.branch)
    return checks


# ---------------------------------------------------------------------------
# 프로젝트 상태
# ---------------------------------------------------------------------------
@dataclass
class ProjectInfo:
    path: str
    branch: str = ""
    staged: int = 0
    unstaged: int = 0
    untracked: int = 0
    conflicts: int = 0
    convention: str = ""  # 컨벤션을 '자동'으로 두면 쓰일 컨벤션 이름
    error: str = ""

    @property
    def ok(self) -> bool:
        return not self.error

    def summary(self) -> str:
        if self.error:
            return self.error.splitlines()[0]
        text = f"브랜치 {self.branch}  ·  스테이징 {self.staged}  ·  미스테이징 {self.unstaged}  ·  새 파일 {self.untracked}"
        return text + (f"  ·  충돌 {self.conflicts}" if self.conflicts else "")


def inspect_project(path: str) -> ProjectInfo:
    """브랜치와 변경 파일 수. 문제가 있으면 예외 대신 error 에 이유를 담는다."""
    info = ProjectInfo(path=path)
    if not path or not os.path.isdir(path):
        info.error = "폴더를 찾을 수 없습니다." if path else "프로젝트 폴더를 선택하세요."
        return info
    try:
        ensure_repo_root(path)
        status = collect_status(path)
    except GitError as exc:
        info.error = str(exc)
        return info
    info.branch = status.branch
    info.staged, info.unstaged = len(status.staged), len(status.unstaged)
    info.untracked, info.conflicts = len(status.untracked), len(status.conflicts)
    try:
        info.convention = load_convention(None, cwd=path).name
    except ConventionError:
        info.convention = "설정 오류 (.ai-gitgen.json 확인)"
    return info


# ---------------------------------------------------------------------------
# API Key (값은 화면·로그로 내보내지 않는다)
# ---------------------------------------------------------------------------
@dataclass
class ApiKeyStatus:
    ok: bool
    text: str


def api_key_status() -> ApiKeyStatus:
    with _temporary_env():
        from_os = bool(get_api_key())
        env = load_env_file()
        key = get_api_key()
        if not key:
            return ApiKeyStatus(False, ".env 를 읽지 못했습니다" if env.error else "설정 안 됨")
        if api_key_problem(key):
            return ApiKeyStatus(False, "형식 오류")
        return ApiKeyStatus(True, "설정됨 (OS 환경변수)" if from_os else "설정됨 (.env)")


def save_api_key(key: str) -> str:
    """API Key 를 .env 파일에 저장하고 안내 문구를 돌려준다. 코드나 앱 설정 파일에는 저장하지 않는다.

    프로그램은 지금까지와 같이 '.env → 환경변수 → API 호출' 순서로 키를 읽는다.
    """
    key = key.strip()
    if not key:
        raise AppError("API Key", "API Key 를 입력하세요.", kind="api_key")
    problem = api_key_problem(key)
    if problem:
        raise AppError("API Key", problem, kind="api_key")
    path = config.ENV_FILE
    name = config.API_KEY_ENV_VARS[0]
    try:
        from dotenv import set_key

        set_key(path, name, key, encoding=_env_encoding(path))
        if os.name == "posix":
            os.chmod(path, 0o600)
    except ImportError as exc:
        raise AppError("API Key", "python-dotenv 가 없습니다. pip install -r requirements.txt", kind="api_key") from exc
    except (UnicodeDecodeError, ValueError) as exc:
        raise AppError("API Key", f".env 파일이 UTF-8 이 아니어서 고치지 않았습니다: {path}", kind="api_key") from exc
    except OSError as exc:
        raise AppError("API Key", f".env 파일에 저장하지 못했습니다: {path} ({type(exc).__name__})", kind="api_key") from exc
    if get_api_key():
        return f"저장했습니다: {path}\n단, OS 환경변수에 API Key 가 있어 그 값을 먼저 사용합니다."
    return f"저장했습니다: {path}"


def _env_encoding(path: str) -> str:
    """메모장이 BOM 을 붙인 파일이면 BOM 을 유지한다. (BOM 을 모르고 열면 첫 줄의 변수 이름을 못 찾는다)"""
    try:
        with open(path, "rb") as fh:
            return "utf-8-sig" if fh.read(3) == b"\xef\xbb\xbf" else "utf-8"
    except OSError:
        return "utf-8"


# ---------------------------------------------------------------------------
# 결과 저장
# ---------------------------------------------------------------------------
def save_text(path: str, text: str) -> None:
    """git commit -F 로 바로 쓸 수 있게 UTF-8(BOM 없음), LF 로 저장한다."""
    try:
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text.rstrip("\n") + "\n")
    except OSError as exc:
        raise AppError("파일 저장", f"저장하지 못했습니다: {path} ({type(exc).__name__})") from exc
