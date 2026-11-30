"""앱 화면(gitgen/app/window.py) 테스트. 실제 tkinter 창을 숨긴 채 조작한다.

화면(디스플레이)이나 tkinter 가 없는 환경에서는 건너뛴다. API 는 호출하지 않고, 사용자의 .env·앱 설정·
클립보드를 건드리지 않는다.

실행: python -m unittest tests.test_app_window -v
"""

import gc
import os
import threading
import time
import unittest
from unittest import mock

from gitgen.app import service, settings
from gitgen.app.service import COMMIT, PR_BODY, PR_TITLE

try:  # discover -s tests 로 실행하면 최상위 모듈, -m unittest tests.xxx 로 실행하면 패키지 모듈
    from tests import test_cli as base
except ImportError:  # pragma: no cover
    import test_cli as base

try:
    import tkinter as tk

    from gitgen.app import window

    _probe = tk.Tk()
    _probe.destroy()
    del _probe
    gc.collect()
    SKIP = ""
except Exception as exc:  # tkinter 없음 또는 화면 없음
    SKIP = f"창을 열 수 없는 환경: {exc}"


ALL_DATA = {"summary": "인사말 기능을 추가했다.", "commit": base.COMMIT_DATA, "pr": base.PR_DATA}


def setUpModule():
    if SKIP:
        raise unittest.SkipTest(SKIP)
    base.setUpModule()


def tearDownModule():
    base.tearDownModule()


class FakeDialogs:
    """대화 상자를 띄우지 않고 기록한다. confirm 은 answers 순서대로(없으면 True) 답한다."""

    def __init__(self):
        self.shown = []
        self.answers = []
        self.folder = self.json = self.save = ""

    def info(self, title, message):
        self.shown.append(("info", title, message))

    def error(self, title, message):
        self.shown.append(("error", title, message))

    def confirm(self, title, message):
        self.shown.append(("confirm", title, message))
        return self.answers.pop(0) if self.answers else True

    def ask_folder(self, initial):
        return self.folder

    def ask_open_json(self, title, initial):
        return self.json

    def ask_save(self, name, initial):
        return self.save


class WindowTestBase(base.CliTestBase):
    def setUp(self):
        super().setUp()
        self.settings_file = os.path.join(self.tmp, "app.json")
        patch = mock.patch.object(settings, "settings_path", return_value=self.settings_file)
        patch.start()
        self.addCleanup(patch.stop)
        self.call_mock.return_value = base.make_response(ALL_DATA)
        self.dialogs = FakeDialogs()
        self.app = None

    def open(self, project=None, run_job=service.run_job, **saved):
        root = tk.Tk()
        root.withdraw()
        self.root = root
        self.addCleanup(self._destroy)
        self.app = window.AppWindow(root, settings.Settings(**saved), self.repo if project is None else project,
                                    dialogs=self.dialogs, run_job=run_job)
        self.wait_inspect()
        return self.app

    def _destroy(self):
        """창을 닫고 메인 스레드에서 바로 회수한다.

        남겨 두면 다음 테스트의 작업 스레드에서 가비지 컬렉션될 수 있는데, Tcl 은 만든 스레드가 아닌 곳에서
        해제되면 프로세스를 끝낸다. (실제 앱은 창이 하나이고 프로세스와 함께 끝나므로 해당되지 않는다)
        """
        for thread in threading.enumerate():
            if thread is not threading.current_thread() and thread.daemon:
                thread.join(30)
        try:
            for name in self.root.tk.splitlist(self.root.tk.call("after", "info")):
                self.root.after_cancel(name)
            self.root.destroy()
        except tk.TclError:
            pass  # 테스트에서 이미 닫음
        self.app = self.root = None
        gc.collect()

    def wait(self, cond, message):
        end = time.monotonic() + 30
        while not cond():
            if time.monotonic() > end:
                self.fail(f"시간 초과: {message}")
            self.root.update()
            time.sleep(0.01)

    def wait_inspect(self):
        self.wait(lambda: not self.app._callbacks, "프로젝트 상태 확인")

    def wait_job(self):
        self.wait(lambda: not self.app.busy and not self.app._callbacks, "작업 완료")

    def generate(self, kind="all"):
        self.app.kind_var.set(kind)
        self.app._apply_kind()
        self.app.generate()
        self.wait_job()

    def checks(self):
        return self.app.check_text.get("1.0", "end")

    def titles(self, kind):
        return [title for k, title, _ in self.dialogs.shown if k == kind]


class GenerateTests(WindowTestBase):
    def test_all(self):
        self.stage_change()
        app = self.open()
        app.context_text.insert("1.0", "이유")
        self.generate("all")
        self.assertEqual(self.call_mock.call_count, 1)
        self.assertIn("이유", self.sent_user_prompt())
        self.assertEqual(app.boxes[COMMIT].get(), base.COMMIT_TEXT)
        self.assertEqual(app.boxes[PR_TITLE].get(), "feat: 인사말 기능 추가")
        self.assertIn("## How to Test", app.boxes[PR_BODY].get())
        self.assertIn("[OK] 커밋 제목", self.checks())
        self.assertIn("초안입니다", self.checks())
        self.assertIn("API 호출 1회", app.usage_label.cget("text"))
        self.assertEqual(len(app.file_tree.get_children()), 1)
        self.assertIn("User Prompt", app.request_text.get("1.0", "end"))
        self.assertIn("AI API 호출 횟수: 1회", app.log_text.get("1.0", "end"))
        self.assertFalse(app.is_edited())

    def test_only_relevant_boxes_are_shown(self):
        self.stage_change()
        app = self.open()
        self.call_mock.return_value = base.make_response(base.COMMIT_DATA)
        self.generate("commit")
        self.assertTrue(app.boxes[COMMIT].winfo_manager())
        self.assertFalse(app.boxes[PR_TITLE].winfo_manager() or app.boxes[PR_BODY].winfo_manager())
        self.call_mock.return_value = base.make_response(base.PR_DATA)
        self.generate("pr")
        self.assertFalse(app.boxes[COMMIT].winfo_manager())
        self.assertTrue(app.boxes[PR_TITLE].winfo_manager() and app.boxes[PR_BODY].winfo_manager())

    def test_preview_never_calls_api(self):
        self.stage_change()
        os.environ.pop("ANTHROPIC_API_KEY")
        app = self.open()
        app.preview()
        self.wait_job()
        self.call_mock.assert_not_called()
        self.assertIn("System Prompt", app.request_text.get("1.0", "end"))
        self.assertIsNone(app.outcome)

    def test_repeated_clicks_send_one_request(self):
        self.stage_change()
        release, calls = threading.Event(), []

        def slow(options, dry_run, log):
            calls.append(options)
            release.wait(20)
            return service.run_job(options, dry_run, log)

        app = self.open(run_job=slow)
        for _ in range(3):
            app.generate()
            app.preview()
        self.assertTrue(app.generate_button.instate(["disabled"]))
        release.set()
        self.wait_job()
        self.assertEqual(len(calls), 1)
        self.assertTrue(app.generate_button.instate(["!disabled"]))

    def test_no_changes(self):
        app = self.open()
        app.generate()
        self.wait_job()
        self.assertEqual(self.titles("info"), ["변경 사항 없음"])
        self.call_mock.assert_not_called()

    def test_failed_request_is_counted_and_previous_draft_is_kept(self):
        from gitgen.ai_client import AIClientError

        self.stage_change()
        app = self.open()
        self.generate("all")
        self.call_mock.side_effect = AIClientError("과부하", kind="http", status=529, attempts=2)
        self.generate("all")
        self.assertEqual(self.titles("error"), ["AI API 호출 실패"])
        self.assertIn("API 호출 3회", app.usage_label.cget("text"))
        self.assertEqual(app.boxes[COMMIT].get(), base.COMMIT_TEXT)

    def test_invalid_option_does_not_start(self):
        self.stage_change()
        app = self.open()
        app.advanced["temperature"].set("3")
        app.generate()
        self.assertFalse(app.busy)
        self.assertEqual(self.titles("error"), ["옵션 오류"])
        self.call_mock.assert_not_called()

    def test_missing_key_offers_settings(self):
        self.stage_change()
        os.environ.pop("ANTHROPIC_API_KEY")
        app = self.open()
        self.assertIn("설정 안 됨", app.key_label.cget("text"))
        app.generate()
        self.wait_job()
        dialogs = [w for w in self.root.winfo_children() if isinstance(w, window.KeyDialog)]
        self.assertEqual(len(dialogs), 1)
        dialogs[0].entry.insert(0, "new-key-123")
        dialogs[0].save()
        self.assertIn("설정됨 (.env)", app.key_label.cget("text"))
        app.generate()
        self.wait_job()
        self.assertEqual(self.call_mock.call_args[0][0], "new-key-123")
        self.assertNotIn("new-key-123", app.log_text.get("1.0", "end"))


class SafetyTests(WindowTestBase):
    def test_safe_mode_starts_on_and_turning_off_needs_confirmation(self):
        self.stage_change()
        app = self.open()
        self.assertTrue(app.safe_var.get())
        app.safe_var.set(False)
        self.dialogs.answers = [False]
        app.generate()
        self.assertFalse(app.busy)
        self.call_mock.assert_not_called()
        self.assertEqual(self.titles("confirm"), ["safe-mode 꺼짐"])
        self.generate("all")
        self.assertEqual(self.call_mock.call_count, 1)

    def test_edited_draft_is_not_lost_silently(self):
        self.stage_change()
        app = self.open()
        self.generate("all")
        app.boxes[COMMIT].text.insert("end", "\n- 직접 추가")
        self.dialogs.answers = [False]
        app.generate()
        self.assertFalse(app.busy)
        self.assertIn("직접 추가", app.boxes[COMMIT].get())
        self.assertEqual(self.call_mock.call_count, 1)

    def test_typed_but_unconfirmed_path_never_runs_on_the_old_project(self):
        """입력 칸에 다른 폴더를 적고 바로 생성을 눌러도, 화면과 다른 폴더로 실행하지 않는다."""
        self.stage_change()
        app = self.open()
        other = os.path.join(self.tmp, "other")
        os.mkdir(other)
        app.project_var.set(other)
        app.generate()
        self.wait_inspect()
        self.call_mock.assert_not_called()
        self.assertEqual(app.info.path, other)
        self.assertFalse(app.info.ok)
        self.assertTrue(app.generate_button.instate(["disabled"]))

    def test_settings_file_has_no_secret_or_context(self):
        self.stage_change()
        app = self.open()
        app.context_text.insert("1.0", "비공개 사유")
        self.generate("all")
        with open(self.settings_file, encoding="utf-8") as fh:
            text = fh.read()
        self.assertNotIn("비공개 사유", text)
        self.assertNotIn(base.DUMMY_KEY, text)
        self.assertIn('"kind": "all"', text)

    def test_close_confirms_when_there_is_something_to_lose(self):
        self.stage_change()
        app = self.open()
        self.generate("all")
        app.boxes[PR_TITLE].text.insert("end", "!")
        self.dialogs.answers = [False]
        app.close()
        self.assertTrue(self.root.winfo_exists())
        self.assertEqual(self.titles("confirm"), ["고친 내용"])


class EditTests(WindowTestBase):
    def setUp(self):
        super().setUp()
        self.stage_change()
        self.open()
        self.generate("all")

    def test_edit_revalidates_and_undo_restores(self):
        box = self.app.boxes[PR_TITLE]
        box.text.insert("end", "가" * 90)
        self.wait(lambda: "[경고] PR 제목" in self.checks(), "재검증")
        self.assertIn("/ 80자", box.counter.cget("text"))
        box.set(self.app.outcome.texts[PR_TITLE])
        self.app.revalidate()
        self.assertNotIn("[경고]", self.checks())
        self.assertEqual(self.call_mock.call_count, 1)

    def test_copy_uses_edited_text(self):
        self.app.boxes[COMMIT].text.insert("end", "\n- 추가")
        with mock.patch.object(self.root, "clipboard_clear"), mock.patch.object(self.root, "clipboard_append") as append:
            self.app.copy_draft(self.app.boxes[COMMIT])
        append.assert_called_once_with(base.COMMIT_TEXT + "\n- 추가")

    def test_save(self):
        self.dialogs.save = os.path.join(self.tmp, "commit_msg.txt")
        self.app.save_draft(self.app.boxes[COMMIT])
        with open(self.dialogs.save, "rb") as fh:
            self.assertEqual(fh.read(), (base.COMMIT_TEXT + "\n").encode("utf-8"))
        self.assertIn("git commit -e -F", self.app.log_text.get("1.0", "end"))
        self.dialogs.save = ""  # 취소
        self.app.save_draft(self.app.boxes[COMMIT])

    def test_app_never_changes_the_repository(self):
        """초안까지만 만든다: 커밋·스테이징·원격 반영을 하지 않는다."""
        self.assertEqual(self.git("rev-list", "--count", "HEAD").strip(), "1")
        self.assertEqual(self.git("status", "--porcelain").strip(), "M  app.py")


class ProjectTests(WindowTestBase):
    def test_not_a_repository(self):
        folder = os.path.join(self.tmp, "plain")
        os.mkdir(folder)
        app = self.open(project=folder)
        self.assertIn("Git 저장소가 아닙니다", app.project_label.cget("text"))
        self.assertTrue(app.generate_button.instate(["disabled"]))

    def test_no_project(self):
        app = self.open(project="")
        self.assertIn("선택하세요", app.project_label.cget("text"))

    def test_choose_folder_is_remembered(self):
        app = self.open(project="")
        self.dialogs.folder = self.repo
        app.choose_project()
        self.wait_inspect()
        self.assertTrue(app.info.ok)
        self.assertEqual(settings.load().recent, [os.path.normpath(self.repo)])

    def test_stale_result_is_ignored(self):
        app = self.open()
        app._on_project(service.ProjectInfo(path="stale", branch="x"), token=-1)
        self.assertEqual(app.info.path, os.path.normpath(self.repo))


class OptionTests(WindowTestBase):
    def test_saved_options_are_restored(self):
        app = self.open(kind="pr", convention="b2-2", temperature="0.5")
        options = app.options()
        self.assertEqual((options.kind, options.convention, options.temperature), ("pr", "b2-2", "0.5"))

    def test_unknown_saved_values_fall_back(self):
        app = self.open(kind="push", convention="gone.json", effort="huge")
        options = app.options()
        self.assertEqual((options.kind, options.convention, options.effort), ("commit", "", "medium"))

    def test_convention_file(self):
        app = self.open()
        before = app.convention_var.get()
        app.convention_var.set(window.PICK_CONVENTION)
        app._on_convention()  # 취소
        self.assertEqual(app.convention_var.get(), before)
        self.dialogs.json = os.path.join(self.tmp, "team.json")
        app.convention_var.set(window.PICK_CONVENTION)
        app._on_convention()
        self.assertEqual(app.options().convention, os.path.normpath(self.dialogs.json))

    def test_branch_and_issue_only_for_pr(self):
        app = self.open()
        self.assertTrue(app.base_entry.instate(["disabled"]) and app.issue_entry.instate(["disabled"]))
        app.kind_var.set("all")
        app._apply_kind()
        self.assertTrue(app.base_entry.instate(["!disabled"]) and app.issue_entry.instate(["!disabled"]))

    def test_advanced_dialog(self):
        app = self.open()
        dialog = window.AdvancedDialog(app)
        dialog.mask_text.insert("1.0", "A=x\n\n B=y \n")
        dialog.exclude_text.insert("1.0", "*.sql")
        app.advanced["max_files"].set("5")
        dialog.apply()
        options = app.options()
        self.assertEqual((options.mask_patterns, options.exclude_files, options.max_files), (["A=x", "B=y"], ["*.sql"], "5"))
        self.assertIn("정책 조정됨", app.advanced_label.cget("text"))
        dialog = window.AdvancedDialog(app)
        dialog.reset()
        dialog.apply()
        self.assertEqual(service.to_argv(app.options())[1:],
                         ["--model=claude-opus-4-6", "--temperature=0.2", "--max-tokens=2048", "--effort=medium", "--timeout=120"])

    def test_policy_view(self):
        app = self.open()
        app.show_description("policy")
        dialogs = [w for w in self.root.winfo_children() if isinstance(w, window.TextDialog)]
        self.assertEqual(len(dialogs), 1)
        dialogs[0].destroy()


if __name__ == "__main__":
    unittest.main()
