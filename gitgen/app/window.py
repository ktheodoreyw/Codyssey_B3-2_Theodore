"""앱 화면 (tkinter).

화면은 입력을 받아 service 에 넘기고 결과를 보여 주기만 한다.
API 호출·git 실행은 작업 스레드에서 하고, 화면 갱신은 큐를 통해 메인 스레드에서만 한다.
"""

from __future__ import annotations

import os
import queue
import shlex
import subprocess
import sys
import threading
import time
import tkinter as tk
from dataclasses import dataclass
from tkinter import filedialog, font, messagebox, ttk
from typing import Any, Callable, Dict, List, Optional, Tuple

from .. import __version__, cli, config
from ..ai_client import estimate_cost
from ..convention import list_presets
from ..formatter import FIXED, OK, WARN, Check
from . import ASSETS_DIR, service, settings as settings_store
from .service import COMMIT, PR_BODY, PR_TITLE, AppError, AppOptions, ProjectInfo
from .settings import Settings
from .shortcut import ShortcutError, create_desktop_shortcut

APP_TITLE = "ai-gitgen — 커밋/PR 초안 도우미"

BG, CARD, BORDER = "#F3F5F8", "#FFFFFF", "#D5DBE3"
TEXT, MUTED, ACCENT, ACCENT_DARK = "#1F2933", "#5F6C7B", "#2563EB", "#1D4ED8"
GREEN, AMBER, RED = "#15803D", "#B45309", "#B91C1C"
LEVEL_COLOR = {OK: GREEN, FIXED: ACCENT, WARN: AMBER}
LOG_COLOR = {"INFO": TEXT, "WARN": AMBER, "ERROR": RED, "DONE": GREEN, "CMD": MUTED}

KIND_CHOICES = (
    ("commit", "커밋 메시지", "스테이징된 변경 → 없으면 작업 트리 변경"),
    ("pr", "PR 초안", "기준 브랜치 대비 커밋된 변경"),
    ("all", "커밋 메시지 + PR 초안", "한 번의 API 호출로 함께 생성"),
)
AUTO_CONVENTION = "자동 (.ai-gitgen.json, 없으면 기본)"
DEFAULT_CONVENTION = "기본 (Conventional Commits)"
PICK_CONVENTION = "JSON 파일 선택…"
POLL_MS = 60
REVALIDATE_MS = 350
REFRESH_INTERVAL = 3.0  # 창으로 돌아올 때 프로젝트 상태를 다시 읽는 최소 간격(초)


class Dialogs:
    """시스템 대화 상자. 테스트에서는 가짜로 바꿔 끼운다."""

    def info(self, title: str, message: str) -> None:
        messagebox.showinfo(title, message)

    def error(self, title: str, message: str) -> None:
        messagebox.showerror(title, message)

    def confirm(self, title: str, message: str) -> bool:
        return bool(messagebox.askyesno(title, message, icon="warning", default="no"))

    def ask_folder(self, initial: str) -> str:
        return filedialog.askdirectory(title="Git 프로젝트 폴더 선택", initialdir=initial or None, mustexist=True)

    def ask_open_json(self, title: str, initial: str) -> str:
        return filedialog.askopenfilename(title=title, initialdir=initial or None, filetypes=[("JSON", "*.json"), ("모든 파일", "*.*")])

    def ask_save(self, name: str, initial: str) -> str:
        ext = os.path.splitext(name)[1]
        return filedialog.asksaveasfilename(
            title="초안 저장", initialdir=initial or None, initialfile=name, defaultextension=ext,
            filetypes=[("텍스트", f"*{ext}"), ("모든 파일", "*.*")],
        )


def _draw_radio(root: tk.Misc, size: int, selected: bool) -> tk.PhotoImage:
    center, r = (size - 1) / 2, size / 2 - 1

    def color(x: int, y: int) -> Optional[str]:
        d = ((x - center) ** 2 + (y - center) ** 2) ** 0.5
        if d > r:
            return None
        if selected:
            return "#FFFFFF" if d < r * 0.4 else ACCENT
        return "#8894A3" if d > r - max(1.0, size / 14) else "#FFFFFF"

    return _draw(root, size, color)


def _draw_check(root: tk.Misc, size: int, selected: bool) -> tk.PhotoImage:
    """선택됨은 파란 칸에 흰 체크(✓). 기본 테마의 X 표시는 '꺼짐'으로 오해하기 쉽다."""
    edge = max(1, round(size / 14))
    stroke = size * 0.085
    joints = ((0.22, 0.52), (0.42, 0.72), (0.78, 0.30))

    def near(x: float, y: float, a: Tuple[float, float], b: Tuple[float, float]) -> bool:
        ax, ay, bx, by = a[0] * size, a[1] * size, b[0] * size, b[1] * size
        t = max(0.0, min(1.0, ((x - ax) * (bx - ax) + (y - ay) * (by - ay)) / ((bx - ax) ** 2 + (by - ay) ** 2)))
        return (x - ax - t * (bx - ax)) ** 2 + (y - ay - t * (by - ay)) ** 2 <= stroke ** 2

    def color(x: int, y: int) -> Optional[str]:
        if selected:
            on_stroke = any(near(x + 0.5, y + 0.5, a, b) for a, b in zip(joints, joints[1:]))
            return "#FFFFFF" if on_stroke else ACCENT
        return "#8894A3" if min(x, y, size - 1 - x, size - 1 - y) < edge else "#FFFFFF"

    return _draw(root, size, color)


def _draw(root: tk.Misc, size: int, color: Callable[[int, int], Optional[str]]) -> tk.PhotoImage:
    image = tk.PhotoImage(master=root, width=size, height=size)
    for y in range(size):
        for x in range(size):
            value = color(x, y)
            if value:
                image.put(value, (x, y))
    return image


@dataclass
class _Event:
    kind: str  # log / done / error
    token: int
    payload: Any


class DraftBox(ttk.Frame):
    """고칠 수 있는 초안 하나: 제목 줄(글자 수, 복사, 저장) + 편집 칸."""

    def __init__(self, parent: tk.Misc, app: "AppWindow", key: str, label: str, file_name: str, height: int) -> None:
        super().__init__(parent, style="Card.TFrame")
        self.key, self.label, self.file_name = key, label, file_name
        self._app = app
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)
        bar = ttk.Frame(self, style="Card.TFrame")
        bar.grid(row=0, column=0, sticky="ew", pady=(app.px(8), app.px(3)))
        ttk.Label(bar, text=label, style="CardBold.TLabel").pack(side="left")
        self.counter = ttk.Label(bar, text="", style="CardMuted.TLabel")
        self.counter.pack(side="left", padx=app.px(10))
        self.save_button = ttk.Button(bar, text="저장…", style="Small.TButton", command=lambda: app.save_draft(self))
        self.save_button.pack(side="right")
        self.copy_button = ttk.Button(bar, text="복사", style="Small.TButton", command=lambda: app.copy_draft(self))
        self.copy_button.pack(side="right", padx=app.px(4))
        holder, self.text = app.scrolled_text(self, height=height, scroll=height > 1, undo=True)
        holder.grid(row=1, column=0, sticky="nsew")
        if height == 1:
            self.text.bind("<Return>", lambda _e: "break")  # 제목은 한 줄
        self.text.bind("<<Modified>>", self._on_modified)

    def get(self) -> str:
        return self.text.get("1.0", "end-1c").strip("\n")

    def set(self, value: str) -> None:
        self.text.delete("1.0", "end")
        self.text.insert("1.0", value)
        self.text.edit_reset()
        self.text.edit_modified(False)

    def _on_modified(self, _event: Any) -> None:
        if self.text.edit_modified():
            self.text.edit_modified(False)
            self._app.on_draft_edited()


class AppWindow:
    def __init__(
        self,
        root: tk.Tk,
        settings: Settings,
        project: str = "",
        dialogs: Optional[Dialogs] = None,
        run_job: Callable[..., cli.Outcome] = service.run_job,
    ) -> None:
        self.root = root
        self.settings = settings
        self.dialogs = dialogs or Dialogs()
        self._run_job = run_job
        self._events: "queue.Queue[_Event]" = queue.Queue()
        self._callbacks: Dict[int, Tuple[Callable[[Any], None], Callable[[AppError], None]]] = {}
        self._next_token = 0
        self._inspect_token = 0
        self._last_refresh = 0.0
        self._revalidate_id: Optional[str] = None
        self.busy = False
        self.info = ProjectInfo(path="", error="프로젝트 폴더를 선택하세요.")
        self.outcome: Optional[cli.Outcome] = None
        self.api_calls = 0
        self.total_cost = 0.0
        self.mask_patterns: List[str] = []
        self.exclude_files: List[str] = []
        self.scale = max(1.0, root.winfo_fpixels("1i") / 96.0)

        self._setup_window()
        self._setup_style()
        self._make_variables()
        self._build_menu()
        self._build_header()
        self._build_status()  # 본문보다 먼저 아래에 붙여야 창이 작아도 가려지지 않는다
        body = ttk.Panedwindow(root, orient="horizontal")
        body.pack(fill="both", expand=True, padx=self.px(14))
        body.add(self._build_options(body), weight=0)
        body.add(self._build_results(body), weight=1)
        self._bind_keys()
        self._apply_kind()
        self._update_advanced_summary()
        self.refresh_key_status()
        self.set_project(project)
        root.after(POLL_MS, self._poll)

    # ------------------------------------------------------------------
    # 화면 구성
    # ------------------------------------------------------------------
    def px(self, n: float) -> int:
        """96dpi 기준 길이를 현재 화면 배율에 맞춘다."""
        return int(round(n * self.scale))

    def _setup_window(self) -> None:
        root = self.root
        root.title(APP_TITLE)
        root.configure(bg=BG)
        sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
        w, h = min(self.px(1180), int(sw * 0.94)), min(self.px(800), int(sh * 0.86))
        root.geometry(f"{w}x{h}+{max(0, (sw - w) // 2)}+{max(0, (sh - h) // 3)}")
        root.minsize(min(self.px(940), w), min(self.px(620), h))
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.report_callback_exception = self._on_callback_error  # type: ignore[assignment]
        try:
            self._icon = tk.PhotoImage(file=os.path.join(ASSETS_DIR, "ai-gitgen.png"))
            root.iconphoto(True, self._icon)
        except tk.TclError:
            pass  # 아이콘이 없어도 앱은 열린다

    def _setup_style(self) -> None:
        families = set(font.families())
        ui = next((f for f in ("맑은 고딕", "Malgun Gothic", "Apple SD Gothic Neo", "Noto Sans CJK KR", "Noto Sans KR") if f in families), None)
        # 한글이 없는 고정폭 글꼴(Consolas 등)은 한글을 다른 굵기로 섞어 그리므로, 한글 고정폭이 없으면 화면 글꼴을 쓴다.
        mono = next((f for f in ("D2Coding", "NanumGothicCoding", ui, "Menlo", "DejaVu Sans Mono") if f in families), None)
        for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont", "TkHeadingFont"):
            font.nametofont(name).configure(size=10, **({"family": ui} if ui else {}))
        font.nametofont("TkFixedFont").configure(size=10, **({"family": mono} if mono else {}))
        base = font.nametofont("TkDefaultFont").actual()
        self.font_bold = font.Font(family=base["family"], size=10, weight="bold")
        self.font_title = font.Font(family=base["family"], size=14, weight="bold")
        self.font_small = font.Font(family=base["family"], size=9)

        style = ttk.Style(self.root)
        style.theme_use("clam")
        style.configure(".", background=BG, foreground=TEXT, bordercolor=BORDER, lightcolor=BORDER, darkcolor=BORDER, troughcolor="#E5E9EF", focuscolor=ACCENT)
        style.configure("Card.TFrame", background=CARD)
        style.configure("Outer.TFrame", background=CARD, bordercolor=BORDER, borderwidth=1, relief="solid")
        for name, bg in (("", BG), ("Card", CARD)):
            style.configure(f"{name}Plain.TLabel", background=bg)
            style.configure(f"{name}Muted.TLabel", background=bg, foreground=MUTED, font=self.font_small)
            style.configure(f"{name}Bold.TLabel", background=bg, font=self.font_bold)
        style.configure("Title.TLabel", background=BG, font=self.font_title)
        style.configure("TButton", padding=(self.px(10), self.px(5)), background="#FFFFFF")
        style.map("TButton", background=[("disabled", "#EEF1F5"), ("active", "#EAF0FB")], foreground=[("disabled", "#9AA5B1")])
        style.configure("Small.TButton", padding=(self.px(7), self.px(1)), font=self.font_small)
        style.configure("Primary.TButton", background=ACCENT, foreground="#FFFFFF", bordercolor=ACCENT, lightcolor=ACCENT, darkcolor=ACCENT,
                        font=self.font_bold, padding=(self.px(10), self.px(9)))
        style.map("Primary.TButton", background=[("disabled", "#A9B8D6"), ("active", ACCENT_DARK)], foreground=[("disabled", "#F4F6FA")],
                  bordercolor=[("disabled", "#A9B8D6")])
        self._indicators: List[tk.PhotoImage] = []  # 참조를 놓치면 이미지가 사라진다
        for widget, draw in (("TRadiobutton", _draw_radio), ("TCheckbutton", _draw_check)):
            name = f"Flat.{widget}.indicator"
            off, on = (draw(self.root, self.px(16), selected) for selected in (False, True))
            self._indicators += [off, on]
            if name not in style.element_names():
                style.element_create(name, "image", off, ("selected", on), width=self.px(22), sticky="w")
            style.layout(f"Card.{widget}", [(name, {"side": "left", "sticky": ""}), (f"{widget[1:]}.label", {"side": "left", "sticky": "nswe"})])
            style.configure(f"Card.{widget}", background=CARD, padding=(0, self.px(2)))
            style.map(f"Card.{widget}", background=[("active", CARD)], foreground=[("focus", ACCENT_DARK)])
        for widget in ("TEntry", "TCombobox"):
            style.configure(widget, fieldbackground="#FFFFFF", padding=self.px(4))
        style.map("TCombobox", fieldbackground=[("readonly", "#FFFFFF"), ("disabled", "#EEF1F5")], foreground=[("readonly", TEXT)],
                  selectbackground=[("readonly", "#FFFFFF")], selectforeground=[("readonly", TEXT)])
        style.map("TEntry", fieldbackground=[("disabled", "#EEF1F5")])
        style.configure("TNotebook", background=BG, borderwidth=0, tabmargins=0)
        style.configure("TNotebook.Tab", padding=(self.px(14), self.px(6)), background="#E5E9EF")
        tab_padding = (self.px(14), self.px(6))
        style.map("TNotebook.Tab", background=[("selected", CARD)], foreground=[("selected", ACCENT)],
                  padding=[("selected", tab_padding), ("!selected", tab_padding)], expand=[("selected", (0, 0, 0, 0))])
        style.configure("Treeview", rowheight=self.px(26), fieldbackground=CARD, background=CARD)
        style.configure("Treeview.Heading", font=self.font_bold, padding=self.px(4))
        style.configure("TPanedwindow", background=BG)
        style.configure("Busy.Horizontal.TProgressbar", background=ACCENT, thickness=self.px(4))

    def _make_variables(self) -> None:
        s = self.settings
        self.project_var = tk.StringVar()
        self.kind_var = tk.StringVar(value=s.kind if s.kind in service.KINDS else "commit")
        self.convention_var = tk.StringVar()
        self._convention_specs: Dict[str, str] = {}
        self._load_convention_choices(s.convention)
        self.issue_var, self.base_var = tk.StringVar(), tk.StringVar()
        self.safe_var = tk.BooleanVar(value=True)  # 항상 켠 상태로 시작한다
        self.advanced: Dict[str, tk.StringVar] = {
            "model": tk.StringVar(value=s.model or config.DEFAULT_MODEL),
            "temperature": tk.StringVar(value=s.temperature or str(config.DEFAULT_TEMPERATURE)),
            "max_tokens": tk.StringVar(value=s.max_tokens or str(config.DEFAULT_MAX_TOKENS)),
            "effort": tk.StringVar(value=s.effort if s.effort in config.EFFORT_CHOICES else config.DEFAULT_EFFORT),
            "timeout": tk.StringVar(value=s.timeout or f"{config.DEFAULT_TIMEOUT:.0f}"),
            "safe_mode_config": tk.StringVar(),
            "max_files": tk.StringVar(),
            "max_lines": tk.StringVar(),
            "max_lines_per_file": tk.StringVar(),
        }

    def _load_convention_choices(self, spec: str) -> None:
        specs = {AUTO_CONVENTION: "", DEFAULT_CONVENTION: "default"}
        specs.update({f"프리셋: {name}": name for name in list_presets()})
        if spec and spec not in specs.values() and os.path.isfile(spec):
            specs[f"파일: {os.path.basename(spec)}"] = spec
        self._convention_specs = specs
        self._convention_label = next((label for label, value in specs.items() if value == spec), AUTO_CONVENTION)
        self.convention_var.set(self._convention_label)

    def _build_menu(self) -> None:
        menu = tk.Menu(self.root, tearoff=False)
        file_menu = tk.Menu(menu, tearoff=False)
        file_menu.add_command(label="프로젝트 폴더 열기…", accelerator="Ctrl+O", command=self.choose_project)
        file_menu.add_command(label="상태 새로고침", accelerator="F5", command=self.refresh_project)
        file_menu.add_separator()
        file_menu.add_command(label="끝내기", command=self.close)
        menu.add_cascade(label="파일", menu=file_menu)
        view = tk.Menu(menu, tearoff=False)
        view.add_command(label="적용될 safe-mode 정책", command=lambda: self.show_description("policy"))
        view.add_command(label="적용될 커밋/PR 컨벤션", command=lambda: self.show_description("convention"))
        menu.add_cascade(label="보기", menu=view)
        tools = tk.Menu(menu, tearoff=False)
        tools.add_command(label="API Key 설정…", command=self.open_key_dialog)
        tools.add_command(label="고급 옵션…", command=self.open_advanced)
        tools.add_separator()
        tools.add_command(label="바탕화면 바로가기 만들기", command=self.make_shortcut,
                          state="normal" if sys.platform == "win32" else "disabled")
        tools.add_command(label="정보", command=self.show_about)
        menu.add_cascade(label="도구", menu=tools)
        self.root.configure(menu=menu)

    def _build_header(self) -> None:
        head = ttk.Frame(self.root)
        head.pack(fill="x", padx=self.px(14), pady=(self.px(10), self.px(8)))
        head.columnconfigure(1, weight=1)
        ttk.Label(head, text="프로젝트", style="Title.TLabel").grid(row=0, column=0, sticky="w", padx=(0, self.px(12)))
        self.project_box = ttk.Combobox(head, textvariable=self.project_var, values=self.settings.recent)
        self.project_box.grid(row=0, column=1, sticky="ew")
        self.project_box.bind("<<ComboboxSelected>>", lambda _e: self.set_project(self.project_var.get()))
        self.project_box.bind("<Return>", lambda _e: self.set_project(self.project_var.get()))
        self.project_box.bind("<FocusOut>", lambda _e: self._sync_project())
        self.project_box.bind("<MouseWheel>", lambda _e: "break")  # 휠을 굴리다 프로젝트가 바뀌지 않게
        self.choose_button = ttk.Button(head, text="폴더 선택…", command=self.choose_project)
        self.choose_button.grid(row=0, column=2, padx=(self.px(8), 0))
        self.refresh_button = ttk.Button(head, text="새로고침", command=self.refresh_project)
        self.refresh_button.grid(row=0, column=3, padx=(self.px(6), 0))
        self.project_label = ttk.Label(head, text="", style="Muted.TLabel")
        self.project_label.grid(row=1, column=1, sticky="w", pady=(self.px(5), 0))
        key = ttk.Frame(head)
        key.grid(row=1, column=2, columnspan=2, sticky="e", pady=(self.px(5), 0))
        self.key_label = ttk.Label(key, text="", style="Muted.TLabel")
        self.key_label.pack(side="left", padx=(0, self.px(8)))
        self.key_button = ttk.Button(key, text="API Key 설정", style="Small.TButton", command=self.open_key_dialog)
        self.key_button.pack(side="left")

    def _build_options(self, parent: tk.Misc) -> ttk.Frame:
        frame = ttk.Frame(parent, style="Outer.TFrame", padding=self.px(12), width=self.px(340))
        frame.pack_propagate(False)

        # 버튼을 먼저 아래에 붙이고 옵션은 스크롤되게 해, 창이 작아져도 safe-mode 와 버튼을 쓸 수 있다.
        actions = ttk.Frame(frame, style="Card.TFrame")
        actions.pack(side="bottom", fill="x", pady=(self.px(8), 0))
        slot = ttk.Frame(actions, style="Card.TFrame", height=self.px(6))
        slot.pack(fill="x", pady=(0, self.px(6)))
        slot.pack_propagate(False)
        self.progress = ttk.Progressbar(slot, mode="indeterminate", style="Busy.Horizontal.TProgressbar")  # 작업 중에만 표시
        outer = self._scroll_area(frame)

        def section(title: str, top: int = 12) -> None:
            ttk.Label(outer, text=title, style="CardBold.TLabel").pack(anchor="w", pady=(self.px(top), self.px(4)))

        self.generate_button = ttk.Button(actions, text="초안 생성 (API 1회)", style="Primary.TButton", command=self.generate)
        self.generate_button.pack(fill="x")
        self.preview_button = ttk.Button(actions, text="전송 내용 미리보기 (비용 0)", command=self.preview)
        self.preview_button.pack(fill="x", pady=(self.px(6), 0))

        section("1. 무엇을 만들까요?", top=0)
        self.kind_buttons = []
        for value, label, _hint in KIND_CHOICES:
            button = ttk.Radiobutton(outer, text=label, value=value, variable=self.kind_var, style="Card.TRadiobutton", command=self._apply_kind)
            button.pack(anchor="w")
            self.kind_buttons.append(button)
        self.kind_hint = ttk.Label(outer, text="", style="CardMuted.TLabel")
        self.kind_hint.pack(anchor="w", padx=(self.px(22), 0))

        section("2. 변경 이유 (선택)")
        holder, self.context_text = self.scrolled_text(outer, height=3, scroll=False)
        holder.pack(fill="x")
        ttk.Label(outer, text="왜 바꿨는지 적으면 결과가 더 정확해집니다.", style="CardMuted.TLabel").pack(anchor="w", pady=(self.px(2), 0))

        section("3. 형식")
        self.convention_box = ttk.Combobox(outer, textvariable=self.convention_var, state="readonly")
        self.convention_box.configure(values=[*self._convention_specs, PICK_CONVENTION])
        self.convention_box.pack(fill="x")
        self.convention_box.bind("<<ComboboxSelected>>", lambda _e: self._on_convention())
        self.convention_box.bind("<MouseWheel>", lambda _e: "break")
        self.convention_label = ttk.Label(outer, text="", style="CardMuted.TLabel", wraplength=self.px(290))
        self.convention_label.pack(anchor="w", pady=(self.px(2), 0))
        row = ttk.Frame(outer, style="Card.TFrame")
        row.pack(fill="x", pady=(self.px(6), 0))
        row.columnconfigure((1, 3), weight=1)
        ttk.Label(row, text="기준 브랜치", style="CardPlain.TLabel").grid(row=0, column=0, sticky="w")
        self.base_entry = ttk.Entry(row, textvariable=self.base_var, width=8)
        self.base_entry.grid(row=0, column=1, sticky="ew", padx=(self.px(6), self.px(10)))
        ttk.Label(row, text="이슈 #", style="CardPlain.TLabel").grid(row=0, column=2, sticky="w")
        self.issue_entry = ttk.Entry(row, textvariable=self.issue_var, width=5)
        self.issue_entry.grid(row=0, column=3, sticky="ew", padx=(self.px(6), 0))

        section("4. 안전")
        self.safe_check = ttk.Checkbutton(outer, text="safe-mode (민감정보 가리기 + 전송량 제한)", variable=self.safe_var, style="Card.TCheckbutton")
        self.safe_check.pack(anchor="w")

        bar = ttk.Frame(outer, style="Card.TFrame")
        bar.pack(fill="x", pady=(self.px(10), 0))
        ttk.Button(bar, text="고급 옵션…", style="Small.TButton", command=self.open_advanced).pack(side="left")
        self.advanced_label = ttk.Label(outer, text="", style="CardMuted.TLabel", wraplength=self.px(290))
        self.advanced_label.pack(anchor="w", pady=(self.px(3), 0))
        return frame

    def _scroll_area(self, parent: tk.Misc) -> ttk.Frame:
        """세로로 스크롤되는 영역. 내용이 다 보이면 스크롤바를 숨긴다."""
        canvas = tk.Canvas(parent, bg=CARD, highlightthickness=0, borderwidth=0, width=10, height=10)
        bar = ttk.Scrollbar(parent, command=canvas.yview)
        inner = ttk.Frame(canvas, style="Card.TFrame")
        window = canvas.create_window(0, 0, window=inner, anchor="nw")
        canvas.pack(side="left", fill="both", expand=True)

        def fit(_event: Any = None) -> None:
            canvas.itemconfigure(window, width=canvas.winfo_width())
            canvas.configure(scrollregion=(0, 0, 1, inner.winfo_reqheight()))
            overflow = inner.winfo_reqheight() > canvas.winfo_height() > 1
            if overflow and not bar.winfo_manager():
                bar.pack(side="right", fill="y", before=canvas)
            elif not overflow and bar.winfo_manager():
                bar.pack_forget()
                canvas.yview_moveto(0)

        def wheel(event: Any) -> None:
            if bar.winfo_manager():
                canvas.yview_scroll(-1 if event.delta > 0 else 1, "units")

        canvas.configure(yscrollcommand=bar.set, yscrollincrement=self.px(24))
        canvas.bind("<Configure>", fit)
        inner.bind("<Configure>", fit)
        for widget in (canvas, inner):
            widget.bind("<Enter>", lambda _e: self.root.bind_all("<MouseWheel>", wheel))
        canvas.bind("<Leave>", lambda _e: self.root.unbind_all("<MouseWheel>"))
        return inner

    def _build_results(self, parent: tk.Misc) -> ttk.Frame:
        outer = ttk.Frame(parent)
        self.tabs = ttk.Notebook(outer)
        self.tabs.pack(fill="both", expand=True, padx=(self.px(10), 0))

        # 초안 -----------------------------------------------------------
        self.draft_tab = ttk.Frame(self.tabs, style="Card.TFrame", padding=(self.px(14), self.px(10)))
        self.tabs.add(self.draft_tab, text="초안")
        self.placeholder = ttk.Label(
            self.draft_tab, style="CardMuted.TLabel", justify="left",
            text=(
                "1) 위에서 Git 프로젝트 폴더를 고릅니다.\n"
                "2) 커밋할 파일을 git add 해 둡니다. (PR 초안은 브랜치에 커밋된 변경을 봅니다)\n"
                "3) [전송 내용 미리보기]로 외부에 나갈 내용을 확인하고\n"
                "4) [초안 생성]을 누르면 여기에서 바로 고치고 복사할 수 있습니다.\n\n"
                "이 앱은 초안까지만 만듭니다. git commit, push, PR 생성은 직접 하세요."
            ),
        )
        self.placeholder.pack(anchor="nw", pady=self.px(6))
        self.result_frame = ttk.Frame(self.draft_tab, style="Card.TFrame")
        self.result_frame.columnconfigure(0, weight=1)
        self.result_label = ttk.Label(self.result_frame, text="", style="CardBold.TLabel", wraplength=self.px(760), justify="left")
        self.result_label.grid(row=0, column=0, sticky="ew")
        self.summary_label = ttk.Label(self.result_frame, text="", style="CardMuted.TLabel", wraplength=self.px(760), justify="left")
        self.summary_label.grid(row=1, column=0, sticky="ew")
        self.boxes: Dict[str, DraftBox] = {
            COMMIT: DraftBox(self.result_frame, self, COMMIT, "커밋 메시지", "commit_msg.txt", 6),
            PR_TITLE: DraftBox(self.result_frame, self, PR_TITLE, "PR 제목", "pr_title.txt", 1),
            PR_BODY: DraftBox(self.result_frame, self, PR_BODY, "PR 본문", "pr_body.md", 10),
        }
        ttk.Label(self.result_frame, text="검증 결과  (문구를 고치면 자동으로 다시 검사합니다)", style="CardBold.TLabel").grid(
            row=5, column=0, sticky="w", pady=(self.px(10), self.px(3)))
        holder, self.check_text = self.scrolled_text(self.result_frame, height=6, readonly=True)
        holder.grid(row=6, column=0, sticky="ew")
        for level, color in LEVEL_COLOR.items():
            self.check_text.tag_configure(level, foreground=color)

        # 변경 파일 --------------------------------------------------------
        files = ttk.Frame(self.tabs, style="Card.TFrame", padding=self.px(10))
        self.tabs.add(files, text="변경 파일")
        columns = (("change", "종류", 60, "center"), ("path", "파일", 400, "w"), ("add", "+", 60, "e"), ("del", "-", 60, "e"), ("note", "전송", 240, "w"))
        self.file_tree = ttk.Treeview(files, columns=[c[0] for c in columns], show="headings", selectmode="browse")
        for name, label, width, anchor in columns:
            self.file_tree.heading(name, text=label)
            self.file_tree.column(name, width=self.px(width), anchor=anchor, stretch=name in ("path", "note"))
        bar = ttk.Scrollbar(files, command=self.file_tree.yview)
        self.file_tree.configure(yscrollcommand=bar.set)
        bar.pack(side="right", fill="y")
        self.file_tree.pack(fill="both", expand=True)

        # 전송 내용 / 로그 ---------------------------------------------------
        self.request_tab = ttk.Frame(self.tabs, style="Card.TFrame", padding=self.px(10))
        self.tabs.add(self.request_tab, text="전송 내용")
        holder, self.request_text = self.scrolled_text(self.request_tab, readonly=True, mono=True)
        holder.pack(fill="both", expand=True)
        self.log_tab = ttk.Frame(self.tabs, style="Card.TFrame", padding=self.px(10))
        self.tabs.add(self.log_tab, text="로그")
        holder, self.log_text = self.scrolled_text(self.log_tab, readonly=True, mono=True)
        holder.pack(fill="both", expand=True)
        for tag, color in LOG_COLOR.items():
            self.log_text.tag_configure(tag, foreground=color)
        return outer

    def _build_status(self) -> None:
        bar = ttk.Frame(self.root)
        bar.pack(side="bottom", fill="x", padx=self.px(14), pady=self.px(6))
        self.status_label = ttk.Label(bar, text="", style="Muted.TLabel")
        self.status_label.pack(side="left")
        self.usage_label = ttk.Label(bar, text="이번에 연 뒤 API 호출 0회", style="Muted.TLabel")
        self.usage_label.pack(side="right")

    def _bind_keys(self) -> None:
        self.root.bind("<Control-o>", lambda _e: self.choose_project())
        self.root.bind("<F5>", lambda _e: self.refresh_project())
        self.root.bind("<Control-Return>", self._on_generate_key)
        self.root.bind("<FocusIn>", self._on_focus)

    def _on_generate_key(self, _event: Any) -> str:
        self.generate()
        return "break"

    def scrolled_text(
        self, parent: tk.Misc, height: int = 8, readonly: bool = False, mono: bool = False, scroll: bool = True, undo: bool = False
    ) -> Tuple[tk.Frame, tk.Text]:
        frame = tk.Frame(parent, bg=BORDER, padx=1, pady=1)
        text = tk.Text(
            frame, height=height, width=10, wrap="word", undo=undo, relief="flat", borderwidth=0, highlightthickness=0,
            padx=self.px(8), pady=self.px(5), bg="#FAFBFC" if readonly else "#FFFFFF", fg=TEXT, insertbackground=TEXT,
            selectbackground="#BFD3FB", selectforeground=TEXT, font="TkFixedFont" if mono else "TkTextFont",
        )
        if scroll:
            bar = ttk.Scrollbar(frame, command=text.yview)
            text.configure(yscrollcommand=bar.set)
            bar.pack(side="right", fill="y")
        text.pack(side="left", fill="both", expand=True)
        # Tab 은 들여쓰기 대신 다음 칸으로 이동한다(키보드만으로 조작).
        text.bind("<Tab>", lambda e: (e.widget.tk_focusNext().focus(), "break")[1])
        text.bind("<Control-Return>", self._on_generate_key)  # Text 의 기본 동작(줄바꿈)보다 먼저 처리
        if readonly:
            text.configure(state="disabled")
        return frame, text

    # ------------------------------------------------------------------
    # 작업 스레드
    # ------------------------------------------------------------------
    def _start(self, work: Callable[[Callable[[str, str], None]], Any], done: Callable[[Any], None], failed: Callable[[AppError], None]) -> int:
        self._next_token += 1
        token = self._next_token
        self._callbacks[token] = (done, failed)

        def target() -> None:
            try:
                result = work(lambda tag, message: self._events.put(_Event("log", token, (tag, message))))
            except AppError as exc:
                self._events.put(_Event("error", token, exc))
            except Exception as exc:  # 작업 스레드의 오류를 잃어버리지 않는다
                self._events.put(_Event("error", token, AppError("예상하지 못한 오류", f"{type(exc).__name__}: {exc}")))
            else:
                self._events.put(_Event("done", token, result))

        threading.Thread(target=target, daemon=True).start()
        return token

    def _poll(self) -> None:
        self.process_events()
        self.root.after(POLL_MS, self._poll)

    def process_events(self) -> None:
        while True:
            try:
                event = self._events.get_nowait()
            except queue.Empty:
                return
            if event.kind == "log":
                self.add_log(*event.payload)
                continue
            done, failed = self._callbacks.pop(event.token)
            (done if event.kind == "done" else failed)(event.payload)

    def _set_busy(self, busy: bool, message: str = "") -> None:
        self.busy = busy
        if busy:
            self.progress.pack(fill="both", expand=True)
            self.progress.start(12)
        else:
            self.progress.stop()
            self.progress.pack_forget()
        for widget in (self.choose_button, self.refresh_button, self.key_button, self.project_box):
            widget.state(["disabled"] if busy else ["!disabled"])
        self._update_buttons()
        if message:
            self.set_status(message)

    def _update_buttons(self) -> None:
        ready = not self.busy and self.info.ok
        for button in (self.generate_button, self.preview_button):
            button.state(["!disabled"] if ready else ["disabled"])

    # ------------------------------------------------------------------
    # 프로젝트 / API Key 상태
    # ------------------------------------------------------------------
    def choose_project(self) -> None:
        if self.busy:
            return
        path = self.dialogs.ask_folder(self.info.path if os.path.isdir(self.info.path) else "")
        if path:
            self.set_project(path)

    def set_project(self, path: str) -> None:
        path = path.strip().strip('"')
        path = os.path.normpath(path) if path else ""
        self.project_var.set(path)
        self.project_box.xview_moveto(1)  # 긴 경로는 폴더 이름이 있는 끝부분을 보여 준다
        self.refresh_project(path)

    def _sync_project(self) -> bool:
        """경로를 입력만 하고 Enter 를 누르지 않은 경우, 보이는 폴더와 다른 폴더로 실행하지 않도록 맞춘다."""
        typed = self.project_var.get().strip().strip('"')
        if self.busy or (os.path.normpath(typed) if typed else "") == self.info.path:
            return True
        self.set_project(typed)
        return False

    def refresh_project(self, path: Optional[str] = None) -> None:
        """git status 를 작업 스레드에서 읽는다. 여러 번 눌러도 마지막 요청의 결과만 반영한다."""
        if self.busy:
            return
        if path is None:
            if not self._sync_project():
                return
            path = self.info.path
        self._last_refresh = time.monotonic()
        if path != self.info.path:
            self.info = ProjectInfo(path=path, error="확인 중…")
            self._show_project()
        self._inspect_token = self._start(
            lambda _log: service.inspect_project(path),
            lambda info: self._on_project(info, token),
            lambda exc: self._on_project(ProjectInfo(path=path, error=exc.message), token),
        )
        token = self._inspect_token

    def _on_project(self, info: ProjectInfo, token: int) -> None:
        if token != self._inspect_token:
            return
        self.info = info
        if info.ok and (not self.settings.recent or self.settings.recent[0] != info.path):
            self.settings.remember_project(info.path)
            self.project_box.configure(values=self.settings.recent)
            settings_store.save(self.settings)
        self._show_project()

    def _show_project(self) -> None:
        self.project_label.configure(text=self.info.summary(), foreground=MUTED if self.info.ok else RED)
        self._show_convention()
        self._update_buttons()

    def _on_focus(self, event: Any) -> None:
        """다른 프로그램에서 git add 하고 돌아왔을 때 상태를 다시 읽는다."""
        if event.widget is self.root and not self.busy and self.info.path and time.monotonic() - self._last_refresh > REFRESH_INTERVAL:
            self.refresh_project(self.info.path)

    def refresh_key_status(self) -> None:
        status = service.api_key_status()
        self.key_label.configure(text=f"API Key: {status.text}", foreground=GREEN if status.ok else RED)

    # ------------------------------------------------------------------
    # 옵션
    # ------------------------------------------------------------------
    def _apply_kind(self) -> None:
        kind = self.kind_var.get()
        self.kind_hint.configure(text=next(hint for value, _label, hint in KIND_CHOICES if value == kind))
        state = ["!disabled"] if kind in ("pr", "all") else ["disabled"]
        self.base_entry.state(state)
        self.issue_entry.state(state)

    def _on_convention(self) -> None:
        self.convention_box.selection_clear()
        label = self.convention_var.get()
        if label == PICK_CONVENTION:
            path = self.dialogs.ask_open_json("팀 컨벤션 JSON 선택", self.info.path if self.info.ok else "")
            if not path:
                self.convention_var.set(self._convention_label)
                return
            label = f"파일: {os.path.basename(path)}"
            self._convention_specs[label] = os.path.normpath(path)
            self.convention_box.configure(values=[*self._convention_specs, PICK_CONVENTION])
            self.convention_var.set(label)
        self._convention_label = label
        self._show_convention()

    def _show_convention(self) -> None:
        spec = self._convention_specs.get(self._convention_label, "")
        if spec:
            text = spec if os.path.isabs(spec) else ""
        else:
            text = f"→ {self.info.convention}" if self.info.ok and self.info.convention else ""
        self.convention_label.configure(text=text)

    def options(self) -> AppOptions:
        values = {name: var.get() for name, var in self.advanced.items()}
        return AppOptions(
            project=self.info.path,
            kind=self.kind_var.get(),
            context=self.context_text.get("1.0", "end-1c"),
            convention=self._convention_specs.get(self._convention_label, ""),
            issue=self.issue_var.get(),
            base=self.base_var.get(),
            safe_mode=self.safe_var.get(),
            mask_patterns=list(self.mask_patterns),
            exclude_files=list(self.exclude_files),
            **values,
        )

    def _update_advanced_summary(self) -> None:
        a = {name: var.get().strip() for name, var in self.advanced.items()}
        text = f"{a['model'] or config.DEFAULT_MODEL} · temperature {a['temperature'] or config.DEFAULT_TEMPERATURE}"
        text += f" · max_tokens {a['max_tokens'] or config.DEFAULT_MAX_TOKENS} · effort {a['effort'] or config.DEFAULT_EFFORT}"
        changed = [n for n in ("safe_mode_config", "max_files", "max_lines", "max_lines_per_file") if a[n]]
        if changed or self.mask_patterns or self.exclude_files:
            text += " · safe-mode 정책 조정됨"
        self.advanced_label.configure(text=text)

    def open_advanced(self) -> None:
        AdvancedDialog(self)

    def apply_advanced(self, mask_patterns: List[str], exclude_files: List[str]) -> None:
        self.mask_patterns, self.exclude_files = mask_patterns, exclude_files
        self._update_advanced_summary()

    # ------------------------------------------------------------------
    # 생성 / 미리보기
    # ------------------------------------------------------------------
    def preview(self) -> None:
        if self._ready():
            self._run(dry_run=True)

    def _ready(self) -> bool:
        if self.busy:
            return False
        if not self._sync_project():
            self.set_status("입력한 폴더를 확인하는 중입니다. 상태를 확인한 뒤 다시 눌러 주세요.")
            return False
        return self.info.ok

    def generate(self) -> None:
        if not self._ready():
            return
        if not self.safe_var.get() and not self.dialogs.confirm(
            "safe-mode 꺼짐",
            "safe-mode 가 꺼져 있어 diff 가 마스킹 없이 외부 AI API 로 전송됩니다.\n"
            "API Key·비밀번호·개인정보가 섞여 있으면 그대로 나갑니다. 계속할까요?",
        ):
            return
        if self.is_edited() and not self.dialogs.confirm("고친 내용", "직접 고친 초안이 새 결과로 바뀝니다. 계속할까요?"):
            return
        self._run(dry_run=False)

    def _run(self, dry_run: bool) -> None:
        options = self.options()
        try:  # 잘못된 옵션은 작업을 시작하기 전에 알린다
            argv = service.to_argv(options, dry_run)
            service.build_args(argv)
        except AppError as exc:
            self._show_error(exc)
            return
        self._remember_options(options)
        self.add_log("CMD", f"── {time.strftime('%H:%M:%S')}  {options.project}")
        self.add_log("CMD", "$ python main.py " + _join(argv))
        label = "전송 내용을 준비하는 중…" if dry_run else "AI 응답을 기다리는 중… (보통 5~20초)"
        self._set_busy(True, label)
        self._start(
            lambda log: self._run_job(options, dry_run, log),
            lambda outcome: self._on_outcome(outcome, options, dry_run),
            self._on_job_error,
        )

    def _on_outcome(self, outcome: cli.Outcome, options: AppOptions, dry_run: bool) -> None:
        self._set_busy(False)
        if outcome.no_changes:
            self.set_status("변경 사항이 없습니다.")
            message = "변경 사항이 없어 API 를 호출하지 않았습니다."
            if outcome.status.untracked:
                message += (f"\n\n추적되지 않은 새 파일 {len(outcome.status.untracked)}개는 git diff 에 나타나지 않습니다. "
                            "git add 한 뒤 다시 실행하세요.")
            self.dialogs.info("변경 사항 없음", message)
        else:
            self._show_files(outcome)
            self._set_text(self.request_text, service.request_preview(outcome))
            if dry_run:
                self.tabs.select(self.request_tab)
                self.set_status("미리보기 완료: API 를 호출하지 않았습니다. 실제로 전송될 내용입니다.")
            else:
                self._show_result(outcome, options)
        self.refresh_project(self.info.path)

    def _on_job_error(self, exc: AppError) -> None:
        self._set_busy(False, f"실패: {exc.title}")
        self._count_usage(exc.attempts, None)
        self.add_log("ERROR", exc.message)
        self._show_error(exc)

    def _show_error(self, exc: AppError) -> None:
        if exc.kind == "api_key":
            if self.dialogs.confirm(exc.title, "API Key 가 없거나 형식이 올바르지 않습니다.\n지금 설정 창을 열까요?"):
                self.open_key_dialog()
            return
        self.dialogs.error(exc.title, exc.message)

    def _show_files(self, outcome: cli.Outcome) -> None:
        self.file_tree.delete(*self.file_tree.get_children())
        for pf in outcome.prepared:
            f = pf.source
            note = pf.note or f"{pf.sent_lines}줄 전송"
            self.file_tree.insert("", "end", values=(f.change, f.display_path, f"+{f.additions}", f"-{f.deletions}", note))

    def _show_result(self, outcome: cli.Outcome, options: AppOptions) -> None:
        self.outcome = outcome
        self.placeholder.pack_forget()
        self.result_frame.pack(fill="both", expand=True)
        for row, (key, box) in enumerate(self.boxes.items(), start=2):
            self.result_frame.rowconfigure(row, weight=0)
            if key in outcome.texts:
                box.set(outcome.texts[key])
                box.grid(row=row, column=0, sticky="nsew")
                if key != PR_TITLE:
                    self.result_frame.rowconfigure(row, weight=3 if key == PR_BODY else 2)
            else:
                box.grid_forget()
        diff = outcome.diff
        self.result_label.configure(
            text=f"{os.path.basename(options.project)} · {outcome.status.branch} · {diff.label} · {len(diff.files)}개 파일 (+{diff.additions}/-{diff.deletions})")
        self.summary_label.configure(text=f"AI 요약: {outcome.summary}" if outcome.summary else "")
        self._show_checks(outcome.checks)
        self._update_counters()
        self.tabs.select(self.draft_tab)
        resp = outcome.response
        if resp is not None:
            cost = estimate_cost(resp.model, resp.input_tokens, resp.output_tokens)
            self._count_usage(resp.attempts, cost)
            cost_text = f" · 예상 비용 ${cost:.4f}" if cost is not None else ""
            self.set_status(f"생성 완료: API {resp.attempts}회 · 입력 {resp.input_tokens:,} / 출력 {resp.output_tokens:,} 토큰 · {resp.elapsed:.1f}초{cost_text}")
        self.add_log("DONE", f"{cli.KIND_LABEL[outcome.kind]} 생성 완료")

    def _count_usage(self, calls: int, cost: Optional[float]) -> None:
        self.api_calls += calls
        self.total_cost += cost or 0.0
        cost_text = f" · 누적 예상 ${self.total_cost:.4f}" if self.total_cost else ""
        self.usage_label.configure(text=f"이번에 연 뒤 API 호출 {self.api_calls}회{cost_text}")

    # ------------------------------------------------------------------
    # 초안 편집 / 검증 / 복사 / 저장
    # ------------------------------------------------------------------
    def current_texts(self) -> Dict[str, str]:
        return {key: self.boxes[key].get() for key in self.outcome.texts} if self.outcome else {}

    def is_edited(self) -> bool:
        return self.outcome is not None and any(
            text != self.outcome.texts[key].strip("\n") for key, text in self.current_texts().items())

    def on_draft_edited(self) -> None:
        if self.outcome is None:
            return
        self._update_counters()
        if self._revalidate_id is not None:
            self.root.after_cancel(self._revalidate_id)
        self._revalidate_id = self.root.after(REVALIDATE_MS, self.revalidate)

    def revalidate(self) -> None:
        self._revalidate_id = None
        if self.outcome is None:
            return
        edited = self.is_edited()  # 원래대로 되돌렸으면 생성 때의 결과([보정] 기록 포함)를 다시 보여 준다
        self._show_checks(service.revalidate(self.outcome, self.current_texts()) if edited else self.outcome.checks)

    def _update_counters(self) -> None:
        if self.outcome is None:
            return
        conv, texts = self.outcome.convention, self.current_texts()
        limits = {COMMIT: conv.commit.subject_max, PR_TITLE: conv.pr.title_max}
        for key, limit in limits.items():
            if key in texts:
                n = len(texts[key].split("\n", 1)[0])
                self.boxes[key].counter.configure(text=f"제목 {n}자 / {limit}자", foreground=MUTED if n <= limit else AMBER)

    def _show_checks(self, checks: List[Check]) -> None:
        self.check_text.configure(state="normal")
        self.check_text.delete("1.0", "end")
        for check in checks:
            self.check_text.insert("end", f"[{check.level}] ", check.level)
            self.check_text.insert("end", check.message + "\n")
        self.check_text.insert("end", "※ 생성된 문구는 초안입니다. 내용을 검토한 뒤 적용하세요.")
        self.check_text.configure(state="disabled")

    def copy_draft(self, box: DraftBox) -> None:
        self.root.clipboard_clear()
        self.root.clipboard_append(box.get())
        self.set_status(f"복사했습니다: {box.label}")

    def save_draft(self, box: DraftBox) -> None:
        path = self.dialogs.ask_save(box.file_name, self.settings.save_dir or os.path.expanduser("~"))
        if not path:
            return
        try:
            service.save_text(path, box.get())
        except AppError as exc:
            self._show_error(exc)
            return
        self.settings.save_dir = os.path.dirname(path)
        settings_store.save(self.settings)
        self.add_log("DONE", f"저장했습니다: {path}")
        if box.key == COMMIT:
            self.add_log("INFO", f'커밋에 적용하려면(에디터에서 한 번 더 검토): git commit -e -F "{path}"')
        self.set_status(f"저장했습니다: {os.path.basename(path)}  (경로와 적용 명령은 로그 탭)")

    # ------------------------------------------------------------------
    # 기타
    # ------------------------------------------------------------------
    def add_log(self, tag: str, message: str) -> None:
        lines = message.splitlines() or [""]
        head = "" if tag == "CMD" else f"[{tag}] "
        self.log_text.configure(state="normal")
        self.log_text.insert("end", head + lines[0] + "\n" + "".join(" " * len(head) + line + "\n" for line in lines[1:]), tag)
        self.log_text.configure(state="disabled")
        self.log_text.see("end")

    def set_status(self, text: str) -> None:
        self.status_label.configure(text=text)

    def _set_text(self, widget: tk.Text, value: str) -> None:
        widget.configure(state="normal")
        widget.delete("1.0", "end")
        widget.insert("1.0", value)
        widget.configure(state="disabled")

    def show_description(self, what: str) -> None:
        if self.busy:
            return
        try:
            text = service.describe(self.options(), what)
        except AppError as exc:
            self._show_error(exc)
            return
        TextDialog(self, "safe-mode 정책" if what == "policy" else "커밋/PR 컨벤션", text)

    def open_key_dialog(self) -> None:
        if not self.busy:
            KeyDialog(self)

    def make_shortcut(self) -> None:
        try:
            path = create_desktop_shortcut()
        except ShortcutError as exc:
            self.dialogs.error("바로가기", str(exc))
            return
        self.dialogs.info("바로가기", f"바탕화면 바로가기를 만들었습니다.\n{path}")

    def show_about(self) -> None:
        self.dialogs.info(
            "정보",
            f"ai-gitgen {__version__}\n\n"
            "git status / git diff 로 모은 변경을 Claude API 로 요약해 커밋 메시지와 PR 초안을 만듭니다.\n"
            "CLI(python main.py commit | pr | all)와 같은 기능이며, 초안까지만 만듭니다.",
        )

    def _remember_options(self, options: AppOptions) -> None:
        for name in ("kind", "convention", "model", "temperature", "max_tokens", "effort", "timeout"):
            setattr(self.settings, name, getattr(options, name))
        settings_store.save(self.settings)

    def _on_callback_error(self, exc_type: Any, exc: BaseException, _tb: Any) -> None:
        self.add_log("ERROR", f"화면 오류: {exc_type.__name__}: {exc}")
        self.dialogs.error("예상하지 못한 오류", f"{exc_type.__name__}: {exc}")

    def close(self) -> None:
        if self.busy and not self.dialogs.confirm("작업 중", "AI 응답을 기다리는 중입니다. 닫으면 결과를 받을 수 없습니다(비용은 발생). 닫을까요?"):
            return
        if not self.busy and self.is_edited() and not self.dialogs.confirm("고친 내용", "직접 고친 초안이 있습니다. 저장하지 않고 닫을까요?"):
            return
        self.root.destroy()


# ---------------------------------------------------------------------------
# 보조 창
# ---------------------------------------------------------------------------
class _Dialog(tk.Toplevel):
    def __init__(self, app: AppWindow, title: str, resizable: bool = False) -> None:
        super().__init__(app.root, bg=CARD)
        self.app = app
        self.title(title)
        self.transient(app.root)
        self.resizable(resizable, resizable)
        self.bind("<Escape>", lambda _e: self.destroy())
        self.body = ttk.Frame(self, style="Card.TFrame", padding=app.px(16))
        self.body.pack(fill="both", expand=True)

    def show(self) -> None:
        self.update_idletasks()
        root = self.app.root
        x = root.winfo_rootx() + max(0, (root.winfo_width() - self.winfo_reqwidth()) // 2)
        y = root.winfo_rooty() + max(0, (root.winfo_height() - self.winfo_reqheight()) // 3)
        self.geometry(f"+{x}+{y}")
        try:
            self.grab_set()
        except tk.TclError:
            pass  # 창이 아직 보이지 않는 환경(테스트 등)


class KeyDialog(_Dialog):
    def __init__(self, app: AppWindow) -> None:
        super().__init__(app, "API Key 설정")
        px = app.px
        ttk.Label(self.body, text="Claude API Key", style="CardBold.TLabel").pack(anchor="w")
        self.entry = ttk.Entry(self.body, show="•", width=52)
        self.entry.pack(fill="x", pady=(px(4), px(6)))
        ttk.Label(
            self.body, style="CardMuted.TLabel", justify="left", wraplength=px(440),
            text=f"{config.ENV_FILE} 파일에 {config.API_KEY_ENV_VARS[0]} 로 저장합니다.\n"
                 "이 파일은 .gitignore 로 커밋에서 제외되며, 실행할 때 환경변수로 불러옵니다. 저장된 키는 다시 표시하지 않습니다.",
        ).pack(anchor="w")
        bar = ttk.Frame(self.body, style="Card.TFrame")
        bar.pack(fill="x", pady=(px(14), 0))
        ttk.Button(bar, text="저장", style="Primary.TButton", command=self.save).pack(side="right")
        ttk.Button(bar, text="취소", command=self.destroy).pack(side="right", padx=px(8))
        self.entry.bind("<Return>", lambda _e: self.save())
        self.show()
        self.entry.focus_set()

    def save(self) -> None:
        try:
            message = service.save_api_key(self.entry.get())
        except AppError as exc:
            self.app.dialogs.error(exc.title, exc.message)
            return
        self.destroy()
        self.app.refresh_key_status()
        self.app.set_status(message.splitlines()[-1])


class AdvancedDialog(_Dialog):
    def __init__(self, app: AppWindow) -> None:
        super().__init__(app, "고급 옵션")
        px, body = app.px, self.body
        body.columnconfigure(1, weight=1)
        row = 0

        def heading(text: str) -> None:
            nonlocal row
            ttk.Label(body, text=text, style="CardBold.TLabel").grid(row=row, column=0, columnspan=3, sticky="w", pady=(px(10) if row else 0, px(4)))
            row += 1

        def line(label: str, name: str, hint: str, choices: Optional[List[str]] = None, readonly: bool = False) -> None:
            nonlocal row
            ttk.Label(body, text=label, style="CardPlain.TLabel").grid(row=row, column=0, sticky="w", padx=(0, px(12)), pady=px(2))
            var = app.advanced[name]
            if choices:
                widget: ttk.Widget = ttk.Combobox(body, textvariable=var, values=choices, width=28, state="readonly" if readonly else "normal")
            else:
                widget = ttk.Entry(body, textvariable=var, width=30)
            widget.grid(row=row, column=1, sticky="ew", pady=px(2))
            ttk.Label(body, text=hint, style="CardMuted.TLabel").grid(row=row, column=2, sticky="w", padx=(px(10), 0))
            row += 1

        heading("AI API")
        line("모델", "model", f"기본 {config.DEFAULT_MODEL}", list(config.MODEL_PRICES))
        line("temperature", "temperature", "0.0~1.0, 낮을수록 일관된 문구")
        line("max_tokens", "max_tokens", "응답 길이·비용 상한")
        line("effort", "effort", "모델이 들이는 노력", list(config.EFFORT_CHOICES), readonly=True)
        line("응답 대기(초)", "timeout", "넘으면 오류로 알림")
        heading("safe-mode 정책 (비워 두면 .ai-gitgen.json → 기본값)")
        line("정책 파일", "safe_mode_config", "다른 .ai-gitgen.json 경로")
        line("최대 파일 수", "max_files", f"기본 {config.SAFE_MAX_FILES}")
        line("최대 줄 수", "max_lines", f"기본 {config.SAFE_MAX_LINES}")
        line("파일당 최대 줄 수", "max_lines_per_file", "0 = 제한 없음")
        self.mask_text = self._multiline(row, "마스킹 규칙 추가", "한 줄에 하나\n이름=정규식", app.mask_patterns)
        self.exclude_text = self._multiline(row + 1, "제외 파일 추가", "한 줄에 하나\n예) *.sql", app.exclude_files)
        bar = ttk.Frame(body, style="Card.TFrame")
        bar.grid(row=row + 2, column=0, columnspan=3, sticky="ew", pady=(px(14), 0))
        ttk.Button(bar, text="확인", style="Primary.TButton", command=self.apply).pack(side="right")
        ttk.Button(bar, text="기본값으로", command=self.reset).pack(side="left")
        self.protocol("WM_DELETE_WINDOW", self.apply)
        self.bind("<Escape>", lambda _e: self.apply())
        self.show()

    def _multiline(self, row: int, label: str, hint: str, values: List[str]) -> tk.Text:
        px = self.app.px
        ttk.Label(self.body, text=label, style="CardPlain.TLabel").grid(row=row, column=0, sticky="nw", pady=px(4))
        holder, text = self.app.scrolled_text(self.body, height=3, mono=True)
        holder.grid(row=row, column=1, sticky="ew", pady=px(4))
        text.insert("1.0", "\n".join(values))
        ttk.Label(self.body, text=hint, style="CardMuted.TLabel", justify="left").grid(row=row, column=2, sticky="nw", padx=(px(10), 0), pady=px(4))
        return text

    def reset(self) -> None:
        defaults = {
            "model": config.DEFAULT_MODEL,
            "temperature": str(config.DEFAULT_TEMPERATURE),
            "max_tokens": str(config.DEFAULT_MAX_TOKENS),
            "effort": config.DEFAULT_EFFORT,
            "timeout": f"{config.DEFAULT_TIMEOUT:.0f}",
        }
        for name, var in self.app.advanced.items():
            var.set(defaults.get(name, ""))
        for text in (self.mask_text, self.exclude_text):
            text.delete("1.0", "end")

    def apply(self) -> None:
        def lines(text: tk.Text) -> List[str]:
            return [line.strip() for line in text.get("1.0", "end").splitlines() if line.strip()]

        self.app.apply_advanced(lines(self.mask_text), lines(self.exclude_text))
        self.destroy()


class TextDialog(_Dialog):
    def __init__(self, app: AppWindow, title: str, text: str) -> None:
        super().__init__(app, title, resizable=True)
        holder, widget = app.scrolled_text(self.body, height=28, readonly=True, mono=True)
        widget.configure(width=100)
        holder.pack(fill="both", expand=True)
        app._set_text(widget, text)
        ttk.Button(self.body, text="닫기", command=self.destroy).pack(anchor="e", pady=(app.px(10), 0))
        self.show()


# ---------------------------------------------------------------------------
# 실행
# ---------------------------------------------------------------------------
def _join(argv: List[str]) -> str:
    return subprocess.list2cmdline(argv) if sys.platform == "win32" else " ".join(shlex.quote(a) for a in argv)


def _prepare_windows() -> None:
    """고해상도 화면에서 글자가 흐려지지 않게 하고, 작업 표시줄에 파이썬 대신 앱 아이콘을 쓴다."""
    if sys.platform != "win32":
        return
    import ctypes

    for call in (
        lambda: ctypes.windll.shcore.SetProcessDpiAwareness(1),
        lambda: ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("codyssey.ai-gitgen.app"),
    ):
        try:
            call()
        except (AttributeError, OSError):
            pass


def run(project: str) -> int:
    # 창으로 돌아올 때마다 git status 를 읽으므로, 사용자의 git 명령과 index.lock 을 다투지 않게 한다.
    os.environ.setdefault("GIT_OPTIONAL_LOCKS", "0")
    _prepare_windows()
    root = tk.Tk()
    AppWindow(root, settings_store.load(), project)
    root.mainloop()
    return 0
