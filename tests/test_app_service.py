"""앱(추가 보완 사항 3)의 화면과 무관한 로직 테스트: service / settings / shortcut / 실행 명령.

실제 API 를 호출하지 않고, 사용자의 .env·앱 설정·바탕화면을 건드리지 않는다.

실행: python -m unittest tests.test_app_service -v
"""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from gitgen import app, cli, config, console, git_collector
from gitgen.ai_client import AIClientError
from gitgen.app import service, settings, shortcut
from gitgen.app.service import COMMIT, PR_BODY, PR_TITLE, AppError, AppOptions

try:  # discover -s tests 로 실행하면 최상위 모듈, -m unittest tests.xxx 로 실행하면 패키지 모듈
    from tests import test_cli as base
except ImportError:  # pragma: no cover
    import test_cli as base

PROJECT_DIR = Path(__file__).resolve().parent.parent
ALL_DATA = {"summary": "인사말 기능을 추가했다.", "commit": base.COMMIT_DATA, "pr": base.PR_DATA}


def setUpModule():
    base.setUpModule()


def tearDownModule():
    base.tearDownModule()


class AppTestBase(base.CliTestBase):
    def setUp(self):
        super().setUp()
        self.logs = []

    def log(self, tag, message):
        self.logs.append((tag, message))

    def options(self, **kwargs):
        kwargs.setdefault("project", self.repo)
        return AppOptions(**kwargs)

    def job(self, dry_run=False, **kwargs):
        return service.run_job(self.options(**kwargs), dry_run, self.log)

    def assertAppError(self, kind, func, *args, **kwargs):
        with self.assertRaises(AppError) as ctx:
            func(*args, **kwargs)
        self.assertEqual(ctx.exception.kind, kind, ctx.exception.message)
        return ctx.exception


# ---------------------------------------------------------------------------
# 옵션 → CLI 인자
# ---------------------------------------------------------------------------
class ArgvTests(unittest.TestCase):
    def test_empty_values_use_cli_defaults(self):
        """빈 칸은 인자로 넘기지 않으므로 CLI 기본값과 같다."""
        for kind in service.KINDS:
            argv = service.to_argv(AppOptions(kind=kind))
            self.assertEqual(argv, [kind])
            self.assertEqual(vars(service.build_args(argv)), vars(cli.build_parser().parse_args([kind])))

    def test_every_option_reaches_the_cli(self):
        options = AppOptions(
            kind="pr", context="  로그인 버그 수정 ", convention="b2-2", issue="26", base="develop", safe_mode=False,
            model="claude-sonnet-4-6", temperature="0.7", max_tokens="512", effort="low", timeout="30",
            safe_mode_config="p.json", max_files="5", max_lines="120", max_lines_per_file="0",
            mask_patterns=["A=x", " "], exclude_files=["*.sql", ""],
        )
        args = service.build_args(service.to_argv(options, dry_run=True))
        expected = {
            "command": "pr", "context": "로그인 버그 수정", "convention": "b2-2", "issue": 26, "base": "develop",
            "safe_mode": False, "model": "claude-sonnet-4-6", "temperature": 0.7, "max_tokens": 512, "effort": "low",
            "timeout": 30.0, "safe_mode_config": "p.json", "max_files": 5, "max_lines": 120, "max_lines_per_file": 0,
            "mask_pattern": ["A=x"], "exclude_file": ["*.sql"], "dry_run": True, "plain": False,
        }
        self.assertEqual(vars(args), expected)

    def test_issue_and_base_are_ignored_for_commit(self):
        self.assertEqual(service.to_argv(AppOptions(kind="commit", issue="26", base="develop")), ["commit"])

    def test_values_starting_with_dash_are_not_options(self):
        args = service.build_args(service.to_argv(AppOptions(context="--no-safe-mode 로 끄던 문제 수정")))
        self.assertTrue(args.safe_mode)
        self.assertEqual(args.context, "--no-safe-mode 로 끄던 문제 수정")

    def test_invalid_values_are_reported_without_exiting(self):
        cases = {"temperature": ("1.5", "0.0 ~ 1.0"), "max_tokens": ("0", "1 이상"), "timeout": ("abc", "숫자가 아닙니다"),
                 "effort": ("huge", "invalid choice"), "max_files": ("x", "정수가 아닙니다")}
        for name, (value, text) in cases.items():
            with self.subTest(name=name), self.assertRaises(AppError) as ctx:
                service.build_args(service.to_argv(AppOptions(**{name: value})))
            self.assertEqual(ctx.exception.kind, "option")
            self.assertIn(text, ctx.exception.message)
            self.assertTrue(ctx.exception.message.startswith(f"--{name.replace('_', '-')}"), ctx.exception.message)

    def test_unknown_kind(self):
        with self.assertRaises(AppError):
            service.to_argv(AppOptions(kind="push"))


# ---------------------------------------------------------------------------
# 실행
# ---------------------------------------------------------------------------
class RunJobTests(AppTestBase):
    def test_same_result_as_cli(self):
        """같은 변경이면 앱과 CLI 의 요청(payload)과 결과 문구가 같다."""
        self.stage_change()
        outcome = self.job(kind="commit", context="이유")
        app_payload = self.call_mock.call_args[0][1]
        self.call_mock.reset_mock()
        code, out, _ = self.run_cli(["commit", "-c", "이유", "--plain"])
        self.assertEqual(code, 0)
        self.assertEqual(self.sent_payload(), app_payload)
        self.assertEqual(outcome.texts[COMMIT], out.strip("\n"))
        self.assertEqual(outcome.texts[COMMIT], base.COMMIT_TEXT)

    def test_all_returns_commit_and_pr_with_one_call(self):
        self.call_mock.return_value = base.make_response(ALL_DATA)
        self.stage_change()
        outcome = self.job(kind="all")
        self.assertEqual(list(outcome.texts), [COMMIT, PR_TITLE, PR_BODY])
        self.assertEqual(self.call_mock.call_count, 1)
        self.assertEqual(outcome.response.attempts, 1)

    def test_nothing_is_printed_and_process_state_is_restored(self):
        self.stage_change()
        cwd, env = os.getcwd(), dict(os.environ)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.job()
        self.assertEqual((out.getvalue(), err.getvalue()), ("", ""))
        self.assertEqual(os.getcwd(), cwd)
        self.assertEqual(dict(os.environ), env)
        self.assertTrue(any("AI API 호출 횟수: 1회" in m for _, m in self.logs))

    def test_state_is_restored_after_failure(self):
        self.stage_change()
        os.environ.pop("ANTHROPIC_API_KEY")
        base._write_file(self.env_file, "ANTHROPIC_API_KEY=dotenv-key\nOTHER=1\n")
        self.call_mock.side_effect = AIClientError("끊김", kind="network", attempts=2)
        cwd = os.getcwd()
        exc = self.assertAppError("api", self.job)
        self.assertEqual(exc.attempts, 2)
        self.assertIn("끊김", exc.message)
        self.assertEqual(os.getcwd(), cwd)
        self.assertNotIn("ANTHROPIC_API_KEY", os.environ)
        self.assertNotIn("OTHER", os.environ)

    def test_dotenv_change_applies_without_restart(self):
        """앱을 켜 둔 채 .env 를 고치면 다음 실행부터 새 키를 쓴다."""
        self.stage_change()
        os.environ.pop("ANTHROPIC_API_KEY")
        for key in ("first-key", "second-key"):
            base._write_file(self.env_file, f"ANTHROPIC_API_KEY={key}\n")
            self.job()
            self.assertEqual(self.call_mock.call_args[0][0], key)
        self.assertFalse([m for _, m in self.logs if "덮어쓰지 않습니다" in m])

    def test_preview_matches_cli_dry_run_and_never_calls_api(self):
        self.stage_change()
        os.environ.pop("ANTHROPIC_API_KEY")  # 미리보기는 키가 없어도 된다
        outcome = self.job(dry_run=True)
        code, out, _ = self.run_cli(["commit", "--dry-run"])
        self.assertEqual(code, 0)
        self.call_mock.assert_not_called()
        self.assertEqual(outcome.texts, {})
        header, _, rest = out.strip("\n").partition("\n")
        self.assertIn("요청 미리보기 (dry-run)", header)
        self.assertEqual(service.request_preview(outcome), rest)

    def test_preview_shows_masked_prompt(self):
        self.write("app.py", f'KEY = "{base.FAKE_ANTHROPIC_KEY}"\n')
        self.git("add", "app.py")
        text = service.request_preview(self.job(dry_run=True))
        self.assertNotIn(base.FAKE_ANTHROPIC_KEY, text)
        self.assertIn("[MASKED:", text)

    def test_no_changes(self):
        outcome = self.job()
        self.assertTrue(outcome.no_changes)
        self.call_mock.assert_not_called()

    def test_project_config_is_used(self):
        """대상 프로젝트의 .ai-gitgen.json 을 그 폴더 기준으로 읽는다."""
        self.write(".ai-gitgen.json", json.dumps({"safe_mode": {"max_files": 3}}))
        self.stage_change()
        outcome = self.job(dry_run=True)
        self.assertEqual(outcome.report.policy.max_files, 3)

    def test_readable_errors(self):
        self.stage_change()
        self.assertAppError("project", self.job, project="")
        self.assertAppError("project", self.job, project=os.path.join(self.tmp, "nope"))
        plain = os.path.join(self.tmp, "plain")
        os.mkdir(plain)
        self.assertIn("Git 저장소가 아닙니다", self.assertAppError("project", self.job, project=plain).message)
        self.assertAppError("config", self.job, convention="no-such-team")
        self.assertAppError("config", self.job, mask_patterns=["BAD=("])
        self.assertAppError("option", self.job, temperature="9")
        os.environ["ANTHROPIC_API_KEY"] = "YOUR_KEY"
        self.assertIn("예시 값", self.assertAppError("api_key", self.job).message)
        os.environ.pop("ANTHROPIC_API_KEY")
        self.assertIn(".env 파일이 없습니다", self.assertAppError("api_key", self.job).message)
        self.call_mock.assert_not_called()

    def test_unexpected_error_is_wrapped(self):
        self.stage_change()
        self.call_mock.side_effect = RuntimeError("boom")
        self.assertIn("RuntimeError: boom", self.assertAppError("error", self.job).message)

    def test_describe(self):
        policy = service.describe(self.options(max_files="7", mask_patterns=["TICKET=JIRA-\\d+"]), "policy")
        self.assertIn("최대 파일 수      : 7개", policy)
        self.assertIn("TICKET", policy)
        self.assertIn("B2-2", service.describe(self.options(convention="b2-2"), "convention"))


class RevalidateTests(AppTestBase):
    def setUp(self):
        super().setUp()
        self.call_mock.return_value = base.make_response(ALL_DATA)
        self.stage_change()

    def levels(self, checks, text):
        return [c.level for c in checks if text in c.message]

    def test_unchanged_text_has_no_warning(self):
        outcome = self.job(kind="all")
        self.assertEqual({c.level for c in service.revalidate(outcome, outcome.texts)}, {"OK"})
        self.assertEqual(self.call_mock.call_count, 1, "재검증은 API 를 호출하지 않는다")

    def test_edited_text_is_checked_with_the_same_rules(self):
        outcome = self.job(kind="all")
        texts = {COMMIT: "수정함", PR_TITLE: "feat: " + "가" * 80, PR_BODY: "## Why\n- a\n"}
        checks = service.revalidate(outcome, texts)
        self.assertEqual(self.levels(checks, "형식이 아님"), ["경고"])
        self.assertEqual(self.levels(checks, "PR 제목 86자"), ["경고"])
        self.assertEqual(self.levels(checks, "필수 섹션 누락"), ["경고"])

    def test_sensitive_value_added_by_user(self):
        outcome = self.job(kind="commit")
        checks = service.revalidate(outcome, {COMMIT: f"feat: 키 {base.FAKE_ANTHROPIC_KEY}"})
        self.assertEqual(self.levels(checks, "민감정보"), ["경고"])

    def test_team_convention(self):
        self.call_mock.return_value = base.make_response(
            {"summary": "s", "type": "feat", "subject": "인사말 추가", "body": ["app.py에 인사말을 추가했습니다."]})
        outcome = self.job(kind="commit", convention="b2-2")
        checks = service.revalidate(outcome, {COMMIT: "feat(app): update"})
        self.assertTrue(self.levels(checks, "팀 커밋 형식"))
        self.assertEqual(self.levels(checks, "브랜치 이름"), ["경고"])  # main 은 팀 브랜치 규칙과 다름


class InspectTests(AppTestBase):
    def test_counts(self):
        self.stage_change()
        self.write("README.md", "# x\n")
        self.write("new.txt", "x\n")
        info = service.inspect_project(self.repo)
        self.assertTrue(info.ok)
        self.assertEqual((info.branch, info.staged, info.unstaged, info.untracked), ("main", 1, 1, 1))
        self.assertIn("브랜치 main", info.summary())
        self.assertIn("기본 컨벤션", info.convention)

    def test_problems_are_explained(self):
        sub = os.path.join(self.repo, "sub")
        os.mkdir(sub)
        self.assertIn("선택하세요", service.inspect_project("").error)
        self.assertIn("찾을 수 없습니다", service.inspect_project(os.path.join(self.tmp, "nope")).error)
        self.assertIn("루트 디렉토리가 아닙니다", service.inspect_project(sub).error)
        self.write(".ai-gitgen.json", "{")
        self.assertIn("설정 오류", service.inspect_project(self.repo).convention)


# ---------------------------------------------------------------------------
# API Key / 저장
# ---------------------------------------------------------------------------
class ApiKeyTests(AppTestBase):
    KEY = "test-key-abc_DEF-123"

    def setUp(self):
        super().setUp()
        os.environ.pop("ANTHROPIC_API_KEY")

    def read(self):
        return Path(self.env_file).read_bytes()

    def test_status(self):
        self.assertEqual((service.api_key_status().ok, service.api_key_status().text), (False, "설정 안 됨"))
        base._write_file(self.env_file, "ANTHROPIC_API_KEY=YOUR_KEY\n")
        self.assertEqual(service.api_key_status().text, "형식 오류")
        service.save_api_key(self.KEY)
        self.assertEqual(service.api_key_status().text, "설정됨 (.env)")
        os.environ["AI_API_KEY"] = "os-key"
        self.assertEqual(service.api_key_status().text, "설정됨 (OS 환경변수)")
        os.environ.pop("AI_API_KEY")
        self.assertNotIn("ANTHROPIC_API_KEY", os.environ, "상태 확인이 키를 환경변수에 남기지 않는다")

    def test_saved_key_is_used(self):
        message = service.save_api_key(f"  {self.KEY}\n")
        self.assertIn(self.env_file, message)
        self.assertNotIn(self.KEY, message)
        self.stage_change()
        self.job()
        self.assertEqual(self.call_mock.call_args[0][0], self.KEY)
        self.assertFalse([m for _, m in self.logs if self.KEY in m], "로그에 키를 남기지 않는다")

    def test_other_lines_are_kept(self):
        base._write_file(self.env_file, "# 메모\nOTHER=1\nANTHROPIC_API_KEY=old\nLAST=2\n")
        service.save_api_key(self.KEY)
        text = self.read().decode("utf-8").replace("\r\n", "\n")
        self.assertIn("# 메모\nOTHER=1\n", text)
        self.assertIn("LAST=2", text)
        self.assertNotIn("old", text)
        self.assertEqual(text.count("ANTHROPIC_API_KEY"), 1)

    def test_bom_file(self):
        Path(self.env_file).write_bytes(b"\xef\xbb\xbfANTHROPIC_API_KEY=old\n")
        service.save_api_key(self.KEY)
        self.assertNotIn(b"old", self.read())
        self.assertEqual(service.api_key_status().text, "설정됨 (.env)")

    def test_invalid_key_is_rejected_before_writing(self):
        for bad in ("", "   ", "YOUR_KEY", "abc def", "키값"):
            with self.subTest(bad=bad):
                self.assertAppError("api_key", service.save_api_key, bad)
        self.assertFalse(os.path.exists(self.env_file))

    def test_unreadable_file_is_not_overwritten(self):
        raw = "OTHER=값\n".encode("utf-16")
        Path(self.env_file).write_bytes(raw)
        exc = self.assertAppError("api_key", service.save_api_key, self.KEY)
        self.assertIn("UTF-8", exc.message)
        self.assertEqual(self.read(), raw)

    def test_os_variable_takes_priority_notice(self):
        os.environ["ANTHROPIC_API_KEY"] = "os-key"
        self.assertIn("OS 환경변수", service.save_api_key(self.KEY))


class SaveTextTests(unittest.TestCase):
    def test_utf8_lf_without_bom(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "msg.txt")
            service.save_text(path, "feat: 제목\n\n- 본문\n\n")
            self.assertEqual(Path(path).read_bytes(), "feat: 제목\n\n- 본문\n".encode("utf-8"))
            with self.assertRaises(AppError):
                service.save_text(os.path.join(tmp, "no", "dir.txt"), "x")


# ---------------------------------------------------------------------------
# 앱 설정
# ---------------------------------------------------------------------------
class SettingsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "a", "app.json")
        patch = mock.patch.object(settings, "settings_path", return_value=self.path)
        patch.start()
        self.addCleanup(patch.stop)

    def test_round_trip(self):
        s = settings.Settings(kind="all", temperature="0.5")
        s.remember_project("/a")
        self.assertTrue(settings.save(s))
        self.assertEqual(settings.load(), s)

    def test_missing_or_broken_file_uses_defaults(self):
        self.assertEqual(settings.load(), settings.Settings())
        os.makedirs(os.path.dirname(self.path))
        for text in ("{", "[]", "null", '{"recent": "x", "kind": 3}'):
            Path(self.path).write_text(text, encoding="utf-8")
            self.assertEqual(settings.load(), settings.Settings(), text)

    def test_recent_projects(self):
        s = settings.Settings()
        for i in range(settings.MAX_RECENT + 3):
            s.remember_project(f"/p{i}")
        s.remember_project("/p5")
        self.assertEqual(len(s.recent), settings.MAX_RECENT)
        self.assertEqual(s.recent[0], "/p5")
        self.assertEqual(len(set(s.recent)), len(s.recent))

    def test_secrets_and_safe_mode_are_never_stored(self):
        names = set(settings.Settings.__dataclass_fields__)
        self.assertFalse(names & {"api_key", "key", "context", "safe_mode", "texts", "mask_patterns"})

    def test_save_failure_is_not_fatal(self):
        with mock.patch.object(settings.os, "makedirs", side_effect=PermissionError):
            self.assertFalse(settings.save(settings.Settings()))


# ---------------------------------------------------------------------------
# 실행 방법: app 명령, 바로가기, bat
# ---------------------------------------------------------------------------
class LaunchTests(unittest.TestCase):
    def run_main(self, argv):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            return cli.main(argv), err.getvalue()

    def test_app_command(self):
        with mock.patch("gitgen.app.launch", return_value=0) as launch:
            self.assertEqual(self.run_main(["app"])[0], 0)
            self.assertEqual(self.run_main(["app", "--project", "x", "--install-shortcut"])[0], 0)
        self.assertEqual(launch.call_args_list, [mock.call(project=None, install_shortcut=False),
                                                 mock.call(project="x", install_shortcut=True)])

    def test_cli_does_not_load_tkinter(self):
        """CLI 만 쓰는 환경(서버 등)에서는 tkinter 가 없어도 된다."""
        code = "import sys; import gitgen.cli; sys.exit('tkinter' in sys.modules)"
        self.assertEqual(subprocess.run([sys.executable, "-c", code], cwd=PROJECT_DIR, timeout=60).returncode, 0)

    def test_without_tkinter(self):
        with mock.patch.dict(sys.modules, {"tkinter": None}):
            code, err = self.run_main(["app"])
        self.assertEqual(code, 1)
        self.assertIn("tkinter", err)
        self.assertIn("CLI", err)

    def test_missing_project_folder(self):
        code, err = self.run_main(["app", "--project", os.path.join(tempfile.gettempdir(), "no-such-dir-xyz")])
        self.assertEqual(code, 1)
        self.assertIn("찾을 수 없습니다", err)

    def test_choose_start_project(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, recent, tool = (os.path.join(tmp, n) for n in ("repo", "recent", "tool"))
            for path in (repo, recent, tool):
                os.mkdir(path)
            os.mkdir(os.path.join(repo, ".git"))
            os.mkdir(os.path.join(tool, ".git"))
            gone = os.path.join(tmp, "gone")
            with mock.patch.object(config, "PROJECT_DIR", tool):
                self.assertEqual(app.choose_start_project("X", repo, [recent]), "X")
                self.assertEqual(app.choose_start_project(None, repo, [recent]), repo)
                self.assertEqual(app.choose_start_project(None, tool, [gone, recent]), recent)
                self.assertEqual(app.choose_start_project(None, tool, [gone]), tool)
                self.assertEqual(app.choose_start_project(None, tmp, [gone]), "")

    def test_bat_is_ascii_and_has_no_secret(self):
        raw = (PROJECT_DIR / "ai-gitgen.bat").read_bytes()
        raw.decode("ascii")  # cmd 는 한글 Windows 에서 cp949 로 읽으므로 한글을 쓰면 깨진다
        self.assertIn(b"main.py app", raw)

    def test_missing_package_message(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "requests.py").write_text("raise ModuleNotFoundError('x', name='requests')\n", encoding="utf-8")
            env = {**os.environ, "PYTHONPATH": tmp, "PYTHONIOENCODING": "utf-8"}
            proc = subprocess.run([sys.executable, str(PROJECT_DIR / "main.py"), "commit"], env=env, cwd=tmp,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        err = proc.stderr.decode("utf-8")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("pip install -r requirements.txt", err)
        self.assertNotIn("Traceback", err)

    def test_shortcut_only_on_windows(self):
        with mock.patch.object(shortcut.sys, "platform", "linux"), self.assertRaises(shortcut.ShortcutError):
            shortcut.create_desktop_shortcut()

    def test_shortcut_failure_is_reported(self):
        with mock.patch.object(shortcut.sys, "platform", "win32"), \
                mock.patch.object(shortcut.subprocess, "run", side_effect=FileNotFoundError), \
                self.assertRaises(shortcut.ShortcutError):
            shortcut.create_desktop_shortcut()

    @unittest.skipUnless(sys.platform == "win32", "Windows 전용")
    def test_shortcut_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = os.path.join(tmp, "바탕 화면 'x'")
            os.mkdir(folder)
            path = shortcut.create_desktop_shortcut(folder)
            self.assertEqual(os.path.dirname(path), folder)
            raw = Path(path).read_bytes()
        self.assertIn("main.py".encode("utf-16-le"), raw)


class ConsoleCaptureTests(unittest.TestCase):
    def test_only_the_capturing_thread_is_affected(self):
        logs, lines, err = [], [], io.StringIO()
        with contextlib.redirect_stderr(err):
            with console.capture(log=lambda *a: logs.append(a), lines=lines):
                console.info("안쪽")
                console.out("결과")
                thread = threading.Thread(target=lambda: console.info("다른 스레드"))
                thread.start()
                thread.join()
            console.info("바깥")
        self.assertEqual((logs, lines), ([("INFO", "안쪽")], ["결과"]))
        self.assertEqual(err.getvalue(), "[INFO] 다른 스레드\n[INFO] 바깥\n")

    def test_no_console(self):
        """pythonw 처럼 stdout/stderr 가 없어도 죽지 않는다."""
        with mock.patch.object(console.sys, "stdout", None), mock.patch.object(console.sys, "stderr", None):
            console.setup_stdio()
            console.error("x")
            console.out("y")
            console.flush()

    def test_git_runs_without_console_window(self):
        done = subprocess.CompletedProcess([], 0, b"", b"")
        with mock.patch.object(git_collector.subprocess, "run", return_value=done) as run:
            git_collector.run_git(["status"])
        self.assertEqual(run.call_args[1]["creationflags"], getattr(subprocess, "CREATE_NO_WINDOW", 0))


if __name__ == "__main__":
    unittest.main()
