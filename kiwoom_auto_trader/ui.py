from __future__ import annotations

import json
import tempfile
import tkinter as tk
import webbrowser
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from time import monotonic
from tkinter import filedialog, messagebox, ttk

from .charting import moving_average, timeframe_label
from .strategy_profile_schema import CHOICES, FIELD_LABELS, GROUP_LABELS, merge_profile, new_profile, validate_profile
from .kiwoom_api import (
    KIWOOM_HOME_PAGE,
    is_valid_account_password,
)
from .models import (
    Candle,
    DmiPoint,
    MarketSessionStatus,
    PatternState,
    StrategySettings,
    TradingBaseline,
    WatchlistQuote,
)
from .price_triggers import OneShotPriceTrigger, OneShotPriceTriggerBook
from .rest_api import KIWOOM_REST_PORTAL
from .service import AutoTradingService
from .strategy import StrategyEngine
from .storage import Storage
from .symbols import (
    clean_account_number,
    display_account_number,
    known_symbol_name,
    mask_account_number,
    normalize_symbol,
)


PATTERN_VALUE_TO_LABEL: dict[PatternState, str] = {
    "NONE": "계산 전",
    "BULLISH": "강세",
    "BEARISH": "약세",
}
ACTION_LABELS = {"BUY": "매수", "SELL": "매도", "HOLD": "대기", "NONE": "없음"}
SIDE_LABELS = {"BUY": "매수", "SELL": "매도"}
LEVEL_LABELS = {"INFO": "정보", "WARN": "주의", "ERROR": "오류"}
REST_LIVE_LABEL = "실전투자"
REST_MOCK_LABEL = "모의투자"
REALTIME_PRICE_REFRESH_MS = 100


def _account_access_confirmed(
    api_connected: bool,
    connection_method: str,
    account: str,
    password_verified: bool,
) -> bool:
    has_account = bool(clean_account_number(account))
    rest_account_verified = connection_method == "REST API"
    return bool(api_connected and has_account and (rest_account_verified or password_verified))


def _parse_order_quantity(value: str) -> int:
    text = str(value or "").strip()
    return int(text) if text.isdigit() else 0


def _percentage_input_allowed(value: str) -> bool:
    text = str(value or "").strip()
    if not text:
        return True
    if len(text) > 7 or text.count(".") > 1:
        return False
    whole, separator, fraction = text.partition(".")
    if whole and not whole.isdigit():
        return False
    if separator and fraction and not fraction.isdigit():
        return False
    return bool(whole or separator)


def _account_password_input_allowed(value: str) -> bool:
    text = str(value or "")
    return not text or (len(text) <= 8 and text.isdigit())


def _account_password_session_ready(
    connection_method: str,
    account: str,
    password_account: str,
    password: str,
) -> bool:
    if connection_method == "REST API":
        return True
    return bool(
        is_valid_account_password(password)
        and clean_account_number(account)
        and clean_account_number(account) == clean_account_number(password_account)
    )


def _parse_money_input(value: str) -> float:
    text = str(value or "").replace(",", "").strip()
    try:
        return float(text)
    except ValueError:
        return 0.0


def _baseline_validation_message(
    capital_limit: float,
    reference_price: float,
    available_funds: float,
) -> str:
    if available_funds <= 0:
        return "계좌의 주문가능금액을 먼저 불러와 주세요."
    if capital_limit <= 0:
        return "계좌 총 운용 한도금액을 0원보다 크게 입력해 주세요."
    if reference_price <= 0:
        return "키움 현재가를 먼저 불러와 주세요."
    if capital_limit >= available_funds:
        return "계좌 총 운용 한도금액은 주문가능금액보다 작아야 합니다."
    if capital_limit < reference_price:
        return "운용 한도금액은 현재 주식 1주 가격보다 작을 수 없습니다."
    return ""


def _regular_market_is_open(status: MarketSessionStatus | None) -> bool:
    return bool(status and status.is_open)


def _market_session_text(
    status: MarketSessionStatus | None,
    regular_market_open: bool | None = None,
    real_time_registered: bool = False,
) -> str:
    if status is None:
        if real_time_registered:
            return "실시간 등록 완료·다음 체결 대기"
        return "키움 장 시작 신호 대기"
    if status.is_open:
        if regular_market_open is False:
            return "장중 실시간 체결 갱신 대기"
        if "0B" in status.source.upper():
            return "정규장 장중(실시간 체결 확인)"
        return "정규장 장중"
    if status.operation_code == "0":
        return "정규장 시작 전"
    return f"정규장 비운영({status.operation_code or '미확인'})"


def _automatic_trade_readiness(
    account_ready: bool,
    symbol_ready: bool,
    quantity_ready: bool,
    baseline_ready: bool,
    authorization_ready: bool,
    automation_configured: bool,
) -> tuple[bool, tuple[str, ...]]:
    checks = (
        (account_ready, "계좌 연결"),
        (symbol_ready, "종목 세팅"),
        (quantity_ready, "주문 수량"),
        (baseline_ready, "금액 세팅"),
        (authorization_ready, "실거래 승인"),
        (automation_configured, "자동매수·자동매도 조건"),
    )
    missing = tuple(label for ready, label in checks if not ready)
    return not missing, missing


class KiwoomLoginDialog(tk.Toplevel):
    def __init__(self, parent: tk.Tk, default_user_id: str = "") -> None:
        super().__init__(parent)
        self.title("키움 ID 로그인")
        self.resizable(False, False)
        self.result: str | None = None
        self.user_id_var = tk.StringVar(value=default_user_id)

        self.transient(parent)
        self.grab_set()

        body = ttk.Frame(self, padding=18)
        body.grid(row=0, column=0, sticky="nsew")
        ttk.Label(body, text="키움증권 ID 로그인", font=("Malgun Gothic", 14, "bold")).grid(
            row=0, column=0, columnspan=2, sticky="w", pady=(0, 14)
        )
        ttk.Label(body, text="ID").grid(row=1, column=0, sticky="w", pady=(0, 8))
        user_entry = ttk.Entry(body, textvariable=self.user_id_var, width=28)
        user_entry.grid(row=1, column=1, sticky="ew", pady=(0, 8))
        ttk.Label(
            body,
            text=(
                "다음에 열리는 키움 OpenAPI+ 공식 창에서 ID, 비밀번호, 인증서를 입력하세요. "
                "앱은 비밀번호를 받거나 저장하지 않으며, 로그인된 ID가 위 ID와 일치할 때만 연결합니다."
            ),
            wraplength=360,
            foreground="#555555",
        ).grid(row=2, column=0, columnspan=2, sticky="ew", pady=(2, 14))

        buttons = ttk.Frame(body)
        buttons.grid(row=3, column=0, columnspan=2, sticky="ew")
        buttons.columnconfigure(0, weight=1)
        ttk.Button(
            buttons,
            text="키움 홈페이지 열기",
            command=lambda: webbrowser.open(KIWOOM_HOME_PAGE),
        ).grid(row=0, column=0, sticky="w")
        ttk.Button(buttons, text="OpenAPI+ 로그인", command=self._submit).grid(
            row=0, column=1, padx=(8, 0)
        )
        ttk.Button(buttons, text="취소", command=self._cancel).grid(row=0, column=2, padx=(8, 0))

        user_entry.focus_set()
        self.bind("<Return>", lambda _event: self._submit())
        self.bind("<Escape>", lambda _event: self._cancel())
        self.protocol("WM_DELETE_WINDOW", self._cancel)

    def _submit(self) -> None:
        self.result = self.user_id_var.get().strip()
        self.destroy()

    def _cancel(self) -> None:
        self.result = None
        self.destroy()


class KiwoomRestLoginDialog(tk.Toplevel):
    def __init__(self, parent: tk.Tk) -> None:
        super().__init__(parent)
        self.title("키움 REST API 연결")
        self.resizable(False, False)
        self.result: tuple[str, str, bool] | None = None
        self.app_key_var = tk.StringVar(value="")
        self.secret_key_var = tk.StringVar(value="")
        self.environment_var = tk.StringVar(value=REST_LIVE_LABEL)
        self.heading_var = tk.StringVar()
        self.help_var = tk.StringVar()
        self.connect_button_var = tk.StringVar()
        self.key_status_var = tk.StringVar(value="키 파일을 선택하거나 다운로드 폴더에서 자동으로 찾을 수 있습니다.")

        self.transient(parent)
        self.grab_set()

        body = ttk.Frame(self, padding=18)
        body.grid(row=0, column=0, sticky="nsew")
        body.columnconfigure(1, weight=1)
        ttk.Label(body, textvariable=self.heading_var, font=("Malgun Gothic", 14, "bold")).grid(
            row=0, column=0, columnspan=3, sticky="w", pady=(0, 14)
        )
        ttk.Label(body, text="연결 환경").grid(row=1, column=0, sticky="w", pady=(0, 8))
        ttk.Label(body, text=REST_LIVE_LABEL).grid(
            row=1, column=1, columnspan=2, sticky="w", pady=(0, 8)
        )

        ttk.Label(body, text="AppKey").grid(row=2, column=0, sticky="w", pady=(0, 8))
        app_key_entry = ttk.Entry(body, textvariable=self.app_key_var, width=42, show="*")
        app_key_entry.grid(row=2, column=1, sticky="ew", pady=(0, 8))
        ttk.Button(
            body,
            text="파일 선택",
            command=lambda: self._choose_key_file(self.app_key_var, "AppKey"),
        ).grid(row=2, column=2, padx=(8, 0), pady=(0, 8))

        ttk.Label(body, text="SecretKey").grid(row=3, column=0, sticky="w", pady=(0, 8))
        ttk.Entry(body, textvariable=self.secret_key_var, width=42, show="*").grid(
            row=3, column=1, sticky="ew", pady=(0, 8)
        )
        ttk.Button(
            body,
            text="파일 선택",
            command=lambda: self._choose_key_file(self.secret_key_var, "SecretKey"),
        ).grid(row=3, column=2, padx=(8, 0), pady=(0, 8))

        ttk.Button(
            body,
            text="다운로드 키 2개 자동 찾기",
            command=self._auto_load_key_files,
        ).grid(row=4, column=1, sticky="w", pady=(0, 6))
        ttk.Label(
            body,
            textvariable=self.key_status_var,
            foreground="#555555",
            wraplength=520,
        ).grid(
            row=5, column=0, columnspan=3, sticky="w", pady=(0, 10)
        )
        ttk.Label(
            body,
            textvariable=self.help_var,
            wraplength=520,
            foreground="#555555",
        ).grid(row=6, column=0, columnspan=3, sticky="ew", pady=(2, 14))

        buttons = ttk.Frame(body)
        buttons.grid(row=7, column=0, columnspan=3, sticky="ew")
        buttons.columnconfigure(0, weight=1)
        ttk.Button(
            buttons,
            text="REST API 포털 열기",
            command=lambda: webbrowser.open(KIWOOM_REST_PORTAL),
        ).grid(row=0, column=0, sticky="w")
        ttk.Button(buttons, textvariable=self.connect_button_var, command=self._submit).grid(
            row=0, column=1, padx=(8, 0)
        )
        ttk.Button(buttons, text="취소", command=self._cancel).grid(row=0, column=2, padx=(8, 0))

        self._sync_environment_text()
        self._load_key_files_from_downloads(show_missing_warning=False)
        app_key_entry.focus_set()
        self.bind("<Return>", lambda _event: self._submit())
        self.bind("<Escape>", lambda _event: self._cancel())
        self.protocol("WM_DELETE_WINDOW", self._cancel)

    def _sync_environment_text(self, _event: object | None = None) -> None:
        if self.environment_var.get() == REST_MOCK_LABEL:
            self.heading_var.set("키움 REST API 모의투자 연결")
            self.connect_button_var.set("모의투자 연결")
            self.help_var.set(
                "모의투자 AppKey와 SecretKey를 사용하세요. 연결 후 현재가, 3분봉, "
                "실시간 시세, 잔고 및 모의주문을 사용할 수 있습니다."
            )
            return
        self.heading_var.set("키움 REST API 실전투자 연결")
        self.connect_button_var.set("실전투자 연결")
        self.help_var.set(
            "실전투자 AppKey와 SecretKey를 사용하세요. 키움 포털에 현재 공인 IP가 "
            "등록되어 있어야 합니다. 연결 후 계좌·잔고·시세를 조회할 수 있습니다. "
            "실제 주문은 자동매수·자동매도 "
            "설정 시 실행 세션을 승인하고, 키움 정규장 장중 신호가 확인된 경우에만 활성화됩니다."
        )

    def _choose_key_file(self, target: tk.StringVar, key_name: str) -> None:
        path = filedialog.askopenfilename(
            parent=self,
            title=f"{key_name} 파일 선택",
            initialdir=str(Path.home() / "Downloads"),
            filetypes=(("텍스트 파일", "*.txt"), ("모든 파일", "*.*")),
        )
        if not path:
            return
        try:
            target.set(self._read_key_file(Path(path)))
            self.key_status_var.set(f"{key_name} 파일을 불러왔습니다.")
        except (OSError, ValueError) as exc:
            messagebox.showerror("키 파일 오류", str(exc), parent=self)

    def _auto_load_key_files(self) -> None:
        self._load_key_files_from_downloads(show_missing_warning=True)

    def _load_key_files_from_downloads(self, show_missing_warning: bool) -> None:
        downloads = Path.home() / "Downloads"
        try:
            key_pair = self._read_latest_key_pair(downloads)
        except (OSError, ValueError) as exc:
            self.key_status_var.set("키 파일 자동 불러오기에 실패했습니다. 파일을 다시 확인해 주세요.")
            if show_missing_warning:
                messagebox.showerror("키 파일 오류", str(exc), parent=self)
            return
        if key_pair is not None:
            app_key, secret_key = key_pair
            self.app_key_var.set(app_key)
            self.secret_key_var.set(secret_key)
            self.key_status_var.set("다운로드 폴더에서 키 파일 2개를 자동으로 불러왔습니다.")
            return
        self.key_status_var.set("다운로드 폴더에서 서로 짝이 맞는 키 파일을 찾지 못했습니다.")
        if show_missing_warning:
            messagebox.showwarning(
                "키 파일 없음",
                "다운로드 폴더에서 계좌번호_appkey.txt와 SecretKey 파일을 찾지 못했습니다.",
                parent=self,
            )

    @classmethod
    def _read_latest_key_pair(cls, downloads: Path) -> tuple[str, str] | None:
        app_key_files = sorted(
            downloads.glob("*_appkey.txt"),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )
        for app_key_path in app_key_files:
            prefix = app_key_path.stem[: -len("_appkey")]
            candidates = (
                downloads / f"{prefix}_secretkey.txt",
                downloads / f"{prefix}_appsecret.txt",
            )
            secret_key_path = next((path for path in candidates if path.exists()), None)
            if secret_key_path is None:
                continue
            return cls._read_key_file(app_key_path), cls._read_key_file(secret_key_path)
        return None

    @staticmethod
    def _read_key_file(path: Path) -> str:
        try:
            value = path.read_text(encoding="utf-8-sig").strip()
        except UnicodeDecodeError:
            value = path.read_text(encoding="cp949").strip()
        if not value or any(character.isspace() for character in value):
            raise ValueError("키 파일 형식이 올바르지 않습니다.")
        return value

    def _submit(self) -> None:
        app_key = self.app_key_var.get().strip()
        secret_key = self.secret_key_var.get().strip()
        mock = self.environment_var.get() == REST_MOCK_LABEL
        self.app_key_var.set("")
        self.secret_key_var.set("")
        self.result = (app_key, secret_key, mock)
        self.destroy()

    def _cancel(self) -> None:
        self.app_key_var.set("")
        self.secret_key_var.set("")
        self.result = None
        self.destroy()


class StrategySettingsPanel(ttk.Frame):
    def __init__(self, parent: "TraderApp", container: ttk.Frame) -> None:
        super().__init__(container)
        self.parent_app = parent
        self.profiles = [deepcopy(item) for item in parent._strategy_profiles]
        self.selected = min(parent._active_strategy_profile, 2)
        self.field_vars: dict[tuple[int, tuple[str, ...]], tuple[tk.Variable, type, dict | None]] = {}
        self.profile_pages: list[ttk.Frame] = []
        self.built_profiles: set[int] = set()
        self.profile_editor_windows: dict[int, tk.Toplevel] = {}
        self.profile_summaries: list[tk.StringVar] = []
        self.profile_style = ttk.Style(self)
        self.profile_style.configure("ConfiguredProfile.TButton", foreground="#0b6b35")
        self.profile_style.configure("EmptyProfile.TButton", foreground="#333333")
        self.profile_style.configure("Settings.TLabel", font=("Malgun Gothic", 12))
        self.profile_style.configure("Settings.TButton", font=("Malgun Gothic", 12))
        self.profile_style.configure("Settings.TCheckbutton", font=("Malgun Gothic", 12))
        self.profile_style.configure("TLabel", font=("Malgun Gothic", 12))
        self.profile_style.configure("TButton", font=("Malgun Gothic", 12))
        self.profile_style.configure("TCheckbutton", font=("Malgun Gothic", 12))
        self.profile_style.configure("TEntry", font=("Malgun Gothic", 12))
        self.profile_style.configure("TCombobox", font=("Malgun Gothic", 12))
        self.profile_style.configure("TSpinbox", font=("Malgun Gothic", 12))

        self.summary = tk.StringVar()
        self.mode_summary = ttk.Label(self, padding=(14, 2))
        self.mode_summary.pack(anchor="w")
        ttk.Label(self, textvariable=self.summary, padding=(14, 0, 14, 2)).pack(anchor="w")

        check = ttk.LabelFrame(self, text="설정 확인", padding=5)
        check.pack(fill="x", padx=12, pady=(0, 4))
        self.check_title = tk.StringVar()
        self.check_detail = tk.StringVar(value="기획서 조건은 설정 편집에서 활성화한 종목에만 적용됩니다.")
        check_actions = ttk.Frame(check)
        check_actions.pack(side="right", anchor="ne", padx=(12, 0))
        ttk.Button(check_actions, text="설정 확정", width=12, command=self.confirm_selected_profile).pack(side="left", padx=(4, 0))
        ttk.Button(check_actions, text="현재 저장값으로 초기화", width=20, command=self.reset_selected_profile).pack(side="left", padx=(4, 0))
        check_row = ttk.Frame(check)
        check_row.pack(fill="x")
        self.check_label = tk.Label(check_row, textvariable=self.check_title, font=("Malgun Gothic", 10, "bold"), anchor="w")
        self.check_label.pack(fill="x")
        ttk.Label(check, textvariable=self.check_detail, anchor="w").pack(fill="x")

        self.profile_buttons: list[ttk.Button] = []
        self.selected_profile_label = tk.StringVar()
        self.profile_grid = ttk.Frame(self, padding=(12, 0, 12, 8))
        self.profile_grid.pack(fill="both", expand=True)
        self.profile_grid.columnconfigure(0, weight=1, uniform="settings")
        self.profile_grid.columnconfigure(1, weight=1, uniform="settings")
        self.profile_grid.columnconfigure(2, weight=1, uniform="settings")
        self.profile_grid.rowconfigure(0, weight=1)
        for index in range(3):
            page = ttk.LabelFrame(self.profile_grid, text=f"설정 {index + 1}", padding=12)
            page.grid(row=0, column=index, sticky="nsew", padx=3)
            self.profile_pages.append(page)
            self._ensure_profile_page(index)
        self._refresh_profile_buttons()
        self.active_symbol_status = tk.StringVar()

        editor = ttk.Frame(self, padding=(12, 0, 12, 8))
        editor.pack(fill="x")
        self.status = tk.StringVar(value="설정 값을 확인해 주세요.")
        ttk.Label(editor, textvariable=self.status, foreground="#596579").pack(anchor="w")
        self.select_profile(self.selected, store_current=False)

    def _refresh_profile_buttons(self) -> None:
        for index, button in enumerate(self.profile_buttons):
            profile = self.profiles[index]
            symbol = str(profile.get("symbol", "")).strip()
            name = str(profile.get("symbol_name", "")).strip()
            configured = len(symbol) == 6 and symbol.isdigit() and bool(name)
            unsupported_count = len(StrategyEngine.unsupported_profile_rules(profile))
            status = f"미구현 조건 {unsupported_count}개" if configured else "종목을 연결해 주세요"
            button.configure(
                text="설정 편집",
                style="ConfiguredProfile.TButton" if configured and not unsupported_count else "EmptyProfile.TButton",
            )
            self.profile_summaries[index].set(
                f"{name or '종목 미설정'}\n"
                f"{symbol or '종목코드 없음'}\n"
                f"DMI {profile.get('dmi_period', 14)}일\n"
                f"매수 {'허용' if profile.get('buyEnabled', True) else '금지'} · "
                f"매도 {'허용' if profile.get('sellEnabled', True) else '금지'}\n"
                f"{status}"
            )

    def _ensure_profile_page(self, index: int) -> None:
        if index not in self.built_profiles:
            self._build_profile_page(self.profile_pages[index], index)
            self.built_profiles.add(index)

    def _build_profile_page(self, page: ttk.Frame, index: int) -> None:
        summary = tk.StringVar()
        self.profile_summaries.append(summary)
        ttk.Label(page, textvariable=summary, font=("Malgun Gothic", 12), justify="center", anchor="center").pack(fill="x")
        button = ttk.Button(page, text="설정 편집", command=lambda i=index: self._open_profile_editor(i))
        button.pack(fill="x", pady=(8, 0))
        self.profile_buttons.append(button)

    def _open_profile_editor(self, index: int) -> None:
        self.select_profile(index)
        window = self.profile_editor_windows.get(index)
        if window is None or not window.winfo_exists():
            window = tk.Toplevel(self)
            window.title(f"설정 {index + 1} 편집")
            screen_width = window.winfo_screenwidth()
            screen_height = window.winfo_screenheight()
            width = min(960, max(640, screen_width - 80))
            height = min(740, max(460, screen_height - 100))
            x = max(0, (screen_width - width) // 2)
            y = max(0, (screen_height - height) // 2)
            window.geometry(f"{width}x{height}+{x}+{y}")
            window.minsize(640, 460)
            window.transient(self.winfo_toplevel())
            window.protocol("WM_DELETE_WINDOW", window.withdraw)
            self.profile_editor_windows[index] = window
            self._build_profile_editor(window, index)
        window.deiconify()
        window.lift()
        window.focus_set()

    def _editor_tab(self, notebook: ttk.Notebook, title: str) -> tuple[ttk.Frame, tk.Canvas]:
        tab = ttk.Frame(notebook)
        notebook.add(tab, text=title)
        canvas = tk.Canvas(tab, highlightthickness=0, borderwidth=0)
        scrollbar = ttk.Scrollbar(tab, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        body = ttk.Frame(canvas, padding=12)
        window_id = canvas.create_window((0, 0), window=body, anchor="nw")
        body.bind("<Configure>", lambda _event, c=canvas: c.configure(scrollregion=c.bbox("all")))
        canvas.bind("<Configure>", lambda event, c=canvas, item=window_id: c.itemconfigure(item, width=event.width))
        body.columnconfigure(0, weight=1)
        return body, canvas

    def _build_profile_editor(self, window: tk.Toplevel, index: int) -> None:
        profile = self.profiles[index]
        actions = ttk.Frame(window, padding=8)
        actions.pack(fill="x")
        ttk.Label(actions, text=f"설정 {index + 1}", font=("Malgun Gothic", 14, "bold")).pack(side="left")
        ttk.Button(actions, text="설정 저장", command=lambda i=index: self._save_profile_editor(i)).pack(side="right", padx=(6, 0))
        ttk.Button(actions, text="저장값으로 초기화", command=lambda i=index: self._reset_profile_editor(i)).pack(side="right")
        notebook = ttk.Notebook(window)
        notebook.pack(fill="both", expand=True, padx=8, pady=(0, 8))
        tab_sections = (
            ("기본·평균", ("bar",)),
            ("기획서 조건", ("pdf",)),
            ("매수", ("buy", "buyBlock")),
            ("매도", ("sell", "sellBlock")),
            ("주문", ("order",)),
        )
        for tab_title, sections in tab_sections:
            body, canvas = self._editor_tab(notebook, tab_title)
            next_row = 0
            if tab_title == "기본·평균":
                basics = ttk.LabelFrame(body, text="종목·DMI 기준", padding=10)
                basics.grid(row=next_row, column=0, sticky="ew", pady=(0, 8))
                self._build_profile_basics(basics, index, profile)
                next_row += 1
            for section in sections:
                box = ttk.LabelFrame(body, text=GROUP_LABELS[section], padding=10)
                box.grid(row=next_row, column=0, sticky="ew", pady=(0, 8))
                self._build_fields(box, index, profile[section], (section,))
                next_row += 1

            def scroll_with_wheel(event: tk.Event, target: tk.Canvas = canvas) -> str:
                target.yview_scroll(-int(event.delta / 120), "units")
                return "break"

            def bind_wheel(widget: tk.Widget) -> None:
                widget.bind("<MouseWheel>", scroll_with_wheel)
                for child in widget.winfo_children():
                    bind_wheel(child)

            canvas.bind("<MouseWheel>", scroll_with_wheel)
            bind_wheel(body)

    def _build_profile_basics(self, basics: ttk.LabelFrame, index: int, profile: dict) -> None:
        fields = (
            ("연결 종목번호", "symbol", ttk.Entry, {"width": 12}),
            ("회사명", "symbol_name", ttk.Entry, {"width": 24}),
            ("DMI 계산 기간(일)", "dmi_period", ttk.Spinbox, {"from_": 1, "to": 99, "width": 8}),
        )
        for row, (label, key, widget_type, options) in enumerate(fields):
            ttk.Label(basics, text=label).grid(row=row, column=0, sticky="w", padx=(0, 12), pady=3)
            variable = tk.StringVar(value=str(profile.get(key, "")))
            widget_type(basics, textvariable=variable, **options).grid(row=row, column=1, sticky="w", pady=3)
            self.field_vars[(index, (key,))] = (variable, int if key == "dmi_period" else str, None)
        budget_options = {"미지정 (자동매수 보류)": "UNASSIGNED", "일봉 매매": "CLOSE", "시초가 매매": "OPEN"}
        ttk.Label(basics, text="매수 예산 유형").grid(row=4, column=0, sticky="w", pady=3)
        budget_var = tk.StringVar(value=next(
            (label for label, value in budget_options.items() if value == profile.get("buyBudgetType")),
            "미지정 (자동매수 보류)",
        ))
        ttk.Combobox(basics, textvariable=budget_var, values=tuple(budget_options),
                     state="readonly", width=24).grid(row=4, column=1, sticky="w", pady=3)
        self.field_vars[(index, ("buyBudgetType",))] = (budget_var, str, budget_options)
        for column, (key, label) in enumerate((("buyEnabled", "매수 허용"), ("sellEnabled", "매도 허용"))):
            variable = tk.BooleanVar(value=bool(profile.get(key, True)))
            ttk.Checkbutton(basics, text=label, variable=variable).grid(row=3, column=column, sticky="w", pady=(6, 0))
            self.field_vars[(index, (key,))] = (variable, bool, None)

    def _save_profile_editor(self, index: int) -> None:
        self.select_profile(index)
        self.save()

    def _reset_profile_editor(self, index: int) -> None:
        self.select_profile(index)
        self.reset_selected_profile()

    def _build_fields(
        self,
        parent: ttk.LabelFrame,
        index: int,
        values: dict,
        path: tuple[str, ...] = (),
        wide: bool = False,
    ) -> None:
        row = 0
        for key, value in values.items():
            label = FIELD_LABELS.get(key, key)
            if isinstance(value, dict):
                frame = ttk.LabelFrame(parent, text=GROUP_LABELS.get(key, label), padding=4)
                if wide:
                    frame.grid(row=0, column=row, sticky="new", padx=2, pady=2)
                    parent.columnconfigure(row, weight=1, uniform="wide-section")
                else:
                    frame.grid(row=row, column=0, columnspan=2, sticky="ew", padx=2, pady=2)
                self._build_fields(frame, index, value, path + (key,))
            else:
                ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w", padx=3, pady=1)
                if isinstance(value, bool):
                    variable = tk.BooleanVar(value=value)
                    widget = ttk.Checkbutton(parent, variable=variable)
                    reverse = None
                elif key in CHOICES:
                    reverse = {label: raw for raw, label in CHOICES[key].items()}
                    variable = tk.StringVar(value=CHOICES[key].get(value, value))
                    widget = ttk.Combobox(parent, textvariable=variable, values=tuple(CHOICES[key].values()), state="readonly", width=18)
                else:
                    reverse = None
                    variable = tk.StringVar(value=str(value))
                    if path == ("pdf",) and key in {
                        "reboundPct", "openReclaimPct", "dropFromOpenPct", "targetPct", "stopLossPct"
                    }:
                        widget = ttk.Spinbox(parent, textvariable=variable, from_=0,
                                             to=100, increment=0.1, width=13)
                    else:
                        widget = ttk.Entry(parent, textvariable=variable, width=15)
                widget.grid(row=row, column=1, sticky="w", padx=5, pady=1)
                self.field_vars[(index, path + (key,))] = (variable, type(value), reverse)
            row += 1
        parent.columnconfigure(0, minsize=145)
        parent.columnconfigure(1, weight=1)

    def _collect_profiles(self) -> tuple[list[dict], list[str]]:
        result = deepcopy(self.profiles)
        errors = []
        for (index, path), (variable, value_type, reverse) in self.field_vars.items():
            try:
                value = variable.get()
                if reverse is not None:
                    value = reverse[value]
                elif value_type is int:
                    value = int(value)
                elif value_type is float:
                    value = float(value)
                elif value_type is str:
                    value = str(value).strip()
                target = result[index]
                for key in path[:-1]:
                    target = target[key]
                target[path[-1]] = value
            except (ValueError, KeyError, TypeError, tk.TclError):
                errors.append(f"설정 {index + 1}: {FIELD_LABELS.get(path[-1], path[-1])} 입력을 확인해 주세요")
        for index, profile in enumerate(result):
            errors.extend(validate_profile(profile, index))
        return result, errors

    def select_profile(self, index: int, store_current: bool = True) -> None:
        if not 0 <= index < len(self.profile_pages):
            return
        self._ensure_profile_page(index)
        self.selected = index
        self.update_summary()

    def _on_profile_tab_changed(self, _event=None) -> None:
        return

    def update_summary(self) -> None:
        app = self.parent_app
        symbol = normalize_symbol(app.symbol_var.get()) or "종목 미선택"
        mode = app.service.account_info.server_type if app.service.account_info.connected else "계좌 연결 전"
        self.mode_summary.configure(text=f"실행 환경: {mode} · 기획서 조건은 종목별로 선택 적용")
        self.summary.set(
            f"현재 종목: {app.symbol_name_var.get() or symbol} · "
            f"계좌 총 운용 한도: {app.capital_var.get()}원 · "
            f"선택 항목: 설정 {self.selected + 1} / 20"
        )
        self.active_symbol_status.set(
            f"선택 종목: {app.symbol_name_var.get() or symbol} ({symbol}) · "
            f"현재 적용 DMI 기간: {app.dmi_period_var.get()}일 · 설정 {app._active_strategy_profile + 1} / 20"
        )
        self._refresh_profile_state_table()
        self.selected_profile_label.set(f"현재 선택: 설정 {self.selected + 1} / 20")
        profiles, errors = self._collect_profiles()
        configured = [
            (index, profile) for index, profile in enumerate(profiles)
            if normalize_symbol(profile.get("symbol", "")) not in ("", "000000")
        ]
        unsupported = [
            f"설정 {index + 1}: {', '.join(StrategyEngine.unsupported_profile_rules(profile))}"
            for index, profile in configured
            if StrategyEngine.unsupported_profile_rules(profile)
        ]
        if errors:
            self.check_title.set("● 설정 구조가 맞지 않아 자동운용 불가능합니다")
            self.check_label.configure(fg="#b3261e")
            self.check_detail.set(" · ".join(errors[:3]))
        elif unsupported:
            self.check_title.set("● 미구현 조건으로 자동운용 불가능합니다")
            self.check_label.configure(fg="#b3261e")
            self.check_detail.set(" · ".join(unsupported[:3]))
        elif not configured:
            self.check_title.set("● 자동운용할 종목을 세팅해 주세요")
            self.check_label.configure(fg="#b3261e")
            self.check_detail.set("설정 1~20 중 운용할 종목을 연결해 주세요.")
        else:
            self.check_title.set("● 전략 설정 확인 완료")
            self.check_label.configure(fg="#16833a")
            self.check_detail.set("실제 주문에는 계좌 연결과 주문 승인이 별도로 필요합니다.")
        self.status.set(f"선택한 설정의 DMI 계산 기간: {profiles[self.selected].get('dmi_period', 14)}일")

    def _refresh_profile_state_table(self) -> None:
        """Show all 20 saved symbol/profile summaries without opening each page."""
        if not hasattr(self, "profile_state_tree"):
            return
        for item in self.profile_state_tree.get_children():
            self.profile_state_tree.delete(item)
        for index, profile in enumerate(self.profiles):
            symbol = str(profile.get("symbol", "")).strip()
            name = str(profile.get("symbol_name", "")).strip()
            bar = profile.get("bar", {})
            minute = bar.get("minute", {})
            daily = bar.get("daily", {})
            minute_text = f"{minute.get('shortPeriod', 5)} / {minute.get('longPeriod', 20)}"
            daily_text = f"{daily.get('shortPeriod', 5)} / {daily.get('longPeriod', 20)}"
            configured = bool(symbol and name)
            status = "설정 완료" if configured else "종목 미설정"
            self.profile_state_tree.insert(
                "",
                "end",
                values=(
                    f"설정 {index + 1}",
                    symbol or "-",
                    name or "-",
                    f"{profile.get('dmi_period', 14)}일",
                    minute_text,
                    daily_text,
                    status,
                ),
                tags=("configured" if configured else "empty",),
            )

    def reload_selected(self) -> None:
        index = self.selected
        self.profiles[index] = deepcopy(self.parent_app._strategy_profiles[index])
        self._refresh_profile_buttons()
        for (field_index, path), (variable, _value_type, _reverse) in self.field_vars.items():
            if field_index != index:
                continue
            value = self.profiles[index]
            for key in path:
                value = value[key]
            if path[-1] in CHOICES:
                value = CHOICES[path[-1]].get(value, value)
            variable.set(value)
        self.update_summary()

    def reset_selected_profile(self) -> None:
        """Restore the selected profile from the last saved settings."""
        self.reload_selected()
        self.status.set(f"설정 {self.selected + 1}이 현재 저장값으로 초기화되었습니다.")

    def confirm_selected_profile(self) -> None:
        """Validate, save, and apply the currently selected strategy profile."""
        self.save()
        if self.check_title.get() == "● 전략 설정 확인 완료":
            self.status.set(f"설정 {self.selected + 1}이 확정되어 저장·적용되었습니다.")

    def save(self) -> None:
        profiles, errors = self._collect_profiles()
        if errors:
            self.check_title.set(f"● 설정값을 확인해 주세요 ({len(errors)}건)")
            self.check_label.configure(fg="#b3261e")
            self.check_detail.set(" · ".join(errors[:5]))
            self.status.set("빨간 안내를 확인한 뒤 다시 저장해 주세요.")
            return
        app = self.parent_app
        app._strategy_profiles = profiles
        self.profiles = profiles
        app._active_strategy_profile = self.selected
        app.symbol_profile_var.set(f"설정 {self.selected + 1}")
        app.dmi_period_var.set(str(self.profiles[self.selected]["dmi_period"]))
        try:
            app._save_settings()
        except (OSError, ValueError, RuntimeError) as exc:
            messagebox.showerror("설정 저장 실패", f"설정 저장 또는 적용에 실패했습니다.\n{exc}", parent=self)
            return
        self.status.set(f"설정 {self.selected + 1} 저장 및 적용 완료")
        self._refresh_profile_buttons()
        self.update_summary()


class TraderApp(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("키움 자동매매")
        self.geometry("1440x900")
        self.minsize(1180, 740)

        db_path = Path(tempfile.gettempdir()) / "kiwoom_auto_trader_ko.sqlite3"
        trade_history_path = Path.home() / "Documents" / "KiwoomAutoTrader" / "매수매도_이력.csv"
        self.service = AutoTradingService(
            storage=Storage(db_path, trade_history_path=trade_history_path)
        )
        self._refresh_after_id: str | None = None
        self._monitor_after_id: str | None = None
        self._price_refresh_after_id: str | None = None
        self._chart_refresh_after_id: str | None = None
        self._account_after_id: str | None = None
        self._account_poll_count = 0
        self._selected_account_full = ""
        self._account_access_verified = False
        self._session_password_account = ""
        self._suppress_password_trace = False
        self._account_info_window: tk.Toplevel | None = None
        self._candle_chart_window: tk.Toplevel | None = None
        self._candle_chart_canvas: tk.Canvas | None = None
        self._watchlist_window: tk.Toplevel | None = None
        self._watchlist_table: ttk.Treeview | None = None
        self._watchlist_link_after_id: str | None = None
        self._watchlist_suppress_auto_connect = False
        self.watchlist_symbol_var: tk.StringVar | None = None
        self.watchlist_auto_link_var: tk.BooleanVar | None = None
        self.watchlist_status_var: tk.StringVar | None = None
        self.watchlist_detail_vars: dict[str, tk.StringVar] = {}
        self._chart_render_state: dict[tk.Canvas, dict] = {}
        self._chart_visible_count = 100
        self.price_triggers = OneShotPriceTriggerBook()
        self._processing_price_triggers = False
        self._trading_baseline: TradingBaseline | None = None
        self._real_order_session_armed = False
        self._last_auto_market_state: tuple[str, str, bool] | None = None
        self._last_profile_scan_at = 0.0
        self._last_realtime_display_key: tuple | None = None
        self._last_monitor_tick_refresh = 0.0
        self._strategy_profile_path = Path.home() / "Documents" / "KiwoomAutoTrader" / "strategy_profiles.json"
        self._strategy_profiles = [new_profile(index) for index in range(20)]
        self._active_strategy_profile = 0
        self._saved_close_buy_ratio = 50
        self._load_strategy_profiles()
        self.service.close_buy_ratio = self._saved_close_buy_ratio
        self._strategy_settings_panel: StrategySettingsPanel | None = None
        self._build_ui()
        self._build_dashboard()
        self._buy_percent_trace_id = self.buy_percent_var.trace_add(
            "write",
            lambda *_args: self._on_price_trigger_percent_changed("BUY"),
        )
        self._sell_percent_trace_id = self.sell_percent_var.trace_add(
            "write",
            lambda *_args: self._on_price_trigger_percent_changed("SELL"),
        )
        self._account_password_trace_id = self.account_password_var.trace_add(
            "write",
            self._on_account_password_changed,
        )
        self.protocol("WM_DELETE_WINDOW", self._close_app)
        self._refresh()

    def _build_ui(self) -> None:
        self.columnconfigure(0, weight=1)
        self.rowconfigure(2, weight=1)
        self.connection_state_var = tk.StringVar(value="OFF 연결 안됨")

        header = ttk.Frame(self, padding=(12, 6))
        header.grid(row=0, column=0, sticky="ew")
        header.columnconfigure(0, weight=1)
        ttk.Label(
            header,
            text="키움 자동매매",
            font=("Malgun Gothic", 16, "bold"),
        ).grid(
            row=0, column=0, sticky="w"
        )
        self.account_button = ttk.Button(header, text="OpenAPI+ 로그인", command=self._open_login_dialog)
        self.account_button.grid(row=0, column=1, padx=(0, 8))
        self.rest_account_button = ttk.Button(
            header,
            text="REST API 연결",
            command=self._open_rest_login_dialog,
        )
        self.rest_account_button.grid(row=0, column=2, padx=(0, 8))
        ttk.Button(header, text="연결 상태 확인", command=self._check_account_environment).grid(
            row=0,
            column=3,
            padx=(0, 8),
        )
        self.connection_light = tk.Canvas(header, width=18, height=18, highlightthickness=0, bd=0)
        self.connection_light.grid(row=0, column=4, padx=(0, 6))
        self._connection_light_id = self.connection_light.create_oval(
            2,
            2,
            16,
            16,
            fill="#b0b0b0",
            outline="#808080",
        )
        self.connection_badge = tk.Label(
            header,
            textvariable=self.connection_state_var,
            bg="#7a7a7a",
            fg="white",
            font=("Malgun Gothic", 10, "bold"),
            padx=12,
            pady=4,
        )
        self.connection_badge.grid(row=0, column=5, padx=(0, 8))
        ttk.Button(header, text="관심종목", command=self._open_watchlist_window).grid(
            row=0,
            column=6,
            padx=(0, 8),
        )
        ttk.Button(header, text="모니터", command=self._open_monitor_window).grid(
            row=0,
            column=7,
            padx=(0, 8),
        )
        ttk.Button(header, text="거래 현황", command=self._show_dashboard).grid(
            row=0, column=8, padx=(0, 8)
        )
        ttk.Button(header, text="조건검색", command=self._open_condition_search).grid(
            row=1, column=1, sticky="ew", padx=(0, 8), pady=(4, 0)
        )
        # 긴급 정지 함수와 내부 동작은 유지하되, 요청에 따라 메인 화면에는 표시하지 않습니다.
        self._update_connection_badge(False)

        controls = ttk.LabelFrame(self, text="1. 종목/전략/계좌 설정", padding=7)
        controls.grid(row=1, column=0, sticky="ew", padx=12)
        for idx in range(10):
            controls.columnconfigure(idx, weight=1)

        self.symbol_var = tk.StringVar(value="000000")
        self.symbol_name_var = tk.StringVar(value="")
        self.symbol_profile_var = tk.StringVar(value=f"설정 {self._active_strategy_profile + 1}")
        self.capital_var = tk.StringVar(value="1000000")
        self.baseline_status_var = tk.StringVar(value="미설정")
        self.dmi_period_var = tk.StringVar(value=str(self._strategy_profiles[self._active_strategy_profile]["dmi_period"]))
        self.dmi_state_var = tk.StringVar(value="계산 전")
        self.dmi_plus_var = tk.StringVar(value="-")
        self.dmi_minus_var = tk.StringVar(value="-")
        self.adx_var = tk.StringVar(value="-")
        self.account_var = tk.StringVar(value="")
        self.account_first_var = tk.StringVar(value="")
        self.account_last_var = tk.StringVar(value="")
        self.account_password_var = tk.StringVar(value="")
        self.account_password_status_var = tk.StringVar(value="미확인")
        self.order_qty_var = tk.StringVar(value="0")
        self.order_qty_display_var = tk.StringVar(value="0주")
        self.current_price_display_var = tk.StringVar(value="미조회")
        self.buy_percent_var = tk.StringVar(value="")
        self.sell_percent_var = tk.StringVar(value="")
        self.close_buy_ratio_var = tk.IntVar(value=self._saved_close_buy_ratio)
        self.open_buy_ratio_var = tk.StringVar(value="")
        self.buy_trigger_status_var = tk.StringVar(value="입력 후 설정 필요")
        self.sell_trigger_status_var = tk.StringVar(value="입력 후 설정 필요")
        self.allow_real_order_var = tk.BooleanVar(value=False)
        self.kiwoom_auto_order_var = tk.BooleanVar(value=True)
        self.market_session_var = tk.StringVar(value="장 상태: 키움 신호 대기")
        self.auto_started_at_var = tk.StringVar(value="자동운용 시작 시각: 아직 시작하지 않음")
        self.auto_trade_capability_var = tk.StringVar(value="자동매매 OFF")
        self.auto_trade_detail_var = tk.StringVar(value="준비 확인: 계좌 연결이 필요합니다.")
        self.account_summary_var = tk.StringVar(
            value="계좌 창: 로그인 전입니다. 키움 로그인 후 계좌번호 앞4자리+뒤4자리와 잔고가 표시됩니다."
        )
        self.trade_ready_var = tk.StringVar(value="거래 준비: 종목번호와 회사명, 계좌번호를 확인해 주세요.")

        ttk.Label(controls, text="종목번호(6자리)").grid(row=0, column=0, sticky="w")
        symbol_input_row = ttk.Frame(controls)
        symbol_input_row.grid(row=1, column=0, sticky="ew", padx=(0, 8))
        ttk.Entry(symbol_input_row, textvariable=self.symbol_var, width=12).pack(side="left")
        self.symbol_profile_combo = ttk.Combobox(
            symbol_input_row,
            textvariable=self.symbol_profile_var,
            values=tuple(f"설정 {index + 1}" for index in range(20)),
            state="readonly",
            width=9,
        )
        self.symbol_profile_combo.pack(side="left", padx=(5, 0))
        self.symbol_profile_combo.bind("<<ComboboxSelected>>", self._on_symbol_profile_selected)
        ttk.Label(controls, text="회사명").grid(row=0, column=1, sticky="w")
        symbol_name_row = ttk.Frame(controls)
        symbol_name_row.grid(row=1, column=1, sticky="ew", padx=(0, 8))
        ttk.Label(symbol_name_row, textvariable=self.symbol_name_var, width=11).pack(
            side="left",
            fill="x",
            expand=True,
        )
        ttk.Button(symbol_name_row, text="종목 세팅", width=9, command=self._set_symbol).pack(side="right")
        ttk.Label(controls, text="계좌 총 운용 한도금액").grid(row=0, column=2, sticky="w")
        self.capital_entry = ttk.Entry(controls, textvariable=self.capital_var, width=14)
        self.capital_entry.grid(row=1, column=2, sticky="ew", padx=(0, 8))

        ttk.Label(controls, text="금액·기준가 고정").grid(row=0, column=3, sticky="w")
        baseline_controls = ttk.Frame(controls)
        baseline_controls.grid(row=1, column=3, sticky="ew", padx=(0, 8))
        baseline_buttons = ttk.Frame(baseline_controls)
        baseline_buttons.pack(anchor="w")
        self.baseline_set_button = ttk.Button(
            baseline_buttons,
            text="금액 세팅",
            width=8,
            command=self._set_trading_baseline,
        )
        self.baseline_set_button.pack(side="left")
        self.baseline_reset_button = ttk.Button(
            baseline_buttons,
            text="리세팅",
            width=6,
            command=self._reset_trading_baseline,
            state="disabled",
        )
        self.baseline_reset_button.pack(side="left", padx=(4, 0))
        ttk.Label(
            baseline_controls,
            textvariable=self.baseline_status_var,
            foreground="#555555",
            font=("Malgun Gothic", 8),
        ).pack(anchor="w", pady=(3, 0))
        self._field(controls, "DMI 계산 기간", self.dmi_period_var, 4)
        ttk.Label(controls, text="DMI 강/약 상태").grid(row=0, column=5, sticky="w")
        self.dmi_state_badge = tk.Label(
            controls,
            textvariable=self.dmi_state_var,
            bg="#777777",
            fg="white",
            padx=8,
            pady=3,
        )
        self.dmi_state_badge.grid(row=1, column=5, sticky="ew", padx=(0, 8))
        ttk.Label(controls, text="+DI").grid(row=0, column=6, sticky="w")
        ttk.Label(controls, textvariable=self.dmi_plus_var).grid(row=1, column=6, sticky="w")
        ttk.Label(controls, text="-DI").grid(row=0, column=7, sticky="w")
        ttk.Label(controls, textvariable=self.dmi_minus_var).grid(row=1, column=7, sticky="w")
        ttk.Label(controls, text="ADX").grid(row=0, column=8, sticky="w")
        ttk.Label(controls, textvariable=self.adx_var).grid(row=1, column=8, sticky="w")

        actions = ttk.Frame(controls)
        actions.grid(row=2, column=0, columnspan=10, sticky="ew", pady=(6, 0))
        actions.columnconfigure(3, weight=1)
        actions.columnconfigure(4, weight=1)
        ttk.Button(actions, text="자동 운용 시작", command=self._start).grid(row=0, column=0, sticky="w")
        ttk.Button(actions, text="자동 운용 중지", command=self._stop).grid(
            row=0,
            column=1,
            sticky="w",
            padx=6,
        )
        self.auto_trade_capability_badge = tk.Label(
            actions,
            textvariable=self.auto_trade_capability_var,
            bg="#b3261e",
            fg="white",
            font=("Malgun Gothic", 9, "bold"),
            padx=10,
            pady=3,
        )
        self.auto_trade_capability_badge.grid(row=0, column=2, sticky="w", padx=(6, 8))
        allocation_bar = ttk.Frame(actions)
        allocation_bar.grid(row=0, column=3, sticky="ew", padx=(6, 8))
        allocation_bar.columnconfigure(1, weight=1)
        ttk.Label(allocation_bar, text="종가·시초가 매수 비율").grid(row=0, column=0, sticky="w", padx=(0, 6))
        ttk.Scale(
            allocation_bar,
            from_=0,
            to=100,
            variable=self.close_buy_ratio_var,
            command=self._update_buy_ratio_labels,
        ).grid(row=0, column=1, sticky="ew")
        ttk.Label(allocation_bar, textvariable=self.open_buy_ratio_var, width=18).grid(row=0, column=2, padx=(6, 0))
        self._update_buy_ratio_labels()
        self.kiwoom_auto_order_checkbutton = ttk.Checkbutton(
            actions,
            text="자동운용 시 3분봉 DMI 강약 전환을 키움 주문에 연결",
            variable=self.kiwoom_auto_order_var,
        )
        self.kiwoom_auto_order_checkbutton.grid(row=0, column=3, sticky="w", padx=(8, 0))
        self.market_session_label = ttk.Label(actions, textvariable=self.market_session_var)
        self.market_session_label.grid(
            row=0,
            column=4,
            sticky="e",
            padx=(14, 0),
        )
        self.kiwoom_auto_order_checkbutton.grid_remove()
        self.market_session_label.grid_remove()
        ttk.Label(
            actions,
            textvariable=self.auto_started_at_var,
            foreground="#444444",
        ).grid(row=1, column=0, columnspan=2, sticky="w", pady=(5, 0))
        ttk.Label(
            actions,
            textvariable=self.auto_trade_detail_var,
            foreground="#555555",
        ).grid(row=1, column=2, columnspan=3, sticky="w", padx=(6, 0), pady=(5, 0))
        detail_actions = ttk.Frame(actions)
        detail_actions.grid(row=2, column=4, sticky="e", pady=(5, 0))
        ttk.Button(
            detail_actions,
            text="계좌·주문·로그 열기",
            command=self._open_operations_window,
        ).pack(side="left", padx=(0, 6))
        ttk.Button(
            detail_actions,
            text="매수·매도 이력 열기",
            command=self._open_trade_history_window,
        ).pack(side="left")

        kiwoom_controls = ttk.Frame(controls)
        kiwoom_controls.grid(row=3, column=0, columnspan=10, sticky="ew", pady=(6, 0))
        ttk.Label(kiwoom_controls, text="계좌번호(로그인 후 자동 표시)").pack(side="left")
        ttk.Entry(
            kiwoom_controls,
            textvariable=self.account_first_var,
            width=6,
            justify="center",
            state="readonly",
        ).pack(side="left", padx=(4, 2))
        ttk.Label(kiwoom_controls, text="-").pack(side="left")
        ttk.Entry(
            kiwoom_controls,
            textvariable=self.account_last_var,
            width=6,
            justify="center",
            state="readonly",
        ).pack(side="left", padx=(2, 8))
        ttk.Label(kiwoom_controls, text="계좌 비밀번호").pack(side="left", padx=(6, 4))
        self.account_password_entry = ttk.Entry(
            kiwoom_controls,
            textvariable=self.account_password_var,
            width=10,
            justify="center",
            show="*",
            validate="key",
            validatecommand=(self.register(_account_password_input_allowed), "%P"),
        )
        self.account_password_entry.pack(side="left")
        self.account_password_entry.bind("<Return>", lambda _event: self._set_account_password())
        self.account_password_button = ttk.Button(
            kiwoom_controls,
            text="비밀번호 세팅",
            command=self._set_account_password,
        )
        self.account_password_button.pack(side="left", padx=(4, 4))
        ttk.Label(
            kiwoom_controls,
            textvariable=self.account_password_status_var,
            width=8,
            anchor="w",
        ).pack(side="left")
        self.allow_real_order_checkbutton = ttk.Checkbutton(
            kiwoom_controls,
            text="실거래 자동주문 승인",
            variable=self.allow_real_order_var,
            command=self._toggle_real_order_authorization,
        )
        self.allow_real_order_checkbutton.pack(side="left", padx=(12, 0))

        order_controls = ttk.Frame(controls)
        order_controls.grid(row=4, column=0, columnspan=10, sticky="ew", pady=(4, 0))
        for column in range(2):
            order_controls.columnconfigure(column, weight=1, uniform="order-control")

        price_box = ttk.LabelFrame(order_controls, text="현재가", padding=8)
        price_box.grid(row=0, column=0, sticky="nsew", padx=(0, 4))
        ttk.Label(
            price_box,
            textvariable=self.current_price_display_var,
            font=("Malgun Gothic", 11, "bold"),
            width=13,
            anchor="e",
        ).pack(side="left", padx=(0, 8))
        ttk.Button(price_box, text="불러오기", command=self._request_current_price).pack(side="left")

        quantity_box = ttk.LabelFrame(order_controls, text="주문 수량", padding=8)
        quantity_box.grid(row=0, column=1, sticky="nsew", padx=4)
        tk.Label(
            quantity_box,
            textvariable=self.order_qty_display_var,
            width=6,
            anchor="center",
            relief="sunken",
            bd=1,
            bg="#ffffff",
            padx=4,
            pady=3,
        ).pack(side="left", padx=(0, 6))
        ttk.Button(quantity_box, text="-", width=4, command=lambda: self._change_order_quantity(-1)).pack(
            side="left",
            padx=2,
        )
        ttk.Button(quantity_box, text="+", width=4, command=lambda: self._change_order_quantity(1)).pack(
            side="left",
            padx=2,
        )

        self._build_percent_trigger_box(order_controls, "BUY", 2)
        self._build_percent_trigger_box(order_controls, "SELL", 3)
        for widget in order_controls.grid_slaves(row=0):
            if int(widget.grid_info().get("column", 0)) >= 2:
                widget.grid_remove()

        api_actions = ttk.Frame(controls)
        api_actions.grid(row=5, column=0, columnspan=10, sticky="ew", pady=(4, 0))
        ttk.Button(api_actions, text="3분봉 데이터 불러오기", command=self._request_three_minute).pack(side="left")
        ttk.Button(api_actions, text="계좌잔고 불러오기", command=self._request_balance).pack(side="left", padx=4)
        ttk.Button(api_actions, text="실시간 시세 시작", command=self._register_real_time).pack(side="left", padx=4)
        ttk.Button(api_actions, text="실시간 시세 중지", command=self._unregister_real_time).pack(side="left", padx=4)
        ttk.Button(api_actions, text="3분봉+DMI 강약 판단", command=self._evaluate_market_strategy).pack(
            side="left",
            padx=4,
        )
        self.strategy_order_button = ttk.Button(
            api_actions,
            text="전략 판단 후 모의주문",
            command=lambda: self._evaluate_and_send_order(auto=False),
        )
        self.strategy_order_button.pack(side="left", padx=4)
        self.buy_button = ttk.Button(api_actions, text="시장가 매수 주문", command=lambda: self._send_order("BUY"))
        self.buy_button.pack(
            side="left",
            padx=(10, 4),
        )
        self.sell_button = ttk.Button(api_actions, text="시장가 매도 주문", command=lambda: self._send_order("SELL"))
        self.sell_button.pack(
            side="left",
            padx=4,
        )
        ready_row = ttk.Frame(controls)
        ready_row.grid(row=6, column=0, columnspan=10, sticky="ew", pady=(4, 0))
        self.chart_button = ttk.Button(
            ready_row,
            text="DMI 차트 확대",
            command=self._show_candle_chart,
        )
        self.chart_button.pack(side="left")
        ttk.Label(ready_row, textvariable=self.trade_ready_var).pack(side="left", padx=(10, 0))
        # 데이터 조회·시세·DMI·수동 주문 함수는 유지하되 요청에 따라 조작 행은 화면에서 숨깁니다.
        api_actions.grid_remove()
        ready_row.grid_remove()

        body = ttk.Frame(self, padding=(12, 6))
        body.grid(row=2, column=0, sticky="nsew")
        body.columnconfigure(0, weight=1)
        body.rowconfigure(1, weight=1)

        self.status_text = tk.StringVar(value="")
        ttk.Label(
            body,
            textvariable=self.account_summary_var,
            font=("Malgun Gothic", 10),
            wraplength=1120,
            justify="left",
        ).grid(
            row=0, column=0, sticky="ew", pady=(0, 4)
        )

        self.main_notebook = ttk.Notebook(body)
        # The chart remains available through the existing chart pop-up button only.
        self.main_notebook.grid_remove()

        self.dmi_chart_tab = ttk.Frame(self.main_notebook, padding=(10, 10, 10, 8))
        self.dmi_chart_tab.columnconfigure(0, weight=1)
        self.dmi_chart_tab.rowconfigure(2, weight=1)
        self.main_notebook.add(self.dmi_chart_tab, text="멀티주기 DMI 차트")

        chart_header = ttk.Frame(self.dmi_chart_tab)
        chart_header.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        chart_header.columnconfigure(0, weight=1)
        self.chart_caption_var = tk.StringVar(value="키움 3분봉 | 자동매매 기준 3분봉")
        ttk.Label(
            chart_header,
            textvariable=self.chart_caption_var,
            font=("Malgun Gothic", 11, "bold"),
        ).grid(row=0, column=0, sticky="w")

        legend = ttk.Frame(chart_header)
        legend.grid(row=0, column=1, sticky="e")
        tk.Label(
            legend,
            text="강세 (+DI 우세)",
            bg="#fde4e9",
            fg="#8d1d50",
            padx=7,
            pady=2,
        ).pack(side="left")
        tk.Label(
            legend,
            text="약세 (-DI 우세)",
            bg="#e3f2fb",
            fg="#17618f",
            padx=7,
            pady=2,
        ).pack(side="left", padx=(5, 10))
        tk.Label(legend, text="+DI", fg="#d92787").pack(side="left")
        tk.Label(legend, text="-DI", fg="#1686b8").pack(side="left", padx=(7, 0))
        tk.Label(legend, text="ADX", fg="#555555").pack(side="left", padx=(7, 0))

        chart_toolbar = ttk.Frame(self.dmi_chart_tab)
        chart_toolbar.grid(row=1, column=0, sticky="ew", pady=(0, 7))
        self.chart_timeframe_var = tk.StringVar(value="3m")
        timeframe_groups = (
            ("초", (("1초", "1s"), ("5초", "5s"), ("10초", "10s"))),
            (
                "분",
                (
                    ("1분", "1m"),
                    ("3분", "3m"),
                    ("5분", "5m"),
                    ("10분", "10m"),
                    ("15분", "15m"),
                    ("30분", "30m"),
                    ("45분", "45m"),
                ),
            ),
            ("시", (("1시간", "60m"),)),
        )
        for group_index, (group_label, choices) in enumerate(timeframe_groups):
            if group_index:
                ttk.Separator(chart_toolbar, orient="vertical").pack(
                    side="left",
                    fill="y",
                    padx=6,
                )
            ttk.Label(chart_toolbar, text=group_label, font=("Malgun Gothic", 9, "bold")).pack(
                side="left",
                padx=(0, 4),
            )
            for label, value in choices:
                tk.Radiobutton(
                    chart_toolbar,
                    text=label,
                    variable=self.chart_timeframe_var,
                    value=value,
                    indicatoron=False,
                    width=5,
                    padx=2,
                    pady=2,
                    relief="flat",
                    overrelief="groove",
                    bg="#f0f0f0",
                    activebackground="#dbeaf5",
                    selectcolor="#cfe3f2",
                    command=self._on_chart_timeframe_changed,
                ).pack(side="left", padx=1)

        zoom_controls = ttk.Frame(chart_toolbar)
        zoom_controls.pack(side="right")
        ttk.Button(
            zoom_controls,
            text="−",
            width=3,
            command=lambda: self._change_chart_zoom(-20),
        ).pack(side="left")
        self.chart_visible_count_var = tk.StringVar(value="100봉")
        ttk.Label(zoom_controls, textvariable=self.chart_visible_count_var, width=7, anchor="center").pack(
            side="left"
        )
        ttk.Button(
            zoom_controls,
            text="+",
            width=3,
            command=lambda: self._change_chart_zoom(20),
        ).pack(side="left")
        ttk.Button(zoom_controls, text="새로고침", command=self._reload_chart_timeframe).pack(
            side="left",
            padx=(6, 0),
        )

        chart_workspace = ttk.Frame(self.dmi_chart_tab)
        chart_workspace.grid(row=2, column=0, sticky="nsew")
        chart_workspace.columnconfigure(0, weight=1)
        chart_workspace.rowconfigure(0, weight=1)

        # Keep indicator state and drawing logic, but omit its on-screen controls and legend.
        self.show_pattern_var = tk.BooleanVar(value=True)
        self.show_ma5_var = tk.BooleanVar(value=True)
        self.show_ma20_var = tk.BooleanVar(value=True)
        self.show_dmi_chart_var = tk.BooleanVar(value=True)

        self.main_chart_canvas = tk.Canvas(
            chart_workspace,
            background="#ffffff",
            highlightthickness=1,
            highlightbackground="#c8c8c8",
        )
        self.main_chart_canvas.grid(row=0, column=0, sticky="nsew")
        self.main_chart_canvas.bind("<Configure>", lambda _event: self._draw_main_dmi_chart())
        self.main_chart_canvas.bind(
            "<Motion>",
            lambda event: self._on_chart_motion(self.main_chart_canvas, event),
        )
        self.main_chart_canvas.bind(
            "<Leave>",
            lambda _event: self.main_chart_canvas.delete("crosshair"),
        )

        self.operations_window = tk.Toplevel(self)
        self.operations_window.title("계좌·주문·로그")
        self.operations_window.geometry("1180x680")
        self.operations_window.withdraw()
        self.operations_window.protocol("WM_DELETE_WINDOW", self.operations_window.withdraw)
        self.operations_tab = ttk.Frame(self.operations_window, padding=(8, 10, 8, 8))
        for column in range(3):
            self.operations_tab.columnconfigure(column, weight=1)
        self.operations_tab.rowconfigure(0, weight=1)
        self.operations_tab.pack(fill="both", expand=True)

        self.holdings = self._table(
            self.operations_tab,
            "계좌 잔고",
            ("종목번호", "종목명", "보유", "평균", "현재가", "평가손익", "수익률"),
            0,
        )
        self.orders = self._table(
            self.operations_tab,
            "최근 주문/요청 결과",
            ("시간", "종목", "구분", "수량", "가격", "결과", "메시지"),
            1,
        )
        self.logs = self._table(self.operations_tab, "시스템 로그", ("시간", "레벨", "분류", "메시지"), 2)

        self.monitor_window = tk.Toplevel(self)
        self.monitor_window.title("자동매매 모니터")
        self.monitor_window.geometry("1500x860")
        self.monitor_window.withdraw()
        self.monitor_window.protocol("WM_DELETE_WINDOW", self._close_monitor_window)
        monitor_body = ttk.Frame(self.monitor_window, padding=10)
        monitor_body.pack(fill="both", expand=True)
        monitor_body.columnconfigure(0, weight=1)
        monitor_body.rowconfigure(2, weight=3)
        monitor_body.rowconfigure(3, weight=2)
        monitor_header = ttk.Frame(monitor_body)
        monitor_header.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        monitor_header.columnconfigure(0, weight=1)
        self.monitor_title_var = tk.StringVar(value="자동매매 모니터 · 종목을 세팅하면 현재 상태가 표시됩니다.")
        ttk.Label(
            monitor_header,
            textvariable=self.monitor_title_var,
            font=("Malgun Gothic", 11, "bold"),
        ).grid(row=0, column=0, sticky="w")
        ttk.Button(monitor_header, text="새로고침", command=self._refresh_monitor).grid(row=0, column=1)
        monitor_toolbar = ttk.Frame(monitor_body)
        monitor_toolbar.grid(row=1, column=0, sticky="ew", pady=(0, 6))
        ttk.Button(monitor_toolbar, text="전 종목 로딩", command=self._show_symbol_source_notice).pack(side="left")
        ttk.Button(monitor_toolbar, text="조건검색", command=self._open_condition_search).pack(side="left", padx=(6, 0))
        ttk.Button(monitor_toolbar, text="전략 판단", command=self._evaluate_monitor_profiles).pack(side="left", padx=(6, 0))
        ttk.Label(monitor_toolbar, text="설정 1~3 종목의 판단 결과 조회 · 주문 없음").pack(side="left", padx=(10, 0))

        monitor_frame = ttk.PanedWindow(monitor_body, orient="horizontal")
        monitor_frame.grid(row=2, column=0, sticky="nsew")
        left_frame = ttk.LabelFrame(monitor_frame, text="거래종목 · 실시간 감시")
        right_frame = ttk.LabelFrame(monitor_frame, text="보유종목 · 체결 현황")
        monitor_frame.add(left_frame, weight=3)
        monitor_frame.add(right_frame, weight=2)
        left_frame.columnconfigure(0, weight=1)
        left_frame.rowconfigure(0, weight=1)
        right_frame.columnconfigure(0, weight=1)
        right_frame.rowconfigure(0, weight=1)
        watch_columns = ("종목코드", "종목명", "현재가", "시초가", "전일종가", "고가", "등락률", "거래량", "거래대금", "감시상태")
        self.monitor_table = ttk.Treeview(left_frame, columns=watch_columns, show="headings")
        watch_widths = {"종목코드": 90, "종목명": 150, "현재가": 100, "시초가": 100, "전일종가": 100, "고가": 100, "등락률": 90, "거래량": 110, "거래대금": 120, "감시상태": 260}
        for column in watch_columns:
            self.monitor_table.heading(column, text=column)
            self.monitor_table.column(column, width=watch_widths[column], minwidth=70, stretch=column == "종목명", anchor="center")
        self.monitor_table.tag_configure("ready", foreground="#1769a7")
        self.monitor_table.tag_configure("warning", foreground="#a12622")
        self.monitor_table.grid(row=0, column=0, sticky="nsew")
        self.monitor_table.bind("<<TreeviewSelect>>", self._load_monitor_chart)
        watch_scroll = ttk.Scrollbar(left_frame, orient="vertical", command=self.monitor_table.yview)
        watch_scroll.grid(row=0, column=1, sticky="ns")
        self.monitor_table.configure(yscrollcommand=watch_scroll.set)
        holding_columns = ("종목번호", "종목명", "보유수량", "평균가", "현재가", "평가손익", "수익률")
        self.monitor_holdings_table = ttk.Treeview(right_frame, columns=holding_columns, show="headings")
        for column in holding_columns:
            self.monitor_holdings_table.heading(column, text=column)
            self.monitor_holdings_table.column(column, width=95, minwidth=70, stretch=column == "종목명", anchor="center")
        self.monitor_holdings_table.grid(row=0, column=0, sticky="nsew")
        holding_scroll = ttk.Scrollbar(right_frame, orient="vertical", command=self.monitor_holdings_table.yview)
        holding_scroll.grid(row=0, column=1, sticky="ns")
        self.monitor_holdings_table.configure(yscrollcommand=holding_scroll.set)
        monitor_chart_frame = ttk.LabelFrame(monitor_body, text="선택 종목 차트")
        monitor_chart_frame.grid(row=3, column=0, sticky="nsew", pady=(8, 0))
        monitor_chart_frame.columnconfigure(0, weight=1)
        monitor_chart_frame.rowconfigure(1, weight=1)
        monitor_chart_toolbar = ttk.Frame(monitor_chart_frame)
        monitor_chart_toolbar.grid(row=0, column=0, sticky="ew")
        self.monitor_chart_title = tk.StringVar(value="종목을 선택해 주세요")
        ttk.Label(monitor_chart_toolbar, textvariable=self.monitor_chart_title).pack(side="left", padx=6)
        self.monitor_indicator_text = tk.StringVar(value="이평선 - · 시초가 - · 전일 종가 -")
        ttk.Label(monitor_chart_toolbar, textvariable=self.monitor_indicator_text).pack(side="left", padx=12)
        self.monitor_chart_interval = tk.IntVar(value=1)
        for label, interval in (("1분", 1), ("3분", 3)):
            ttk.Radiobutton(
                monitor_chart_toolbar, text=label, variable=self.monitor_chart_interval,
                value=interval, command=self._load_monitor_chart,
            ).pack(side="right", padx=5)
        self.monitor_chart_canvas = tk.Canvas(monitor_chart_frame, bg="white", highlightthickness=1)
        self.monitor_chart_canvas.grid(row=1, column=0, sticky="nsew")
        self.monitor_chart_candles: list[Candle] = []
        self.monitor_chart_symbol = ""
        self.monitor_chart_ma_periods = (5, 20)
        self.monitor_daily_ma_values: dict[int, float] = {}
        self.monitor_chart_canvas.bind(
            "<Configure>", lambda _event: self._draw_candle_chart(
                self.monitor_chart_canvas, self.monitor_chart_candles
            )
        )
        self._refresh_monitor()

        self.trade_history_window = tk.Toplevel(self)
        self.trade_history_window.title("매수·매도 이력")
        self.trade_history_window.geometry("1280x620")
        self.trade_history_window.withdraw()
        self.trade_history_window.protocol("WM_DELETE_WINDOW", self.trade_history_window.withdraw)
        self.trade_history_tab = ttk.Frame(self.trade_history_window, padding=(10, 10, 10, 8))
        self.trade_history_tab.columnconfigure(0, weight=1)
        self.trade_history_tab.rowconfigure(1, weight=1)
        self.trade_history_tab.pack(fill="both", expand=True)

        trade_toolbar = ttk.Frame(self.trade_history_tab)
        trade_toolbar.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        trade_toolbar.columnconfigure(0, weight=1)
        self.trade_history_file_var = tk.StringVar(
            value=f"CSV 로그: {self.service.storage.trade_history_path}"
        )
        ttk.Label(trade_toolbar, textvariable=self.trade_history_file_var).grid(
            row=0,
            column=0,
            sticky="w",
        )
        ttk.Button(
            trade_toolbar,
            text="CSV 로그 열기",
            command=self._open_trade_history_file,
        ).grid(row=0, column=1, sticky="e")

        trade_columns = (
            "시간",
            "구분",
            "종목번호",
            "종목명",
            "수량",
            "요청시세",
            "예상총액",
            "결과",
            "주문번호",
            "거래환경",
            "메시지",
        )
        trade_table_frame = ttk.Frame(self.trade_history_tab)
        trade_table_frame.grid(row=1, column=0, sticky="nsew")
        trade_table_frame.columnconfigure(0, weight=1)
        trade_table_frame.rowconfigure(0, weight=1)
        self.trade_history = ttk.Treeview(
            trade_table_frame,
            columns=trade_columns,
            show="headings",
            height=18,
        )
        trade_widths = {
            "시간": 145,
            "구분": 60,
            "종목번호": 80,
            "종목명": 120,
            "수량": 60,
            "요청시세": 90,
            "예상총액": 110,
            "결과": 65,
            "주문번호": 95,
            "거래환경": 75,
            "메시지": 340,
        }
        for name in trade_columns:
            self.trade_history.heading(name, text=name)
            self.trade_history.column(
                name,
                width=trade_widths[name],
                minwidth=55,
                stretch=name in {"종목명", "메시지"},
                anchor="w" if name in {"시간", "종목명", "메시지"} else "center",
            )
        self.trade_history.tag_configure("BUY", foreground="#b51f63")
        self.trade_history.tag_configure("SELL", foreground="#1769a7")
        self.trade_history.tag_configure("FAILED", foreground="#a12622")
        self.trade_history.grid(row=0, column=0, sticky="nsew")
        trade_scroll_y = ttk.Scrollbar(
            trade_table_frame,
            orient="vertical",
            command=self.trade_history.yview,
        )
        trade_scroll_y.grid(row=0, column=1, sticky="ns")
        trade_scroll_x = ttk.Scrollbar(
            trade_table_frame,
            orient="horizontal",
            command=self.trade_history.xview,
        )
        trade_scroll_x.grid(row=1, column=0, sticky="ew")
        self.trade_history.configure(
            yscrollcommand=trade_scroll_y.set,
            xscrollcommand=trade_scroll_x.set,
        )
        self._strategy_settings_panel = StrategySettingsPanel(self, body)
        self._strategy_settings_panel.grid(row=1, column=0, sticky="nsew")

    def _build_dashboard(self) -> None:
        self._legacy_main_widgets = [
            widget for widget in self.winfo_children() if widget.winfo_manager() == "grid"
        ]
        for widget in self._legacy_main_widgets:
            widget.grid_remove()
        dashboard = ttk.Frame(self, padding=10)
        dashboard.grid(row=0, column=0, rowspan=3, sticky="nsew")
        dashboard.columnconfigure(0, weight=1)
        dashboard.rowconfigure(2, weight=3)
        dashboard.rowconfigure(3, weight=2)
        self._dashboard = dashboard

        top = ttk.Frame(dashboard)
        top.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        top.columnconfigure(1, weight=1)
        ttk.Label(top, text="거래 현황", font=("Malgun Gothic", 16, "bold")).grid(
            row=0, column=0, sticky="w", padx=(0, 16)
        )
        ttk.Label(top, textvariable=self.connection_state_var).grid(row=0, column=1, sticky="w")
        ttk.Button(top, text="실전투자 로그인", command=self._open_rest_login_dialog).grid(row=0, column=2, padx=3)
        ttk.Button(top, text="운용 시작", command=self._start).grid(row=0, column=3, padx=3)
        ttk.Button(top, text="기타", command=self._show_legacy_main).grid(row=0, column=5, padx=(10, 0))

        summary = ttk.Frame(dashboard)
        summary.grid(row=1, column=0, sticky="ew", pady=(0, 8))
        summary.columnconfigure(1, weight=1)
        summary.columnconfigure(5, weight=1)
        ttk.Label(summary, text="총 거래 한도").grid(row=0, column=0, sticky="w")
        self.dashboard_capital_entry = ttk.Entry(summary, textvariable=self.capital_var, width=16)
        self.dashboard_capital_entry.grid(row=0, column=1, sticky="w", padx=(8, 6))
        ttk.Label(summary, text="원").grid(row=0, column=2, sticky="w", padx=(0, 6))
        ttk.Button(summary, text="한도 적용", command=self._apply_dashboard_capital).grid(
            row=0, column=3, padx=(0, 14)
        )
        ttk.Label(summary, text="일봉").grid(row=0, column=4, sticky="e")
        ttk.Scale(summary, from_=0, to=100, variable=self.close_buy_ratio_var,
                  command=self._update_buy_ratio_labels, length=150).grid(row=0, column=5, padx=6, sticky="ew")
        ttk.Label(summary, text="시초가").grid(row=0, column=6, sticky="w")
        ttk.Label(summary, textvariable=self.open_buy_ratio_var).grid(row=0, column=7, padx=6)
        ttk.Button(summary, text="비율 저장", command=self._save_strategy_profiles).grid(row=0, column=8)
        ttk.Label(summary, text="계좌").grid(row=0, column=9, padx=(12, 3))
        ttk.Label(summary, textvariable=self.account_var).grid(row=0, column=10, sticky="w")
        ttk.Button(summary, text="계좌 연결", command=self._open_rest_login_dialog).grid(row=0, column=11, padx=4)
        ttk.Label(summary, textvariable=self.account_summary_var).grid(
            row=1, column=0, columnspan=12, sticky="w", pady=(4, 0)
        )

        tables = ttk.PanedWindow(dashboard, orient="horizontal")
        tables.grid(row=2, column=0, sticky="nsew")
        left = ttk.LabelFrame(tables, text="거래종목")
        right = ttk.LabelFrame(tables, text="보유종목")
        tables.add(left, weight=1)
        tables.add(right, weight=1)
        for panel in (left, right):
            panel.columnconfigure(0, weight=1)
            panel.rowconfigure(1, weight=1)
        watch_actions = ttk.Frame(left)
        watch_actions.grid(row=0, column=0, sticky="w", padx=5, pady=4)
        ttk.Button(watch_actions, text="거래종목 등록", command=self._open_watchlist_window).pack(side="left")
        ttk.Button(right, text="보유종목 불러오기", command=self._request_balance).grid(
            row=0, column=0, sticky="w", padx=5, pady=4
        )
        self.dashboard_watch_table = ttk.Treeview(
            left,
            columns=("번호", "종목", "기본설정", "상태", "매수 제어", "삭제"),
            show="headings",
        )
        self.dashboard_hold_table = ttk.Treeview(
            right,
            columns=("번호", "종목", "보유금액", "보유수량", "수익률", "시초가", "전일종가", "평균가"),
            show="headings",
        )
        for table, panel in ((self.dashboard_watch_table, left), (self.dashboard_hold_table, right)):
            for column in table["columns"]:
                table.heading(column, text=column)
                width = 45 if column == "번호" else 95
                table.column(column, width=width, minwidth=45, anchor="center", stretch=True)
            table.grid(row=1, column=0, sticky="nsew")
            scrollbar = ttk.Scrollbar(panel, orient="vertical", command=table.yview)
            scrollbar.grid(row=1, column=1, sticky="ns")
            table.configure(yscrollcommand=scrollbar.set)
        self.dashboard_watch_table.bind("<Double-1>", self._on_dashboard_watch_double_click)
        self.dashboard_watch_table.bind("<ButtonRelease-1>", self._on_dashboard_watch_click)

        lower = ttk.Frame(dashboard)
        lower.grid(row=3, column=0, sticky="nsew", pady=(8, 0))
        for column in range(3):
            lower.columnconfigure(column, weight=1, uniform="dashboard-lower")
        lower.rowconfigure(0, weight=1)
        self.dashboard_profile_buttons = []
        self.dashboard_profile_vars = []
        for index in range(3):
            panel = ttk.LabelFrame(lower, text=f"기본설정 {index + 1}")
            panel.grid(row=0, column=index, sticky="nsew", padx=(0 if index == 0 else 5, 5 if index < 2 else 0))
            panel.columnconfigure(0, weight=1)
            panel.rowconfigure(0, weight=1)
            summary_var = tk.StringVar()
            summary_label = ttk.Label(panel, textvariable=summary_var, justify="left", wraplength=350)
            summary_label.grid(row=0, column=0, sticky="nsew", padx=10, pady=10)
            summary_label.bind("<Double-Button-1>", lambda _event, i=index: self._open_dashboard_profile(i))
            button = ttk.Button(
                panel, text="설정", command=lambda i=index: self._open_dashboard_profile(i)
            )
            button.grid(row=0, column=1, sticky="ne", padx=(0, 8), pady=6)
            self.dashboard_profile_buttons.append(button)
            self.dashboard_profile_vars.append(summary_var)
        footer = ttk.Frame(dashboard)
        footer.grid(row=4, column=0, sticky="ew", pady=(8, 0))
        ttk.Button(footer, text="조건검색", command=self._open_condition_search).pack(side="left")
        ttk.Button(footer, text="전 종목", command=self._show_symbol_source_notice).pack(side="left", padx=6)
        ttk.Label(footer, textvariable=self.market_session_var).pack(side="right")

    def _show_dashboard(self) -> None:
        for widget in self._legacy_main_widgets:
            widget.grid_remove()
        self._dashboard.grid()
        self._refresh_dashboard()

    def _apply_dashboard_capital(self) -> None:
        amount = _parse_money_input(self.capital_var.get())
        if amount <= 0:
            messagebox.showwarning("운용 한도", "총 거래 한도는 0보다 큰 금액을 입력해 주세요.")
            return
        if not self._require_live_connection():
            return
        if not self._account_connection_confirmed(self.service.account_info):
            messagebox.showwarning("계좌 연결", "키움 계좌 연결과 잔고 확인 후 운용 한도를 적용해 주세요.")
            return
        if self.service.balance_summary is None:
            messagebox.showwarning("계좌 잔고", "계좌 잔고를 먼저 불러와 주문가능금액을 확인해 주세요.")
            return
        available = self.service.balance_summary.orderable_amount or self.service.balance_summary.deposit
        if amount > available:
            messagebox.showwarning("운용 한도", f"입력 한도는 주문가능금액 {available:,.0f}원을 넘을 수 없습니다.")
            return
        self.capital_var.set(f"{amount:.0f}")
        self._save_settings()
        self.service.total_capital_limit = amount
        self.account_summary_var.set(f"총 운용 한도 {amount:,.0f}원 적용 · 종목별 한도와 합산 검증")


    def _show_legacy_main(self) -> None:
        self._dashboard.grid_remove()
        for widget in self._legacy_main_widgets:
            widget.grid()

    def _open_dashboard_profile(self, index: int) -> None:
        self._active_strategy_profile = index
        self._strategy_settings_panel._open_profile_editor(index)
        self._refresh_dashboard()

    def _open_selected_dashboard_profile(self) -> None:
        self._open_dashboard_profile(min(self._active_strategy_profile, 2))

    def _selected_dashboard_symbol(self) -> str:
        selection = self.dashboard_watch_table.selection()
        return normalize_symbol(selection[0]) if selection else ""

    def _on_dashboard_watch_double_click(self, event) -> None:
        row = self.dashboard_watch_table.identify_row(event.y)
        if row:
            self.dashboard_watch_table.selection_set(row)
            self._open_selected_dashboard_watch_profile()

    def _on_dashboard_watch_click(self, event) -> None:
        row = self.dashboard_watch_table.identify_row(event.y)
        column = self.dashboard_watch_table.identify_column(event.x)
        if not row:
            return
        self.dashboard_watch_table.selection_set(row)
        if column == "#5":
            self._toggle_dashboard_buy(row)
        elif column == "#6":
            self._remove_dashboard_watch(row)

    def _dashboard_profile_index(self, symbol: str) -> int | None:
        return next((index for index, profile in enumerate(self._strategy_profiles[:3])
                     if normalize_symbol(profile.get("symbol", "")) == symbol), None)

    def _open_selected_dashboard_watch_profile(self) -> None:
        index = self._dashboard_profile_index(self._selected_dashboard_symbol())
        if index is None:
            messagebox.showinfo("설정 선택", "설정 1~3에 연결된 거래종목을 선택해 주세요.")
            return
        self._open_dashboard_profile(index)

    def _toggle_dashboard_buy(self, symbol: str | None = None) -> None:
        index = self._dashboard_profile_index(normalize_symbol(symbol or self._selected_dashboard_symbol()))
        if index is None:
            messagebox.showinfo("매수금지", "설정 1~3에 연결된 거래종목을 선택해 주세요.")
            return
        profile = self._strategy_profiles[index]
        enabled = not bool(profile.get("buyEnabled", True))
        profile["buyEnabled"] = enabled
        panel = self._strategy_settings_panel
        if panel is not None:
            panel.profiles[index]["buyEnabled"] = enabled
            field = panel.field_vars.get((index, ("buyEnabled",)))
            if field is not None:
                field[0].set(enabled)
        self._save_strategy_profiles()
        self._refresh_dashboard()

    def _remove_dashboard_watch(self, symbol: str | None = None) -> None:
        symbol = normalize_symbol(symbol or self._selected_dashboard_symbol())
        if not symbol:
            messagebox.showinfo("거래종목 삭제", "삭제할 거래종목을 선택해 주세요.")
            return
        if self.service.running:
            messagebox.showwarning("거래종목 삭제", "자동운용을 중지한 뒤 삭제해 주세요.")
            return
        if not messagebox.askyesno("거래종목 삭제", f"{symbol}의 감시 등록과 설정 연결을 해제할까요?"):
            return
        self.service.remove_watchlist_symbol(symbol)
        for index, profile in enumerate(self._strategy_profiles[:3]):
            if normalize_symbol(profile.get("symbol", "")) == symbol:
                profile["symbol"] = ""
                profile["symbol_name"] = ""
                self._strategy_settings_panel.profiles[index]["symbol"] = ""
                self._strategy_settings_panel.profiles[index]["symbol_name"] = ""
                for key in ("symbol", "symbol_name"):
                    field = self._strategy_settings_panel.field_vars.get((index, (key,)))
                    if field is not None:
                        field[0].set("")
        self._save_strategy_profiles()
        self._refresh_dashboard()

    def _refresh_dashboard(self) -> None:
        if not hasattr(self, "dashboard_watch_table"):
            return
        selected_symbol = self._selected_dashboard_symbol()
        self.dashboard_capital_entry.configure(
            state="readonly" if self._selected_trading_baseline() is not None else "normal"
        )
        for table in (self.dashboard_watch_table, self.dashboard_hold_table):
            for item in table.get_children():
                table.delete(item)
        watch = self.service.watchlist_rows()
        shown = {quote.symbol for quote in watch}
        for profile in self._strategy_profiles[:3]:
            symbol = normalize_symbol(profile.get("symbol", ""))
            if symbol and symbol != "000000" and symbol not in shown:
                watch.append(self.service.watchlist_quotes.get(symbol) or WatchlistQuote(
                    symbol=symbol, name=profile.get("symbol_name", "")
                ))
                shown.add(symbol)
        holdings = self.service.balance_summary.holdings if self.service.balance_summary else ()
        held_symbols = {normalize_symbol(item.symbol) for item in holdings if item.quantity > 0}
        profile_indices = {
            normalize_symbol(profile.get("symbol", "")): index
            for index, profile in enumerate(self._strategy_profiles[:3])
            if normalize_symbol(profile.get("symbol", "")) not in ("", "000000")
        }
        watch.sort(key=lambda quote: (
            0 if quote.symbol in held_symbols else 1,
            1 if quote.symbol in profile_indices and not self._strategy_profiles[
                profile_indices[quote.symbol]
            ].get("buyEnabled", True) else 0,
            quote.name or quote.symbol,
        ))
        for number, quote in enumerate(watch, start=1):
            profile_index = profile_indices.get(quote.symbol)
            linked = self._strategy_profiles[profile_index] if profile_index is not None else None
            decision = getattr(self, "_monitor_decisions", {}).get(quote.symbol, "감시 대기")
            status = "보유" if quote.symbol in held_symbols else decision
            self.dashboard_watch_table.insert("", "end", iid=quote.symbol, values=(
                number, quote.name or quote.symbol,
                f"기본설정 {profile_index + 1}번" if profile_index is not None else "미연결",
                status,
                ("매수허용" if linked.get("buyEnabled", True) else "매수금지") if linked else "설정 필요",
                "삭제",
            ))
        if selected_symbol and self.dashboard_watch_table.exists(selected_symbol):
            self.dashboard_watch_table.selection_set(selected_symbol)
        balance = self.service.balance_summary
        for number, holding in enumerate(balance.holdings if balance else (), start=1):
            quote = self.service.watchlist_quotes.get(normalize_symbol(holding.symbol))
            opening = quote.open_price if quote else 0
            previous = quote.current_price - quote.change if quote else 0
            self.dashboard_hold_table.insert("", "end", values=(
                number, holding.name or holding.symbol,
                f"{holding.current_price * holding.quantity:,.0f}", f"{holding.quantity:,}",
                f"{holding.profit_rate:+.2f}%",
                f"{opening:,.0f}" if opening > 0 else "-",
                f"{previous:,.0f}" if previous > 0 else "-",
                f"{holding.average_price:,.0f}",
            ))
        for index, summary_var in enumerate(self.dashboard_profile_vars):
            profile = self._strategy_profiles[index]
            name = profile.get("symbol_name") or profile.get("symbol") or "종목 미지정"
            pdf = profile.get("pdf", {})
            minute = profile.get("bar", {}).get("minute", {})
            budget_label = {"CLOSE": "일봉", "OPEN": "시초가"}.get(
                profile.get("buyBudgetType"), "미지정 (자동매수 보류)"
            )
            summary_var.set(
                f"{name}\n"
                f"매수 예산: {budget_label}\n"
                f"매수 {'허용' if profile.get('buyEnabled', True) else '금지'} · "
                f"매도 {'허용' if profile.get('sellEnabled', True) else '금지'}\n"
                f"분봉 {pdf.get('minuteInterval', 1)}분 · "
                f"이평 {minute.get('shortPeriod', 5)}/{minute.get('longPeriod', 20)}\n"
                f"전일 종가·시초가 {pdf.get('conditionCombine', 'AND')} · "
                f"손실 제한 {pdf.get('stopLossPct', 0)}%"
            )

    def _field(self, parent: ttk.Frame, label: str, variable: tk.StringVar, column: int) -> None:
        ttk.Label(parent, text=label).grid(row=0, column=column, sticky="w")
        ttk.Entry(parent, textvariable=variable, width=14).grid(
            row=1, column=column, sticky="ew", padx=(0, 8)
        )

    def _selected_trading_baseline(self) -> TradingBaseline | None:
        baseline = self._trading_baseline
        if baseline is None or baseline.symbol != normalize_symbol(self.symbol_var.get()):
            return None
        return baseline

    def _operating_capital(self) -> float:
        return _parse_money_input(self.capital_var.get())

    def _load_trading_baseline(self, symbol: str) -> None:
        normalized = normalize_symbol(symbol)
        previous = self._trading_baseline
        baseline = (
            self.service.storage.trading_baseline(normalized)
            if normalized and normalized != "000000"
            else None
        )
        if baseline is None and previous is not None and previous.symbol != normalized:
            self.capital_var.set("1000000")
        self._apply_trading_baseline(baseline)

    def _apply_trading_baseline(self, baseline: TradingBaseline | None) -> None:
        self._trading_baseline = baseline
        if baseline is None:
            self.capital_entry.configure(state="normal")
            self.baseline_status_var.set("미설정")
            self.baseline_set_button.configure(state="normal")
            self.baseline_reset_button.configure(state="disabled")
            return
        self.capital_var.set(f"{baseline.capital_limit:.0f}")
        self.capital_entry.configure(state="readonly")
        self.baseline_status_var.set(
            f"{baseline.set_at[:10]} / 기준 {baseline.reference_price:,.0f}원"
        )
        self.baseline_set_button.configure(state="disabled")
        self.baseline_reset_button.configure(state="normal")

    def _set_trading_baseline(self) -> None:
        if not self._require_live_connection():
            return
        if not self._selected_symbol_ready():
            messagebox.showwarning("종목 세팅 필요", "6자리 종목번호와 회사명을 먼저 세팅해 주세요.")
            return
        if not self._account_connection_confirmed(self.service.account_info):
            messagebox.showwarning("계좌 연결 필요", "계좌 연결과 잔고 확인을 먼저 완료해 주세요.")
            return
        balance = self.service.balance_summary
        if balance is None:
            messagebox.showwarning(
                "계좌 잔고 필요",
                "'계좌잔고 불러오기'로 주문가능금액을 먼저 확인해 주세요.",
            )
            return

        current_price = self._selected_current_price()
        if current_price <= 0:
            self.service.request_current_price(self.symbol_var.get())
            current_price = self._selected_current_price()
        available_funds = (
            balance.orderable_amount if balance.orderable_amount > 0 else balance.deposit
        )
        capital_limit = _parse_money_input(self.capital_var.get())
        validation_message = _baseline_validation_message(
            capital_limit,
            current_price,
            available_funds,
        )
        if validation_message:
            messagebox.showwarning("금액 세팅 확인", validation_message)
            self._refresh()
            return

        baseline = TradingBaseline(
            symbol=normalize_symbol(self.symbol_var.get()),
            capital_limit=capital_limit,
            reference_price=current_price,
            set_at=datetime.now().isoformat(timespec="seconds"),
        )
        self.service.storage.save_trading_baseline(baseline)
        self._clear_all_price_triggers()
        self._apply_trading_baseline(baseline)
        self.service.configure(baseline.symbol, baseline.capital_limit, self._settings())
        self.service.storage.log(
            "INFO",
            "금액세팅",
            f"{baseline.symbol} 운용 한도 {baseline.capital_limit:,.0f}원과 "
            f"기준가 {baseline.reference_price:,.0f}원을 {baseline.set_at[:10]}에 고정했습니다.",
        )
        self._refresh()

    def _reset_trading_baseline(self) -> None:
        baseline = self._selected_trading_baseline()
        if baseline is None:
            return
        if self.service.running:
            self.service.stop()
        self._clear_real_order_authorization(
            "고정 운용금액 리세팅으로 실거래 세션 승인을 해제했습니다."
        )
        self.service.storage.remove_trading_baseline(baseline.symbol)
        self._clear_all_price_triggers()
        self._apply_trading_baseline(None)
        self.service.configure(baseline.symbol, self._operating_capital(), self._settings())
        self.service.storage.log(
            "WARN",
            "금액세팅",
            f"{baseline.symbol}의 고정 운용금액과 기준가를 리세팅했습니다.",
        )
        self._refresh()

    def _build_percent_trigger_box(self, parent: ttk.Frame, side: str, column: int) -> None:
        is_buy = side == "BUY"
        title = (
            "상승 시 자동매수 주문거래"
            if is_buy
            else "하락 시 자동매도 주문거래"
        )
        sign = "+" if is_buy else "-"
        button_text = "자동매수 설정" if is_buy else "자동매도 설정"
        percentage_var = self.buy_percent_var if is_buy else self.sell_percent_var
        status_var = self.buy_trigger_status_var if is_buy else self.sell_trigger_status_var

        box = ttk.LabelFrame(parent, text=title, padding=8)
        box.grid(row=0, column=column, sticky="nsew", padx=(4, 0 if column == 3 else 4))
        ttk.Label(box, text=sign, font=("Malgun Gothic", 11, "bold")).grid(row=0, column=0)
        ttk.Entry(
            box,
            textvariable=percentage_var,
            width=6,
            justify="right",
            validate="key",
            validatecommand=(self.register(_percentage_input_allowed), "%P"),
        ).grid(row=0, column=1, padx=(4, 2))
        ttk.Label(box, text="%").grid(row=0, column=2, padx=(0, 6))
        button = ttk.Button(
            box,
            text=button_text,
            width=12,
            command=lambda: self._arm_price_trigger(side),
        )
        button.grid(row=0, column=3)
        ttk.Label(box, textvariable=status_var, foreground="#555555").grid(
            row=1,
            column=0,
            columnspan=4,
            sticky="w",
            pady=(5, 0),
        )
        if is_buy:
            self.buy_trigger_button = button
        else:
            self.sell_trigger_button = button

    def _table(self, parent: ttk.Frame, title: str, columns: tuple[str, ...], column: int) -> ttk.Treeview:
        frame = ttk.LabelFrame(parent, text=title, padding=8)
        frame.grid(row=0, column=column, sticky="nsew", padx=(0 if column == 0 else 6, 0))
        frame.rowconfigure(0, weight=1)
        frame.columnconfigure(0, weight=1)
        table = ttk.Treeview(frame, columns=columns, show="headings", height=16)
        for name in columns:
            table.heading(name, text=name)
            table.column(name, width=90, stretch=True)
        table.grid(row=0, column=0, sticky="nsew")
        scrollbar = ttk.Scrollbar(frame, orient="vertical", command=table.yview)
        scrollbar.grid(row=0, column=1, sticky="ns")
        table.configure(yscrollcommand=scrollbar.set)
        return table

    def _open_trade_history_file(self) -> None:
        path = self.service.storage.trade_history_path
        if not path.exists():
            messagebox.showwarning("매수·매도 이력", "아직 생성된 CSV 이력 파일이 없습니다.")
            return
        webbrowser.open(path.resolve().as_uri())

    def _open_operations_window(self) -> None:
        self.operations_window.deiconify()
        self.operations_window.lift()
        self.operations_window.focus_force()

    def _open_trade_history_window(self) -> None:
        self.trade_history_window.deiconify()
        self.trade_history_window.lift()
        self.trade_history_window.focus_force()

    def _open_monitor_window(self) -> None:
        self._refresh_monitor()
        self.monitor_window.deiconify()
        self.monitor_window.lift()
        self.monitor_window.focus_force()
        self._schedule_monitor_tick()

    def _close_monitor_window(self) -> None:
        if self._monitor_after_id is not None:
            self.after_cancel(self._monitor_after_id)
            self._monitor_after_id = None
        self.monitor_window.withdraw()

    def _schedule_monitor_tick(self) -> None:
        if self._monitor_after_id is None and self.monitor_window.winfo_viewable():
            self._monitor_after_id = self.after(30000, self._monitor_tick)

    def _monitor_tick(self) -> None:
        self._monitor_after_id = None
        if not self.monitor_window.winfo_viewable():
            return
        if self.service.running and self.service.account_info.connected:
            self._evaluate_monitor_profiles()
        self._schedule_monitor_tick()

    def _open_condition_search(self) -> None:
        if self.service.connection_mode != "ACTIVEX" or not self.service.account_info.connected:
            messagebox.showwarning("조건검색", "키움 OpenAPI+ 로그인 후 조건검색을 사용할 수 있습니다.")
            return
        try:
            conditions = self.service.list_saved_conditions()
        except RuntimeError as exc:
            messagebox.showerror("조건검색", str(exc))
            return
        window = tk.Toplevel(self)
        window.title("키움 조건검색")
        window.geometry("550x560")
        body = ttk.Frame(window, padding=10)
        body.pack(fill="both", expand=True)
        body.columnconfigure(0, weight=1)
        body.rowconfigure(3, weight=1)
        selection = tk.StringVar()
        choices = [f"{index} · {name}" for index, name in conditions]
        ttk.Combobox(body, textvariable=selection, values=choices, state="readonly").grid(row=0, column=0, sticky="ew")
        if choices:
            selection.set(choices[0])
        filter_var = tk.StringVar()
        filter_row = ttk.Frame(body)
        filter_row.grid(row=1, column=0, sticky="ew", pady=(6, 0))
        filter_row.columnconfigure(1, weight=1)
        ttk.Label(filter_row, text="결과 필터").grid(row=0, column=0, padx=(0, 8))
        ttk.Entry(filter_row, textvariable=filter_var).grid(row=0, column=1, sticky="ew")
        status = tk.StringVar(value="조건식을 선택하고 조회해 주세요.")
        ttk.Label(body, textvariable=status).grid(row=2, column=0, sticky="w", pady=6)
        result_frame = ttk.Frame(body)
        result_frame.grid(row=3, column=0, sticky="nsew")
        result_frame.columnconfigure(0, weight=1)
        result_frame.rowconfigure(0, weight=1)
        table = ttk.Treeview(result_frame, columns=("symbol", "name"), show="headings")
        table.heading("symbol", text="검색된 종목코드")
        table.heading("name", text="종목명")
        table.column("symbol", width=130, stretch=False)
        table.grid(row=0, column=0, sticky="nsew")
        result_scroll = ttk.Scrollbar(result_frame, orient="vertical", command=table.yview)
        result_scroll.grid(row=0, column=1, sticky="ns")
        table.configure(yscrollcommand=result_scroll.set)
        result_symbols: list[str] = []

        def show_filtered(*_args) -> None:
            query = filter_var.get().strip().casefold()
            for item in table.get_children():
                table.delete(item)
            for symbol in result_symbols:
                cached = self.service.watchlist_quotes.get(symbol)
                name = (cached.name if cached else "") or known_symbol_name(symbol)
                if not query or query in symbol.casefold() or query in name.casefold():
                    table.insert("", "end", values=(symbol, name))

        filter_var.trace_add("write", show_filtered)

        def search() -> None:
            choice = selection.get()
            if choice not in choices:
                return
            index, name = conditions[choices.index(choice)]
            try:
                symbols = self.service.search_condition(index, name)
            except RuntimeError as exc:
                messagebox.showerror("조건검색", str(exc), parent=window)
                return
            result_symbols[:] = symbols
            show_filtered()
            status.set(f"{name}: {len(symbols)}종목 조회 · 자동 주문 대상 아님")

        def register_selected() -> None:
            selected = table.selection()
            if not selected:
                return
            symbol = table.item(selected[0], "values")[0]
            self.service.add_watchlist_symbol(symbol)
            self._refresh_monitor()
            status.set(f"{symbol} 관심종목 등록 완료 · 자동 주문 승인과 별개")

        def register_all() -> None:
            symbols = [table.item(item, "values")[0] for item in table.get_children()]
            if not symbols:
                return
            if not messagebox.askyesno("관심종목 일괄 등록", f"조회된 {len(symbols)}종목을 관심종목에 등록할까요? 최대 20개까지 등록됩니다.", parent=window):
                return
            added, skipped = self.service.add_watchlist_symbols(symbols)
            self._refresh_monitor()
            status.set(f"{added}종목 등록, {skipped}종목 건너뜀 · 자동 주문 승인과 별개")

        actions = ttk.Frame(body)
        actions.grid(row=4, column=0, sticky="ew", pady=(8, 0))
        ttk.Button(actions, text="조회", command=search).pack(side="left")
        ttk.Button(actions, text="선택 종목 등록", command=register_selected).pack(side="left", padx=6)
        ttk.Button(actions, text="결과 일괄 등록", command=register_all).pack(side="left")

    def _load_monitor_chart(self, _event=None) -> None:
        selected = self.monitor_table.selection()
        if not selected or not self.service.account_info.connected:
            return
        values = self.monitor_table.item(selected[0], "values")
        if not values:
            return
        symbol = normalize_symbol(values[0])
        interval = self.monitor_chart_interval.get()
        self.monitor_chart_candles = self.service.request_monitor_candles(symbol, interval)
        self.monitor_chart_symbol = symbol
        profile = next(
            (item for item in self._strategy_profiles[:3] if normalize_symbol(item.get("symbol", "")) == symbol),
            None,
        )
        self.monitor_daily_ma_values = {}
        if profile is not None:
            minute = profile.get("bar", {}).get("minute", {})
            self.monitor_chart_ma_periods = (
                int(minute.get("shortPeriod", 5)), int(minute.get("longPeriod", 20))
            )
            pdf = profile.get("pdf", {})
            if pdf.get("enabled") and pdf.get("dailyMaEnabled"):
                periods = (int(pdf.get("dailyShortPeriod", 5)), int(pdf.get("dailyLongPeriod", 7)))
                self.monitor_daily_ma_values = self.service.request_monitor_daily_averages(
                    symbol, self.monitor_chart_candles, periods
                )
        else:
            self.monitor_chart_ma_periods = (5, 20)
        self.monitor_chart_title.set(
            f"{symbol} {values[1]} · {interval}분봉 {len(self.monitor_chart_candles)}개 · "
            f"분봉 이평 {self.monitor_chart_ma_periods[0]}/{self.monitor_chart_ma_periods[1]}"
        )
        self._update_monitor_indicators(symbol)
        self._draw_candle_chart(self.monitor_chart_canvas, self.monitor_chart_candles)

    def _update_monitor_indicators(self, symbol: str) -> None:
        getter = getattr(self.service, "pdf_indicator_state", None)
        state = getter(symbol) if callable(getter) else None
        if state is None:
            self.monitor_indicator_text.set("이평선 - · 시초가 - · 전일 종가 -")
            return
        self.monitor_indicator_text.set(
            f"이평선 {'O' if state[0] else 'X'} · "
            f"시초가 {'O' if state[1] else 'X'} · "
            f"전일 종가 {'O' if state[2] else 'X'}"
        )

    def _refresh_monitor(self) -> None:
        if not hasattr(self, "monitor_table"):
            return
        for item in self.monitor_table.get_children():
            self.monitor_table.delete(item)
        for item in self.monitor_holdings_table.get_children():
            self.monitor_holdings_table.delete(item)
        symbol = normalize_symbol(self.symbol_var.get())
        name = self.symbol_name_var.get().strip() or "종목명 미설정"
        connected = self.connection_state_var.get()
        ready = bool(symbol and symbol != "000000" and name != "종목명 미설정")
        status = "종목 세팅 완료" if ready else "종목 세팅 필요"
        tag = "ready" if ready else "warning"
        watch_rows = self.service.watchlist_rows()
        shown = {quote.symbol for quote in watch_rows}
        profiles = self._strategy_profiles[:3]
        for profile in profiles:
            configured_symbol = normalize_symbol(profile.get("symbol", ""))
            if configured_symbol and configured_symbol != "000000" and configured_symbol not in shown:
                watch_rows.append(self.service.watchlist_quotes.get(configured_symbol) or WatchlistQuote(
                    symbol=configured_symbol, name=str(profile.get("symbol_name", "")).strip(),
                ))
                shown.add(configured_symbol)
        self.monitor_title_var.set(f"자동매매 모니터 · 표시 {len(watch_rows)}종목 · {connected}")
        if not watch_rows and ready:
            self.monitor_table.insert("", "end", values=(symbol, name, "-", "-", "-", "-", "-", "-", "-", status), tags=(tag,))
        for quote in watch_rows:
            has_price = quote.current_price > 0
            self.monitor_table.insert(
                "", "end",
                values=(
                    quote.symbol, quote.name or "미조회",
                    f"{quote.current_price:,.0f}" if has_price else "-",
                    f"{quote.open_price:,.0f}" if quote.open_price > 0 else "-",
                    f"{quote.current_price - quote.change:,.0f}" if has_price and quote.current_price - quote.change > 0 else "-",
                    f"{quote.high_price:,.0f}" if quote.high_price > 0 else "-",
                    f"{quote.change_rate:+.2f}%" if has_price else "-",
                    f"{quote.volume:,}" if quote.volume else "-",
                    f"{quote.trade_value:,.0f}" if quote.trade_value else "-",
                    getattr(self, "_monitor_decisions", {}).get(quote.symbol, "관심종목 등록"),
                ),
                tags=("ready",),
            )
        balance = self.service.balance_summary
        for holding in list(balance.holdings) if balance else []:
            self.monitor_holdings_table.insert(
                "", "end",
                values=(holding.symbol, holding.name or "미조회", f"{holding.quantity:,}", f"{holding.average_price:,.0f}", f"{holding.current_price:,.0f}", f"{holding.profit_loss:,.0f}", f"{holding.profit_rate:.2f}%"),
            )

    def _evaluate_monitor_profiles(self) -> None:
        profiles = self._strategy_profiles[:3]
        settings = {
            normalize_symbol(profile.get("symbol", "")): StrategySettings(
                dmi_period=int(profile.get("dmi_period", 14)), profile=profile
            )
            for profile in profiles
            if normalize_symbol(profile.get("symbol", "")) not in ("", "000000")
        }
        if not settings or not self.service.account_info.connected:
            messagebox.showwarning("전략 판단", "설정 1~3의 종목과 키움 API 연결을 확인해 주세요.")
            return
        if self.service.request_balance(
            self._account_for_api(), password=self._account_password_for_order()
        ) is None:
            self._monitor_decisions = {
                symbol: "잔고 조회 실패 · 주문 불가" for symbol in settings
            }
            self._refresh_monitor()
            return
        self.service.refresh_watchlist_quotes(tuple(settings))
        results = self.service.evaluate_watch_symbols(settings)
        candidates = self.service.order_candidates(results, settings)
        quantities = self.service.plan_candidate_quantities(candidates, settings)
        self._monitor_decisions = {
            symbol: (
                f"{candidates[symbol]} {quantities[symbol]:,}주 계획 · 주문 안 함 · {decision.reason}"
                if quantities.get(symbol, 0) > 0
                else "한도/현재가 부족 · 주문 불가" if symbol in candidates
                else decision.reason if decision else "데이터 부족/조회 실패"
            )
            for symbol, decision in results.items()
        }
        if self.monitor_chart_symbol in results:
            self._update_monitor_indicators(self.monitor_chart_symbol)
        self._refresh_monitor()

    def _show_symbol_source_notice(self) -> None:
        try:
            markets = list(self.service.list_market_symbols().items())
        except (ValueError, RuntimeError) as exc:
            messagebox.showerror("전 종목 로딩", str(exc))
            return
        window = tk.Toplevel(self)
        window.title("키움 전 종목 목록")
        window.geometry("680x620")
        frame = ttk.Frame(window, padding=8)
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(2, weight=1)
        count = sum(len(symbols) for _, symbols in markets)
        status = tk.StringVar(value=f"KOSPI/KOSDAQ {count:,}종목")
        ttk.Label(frame, textvariable=status).grid(row=0, column=0, sticky="w")
        filter_row = ttk.Frame(frame)
        filter_row.grid(row=1, column=0, sticky="ew", pady=6)
        filter_row.columnconfigure(1, weight=1)
        ttk.Label(filter_row, text="종목 검색").grid(row=0, column=0, padx=(0, 8))
        query = tk.StringVar()
        ttk.Entry(filter_row, textvariable=query).grid(row=0, column=1, sticky="ew")
        table_frame = ttk.Frame(frame)
        table_frame.grid(row=2, column=0, sticky="nsew")
        table_frame.columnconfigure(0, weight=1)
        table_frame.rowconfigure(0, weight=1)
        table = ttk.Treeview(table_frame, columns=("market", "symbol", "name"), show="headings")
        table.heading("market", text="시장")
        table.heading("symbol", text="종목코드")
        table.heading("name", text="종목명")
        table.column("market", width=90, stretch=False)
        table.column("symbol", width=110, stretch=False)
        table.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(table_frame, orient="vertical", command=table.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        table.configure(yscrollcommand=scroll.set)
        rows = [
            (market, symbol, known_symbol_name(symbol))
            for market, symbols in markets for symbol in symbols
        ]

        def redraw(*_args) -> None:
            term = query.get().strip().casefold()
            for item in table.get_children():
                table.delete(item)
            for market, symbol, name in rows:
                if not term or term in symbol.casefold() or term in name.casefold():
                    table.insert("", "end", values=(market, symbol, name))

        def register_selected() -> None:
            selection = table.selection()
            if not selection:
                return
            symbol = table.item(selection[0], "values")[1]
            added = self.service.add_watchlist_symbol(symbol)
            status.set(
                f"{symbol} 관심종목 등록 완료 · 자동주문은 프로필 설정 필요" if added
                else self.service.last_api_message
            )
            self._refresh_monitor()

        query.trace_add("write", redraw)
        redraw()
        ttk.Button(frame, text="선택 종목 등록", command=register_selected).grid(
            row=3, column=0, sticky="w", pady=(8, 0)
        )

    def _load_strategy_profiles(self) -> None:
        try:
            saved = json.loads(self._strategy_profile_path.read_text(encoding="utf-8"))
            profiles = saved.get("profiles")
            if not isinstance(profiles, list) or len(profiles) != 20:
                return
            active = int(saved.get("active", 0))
            if not 0 <= active < 20:
                return
            self._strategy_profiles = [merge_profile(item, index) for index, item in enumerate(profiles)]
            if any(not 1 <= int(item["dmi_period"]) <= 99 for item in self._strategy_profiles):
                return
            self._active_strategy_profile = active
            ratio = int(saved.get("close_buy_ratio", 50))
            self._saved_close_buy_ratio = max(0, min(100, ratio))
        except (OSError, ValueError, TypeError, AttributeError):
            return

    def _save_strategy_profiles(self) -> None:
        path = self._strategy_profile_path
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(path.suffix + ".tmp")
        payload = {
            "active": self._active_strategy_profile,
            "close_buy_ratio": self.close_buy_ratio_var.get(),
            "profiles": self._strategy_profiles,
        }
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(path)
        self.service.close_buy_ratio = max(0, min(100, int(self.close_buy_ratio_var.get())))

    def _save_settings(self) -> None:
        settings = StrategySettings(dmi_period=max(1, int(float(self.dmi_period_var.get()))))
        self._strategy_profiles[self._active_strategy_profile]["dmi_period"] = settings.dmi_period
        self.service.configure(self.symbol_var.get(), self._operating_capital(), settings)
        self._save_strategy_profiles()
        if self.symbol_var.get().strip() != self.service.symbol:
            self.symbol_var.set(self.service.symbol)
        if self.service.symbol_name:
            self.symbol_name_var.set(self.service.symbol_name)
        self._refresh()

    def _start(self) -> None:
        self._save_settings()
        profile_settings = self._active_pdf_profile_settings()
        pdf_mode = any(profile.get("pdf", {}).get("enabled") for profile in self._strategy_profiles[:3])
        if self.kiwoom_auto_order_var.get():
            if not self._require_live_connection():
                return
            if pdf_mode and not self._profile_trading_ready(profile_settings):
                messagebox.showwarning("자동운용 준비 필요", "기획서 설정의 종목·계좌·실거래 승인을 확인해 주세요.")
                return
            if not pdf_mode and not self._trading_ready():
                messagebox.showwarning("자동운용 준비 필요", self.trade_ready_var.get())
                return
            if not pdf_mode and self.service.real_time_symbol != normalize_symbol(self.symbol_var.get()):
                self.service.register_real_time_price(self.symbol_var.get())
            if pdf_mode and self.service.profile_real_time_symbols != tuple(profile_settings):
                self.service.register_profile_realtime(tuple(profile_settings))
                if self.service.profile_real_time_symbols != tuple(profile_settings):
                    messagebox.showwarning("실시간 등록 실패", self.service.last_api_message)
                    return
            if self._real_trading_account() and not self._regular_market_open():
                self.service.storage.log(
                    "INFO",
                    "자동주문",
                    "자동운용을 준비했습니다. 키움 장시작시간(0s) 또는 "
                    "주식체결(0B) 장중 신호가 확인되면 DMI 전략 판단과 주문을 시작합니다.",
                )
        self.service.start()
        self._last_profile_scan_at = 0.0
        self._refresh()

    def _active_pdf_profile_settings(self) -> dict[str, StrategySettings]:
        settings: dict[str, StrategySettings] = {}
        for profile in self._strategy_profiles[:3]:
            if not profile.get("pdf", {}).get("enabled"):
                continue
            symbol = normalize_symbol(profile.get("symbol", ""))
            if symbol and symbol != "000000":
                settings[symbol] = StrategySettings(
                    dmi_period=int(profile.get("dmi_period", 14)), profile=deepcopy(profile)
                )
        return settings

    def _profile_trading_ready(self, settings: dict[str, StrategySettings]) -> bool:
        enabled_count = sum(bool(profile.get("pdf", {}).get("enabled")) for profile in self._strategy_profiles[:3])
        if not settings or len(settings) != enabled_count or not self._account_connection_confirmed(self.service.account_info):
            return False
        if not clean_account_number(self._account_for_api()) or self._operating_capital() <= 0:
            return False
        if self._real_trading_account() and not self._real_order_session_ready():
            return False
        return all(
            not validate_profile(item.profile, int(item.profile.get("slot", 1)) - 1)
            for item in settings.values()
        )

    def _stop(self) -> None:
        self.service.stop()
        self._clear_real_order_authorization("자동운용 중지로 실거래 세션 승인을 해제했습니다.")
        self._refresh()

    def _emergency_stop(self) -> None:
        self.service.emergency_stop()
        self._clear_real_order_authorization("긴급 정지로 실거래 세션 승인을 해제했습니다.")
        self._clear_all_price_triggers()
        self._refresh()

    def _close_app(self) -> None:
        if self._monitor_after_id is not None:
            self.after_cancel(self._monitor_after_id)
            self._monitor_after_id = None
        self._clear_real_order_authorization()
        self._clear_account_password_session()
        try:
            self.service.stop()
            self.service.unregister_real_time()
            self.service.rest_api.clear_session()
        except Exception:
            pass
        self.destroy()

    def _real_trading_account(self) -> bool:
        return self.service.account_info.server_type == "실거래"

    def _real_order_session_ready(self) -> bool:
        if not self._real_trading_account():
            return False
        return bool(self.allow_real_order_var.get() and self._real_order_session_armed)

    def _regular_market_open(self) -> bool:
        if not self._real_trading_account():
            return True
        checker = getattr(self.service, "is_regular_market_open", None)
        if callable(checker):
            return bool(checker())
        return _regular_market_is_open(self.service.latest_market_session_status())

    def _clear_real_order_authorization(self, log_message: str = "") -> None:
        was_armed = self._real_order_session_armed or self.allow_real_order_var.get()
        self._real_order_session_armed = False
        self.allow_real_order_var.set(False)
        self._last_auto_market_state = None
        if was_armed and log_message:
            self.service.storage.log("WARN", "주문", log_message)

    def _toggle_real_order_authorization(self) -> None:
        if not self.allow_real_order_var.get():
            self._clear_real_order_authorization("사용자가 실거래 세션 승인을 해제했습니다.")
            if self.service.running and self._real_trading_account():
                self.service.stop()
            self._refresh()
            return

        account = self._account_for_api()
        baseline = self._selected_trading_baseline()
        if (
            not self._real_trading_account()
            or not self._account_connection_confirmed(self.service.account_info)
            or not account
            or not self._selected_symbol_ready()
            or not self._order_quantity_valid()
            or baseline is None
        ):
            self.allow_real_order_var.set(False)
            self._real_order_session_armed = False
            messagebox.showwarning(
                "실거래 준비 필요",
                "실전 계좌 연결, 종목 세팅, 1주 이상 주문 수량, 금액 세팅을 먼저 완료해 주세요.",
            )
            self._refresh()
            return

        confirmed = messagebox.askyesno(
            "실거래 자동주문 세션 승인",
            f"계좌 {mask_account_number(account)} / 종목 {self.symbol_var.get()} "
            f"{self.symbol_name_var.get()}\n"
            f"주문 수량 {self._order_quantity()}주 / 고정 운용금액 {baseline.capital_limit:,.0f}원\n\n"
            "키움 정규장 장중 신호가 확인되면 DMI 전환 또는 설정한 가격 조건에 따라 "
            "추가 확인 없이 실제 시장가 주문이 전송될 수 있습니다.\n"
            "이 승인은 앱 종료, 자동운용 중지, 연결 해제 또는 긴급 정지 시 사라집니다.\n\n"
            "계좌, 종목, 수량과 운용금액을 확인했으며 이번 실행 세션의 실거래를 승인하시겠습니까?",
        )
        self._real_order_session_armed = confirmed
        self.allow_real_order_var.set(confirmed)
        if confirmed:
            self.service.storage.log(
                "WARN",
                "주문",
                f"{mask_account_number(account)} 실거래 자동주문 세션을 사용자가 승인했습니다.",
            )
        self._refresh()

    def _on_account_password_changed(self, *_args) -> None:
        if self._suppress_password_trace:
            return
        password = self.account_password_var.get().strip()
        self._session_password_account = ""
        self._account_access_verified = False
        self.account_password_status_var.set("입력 중" if password else "미확인")
        self._update_connection_badge(False)
        self._update_trade_buttons()

    def _clear_account_password_session(
        self,
        status: str = "미확인",
        clear_entry: bool = True,
    ) -> None:
        self._session_password_account = ""
        self._account_access_verified = False
        if clear_entry:
            self._suppress_password_trace = True
            try:
                self.account_password_var.set("")
            finally:
                self._suppress_password_trace = False
        self.account_password_status_var.set(status)

    def _password_session_ready(self) -> bool:
        return _account_password_session_ready(
            self.service.account_info.connection_method,
            self._account_for_api(),
            self._session_password_account,
            self.account_password_var.get(),
        )

    def _account_password_for_order(self) -> str:
        if self.service.account_info.connection_method == "REST API":
            return ""
        return self.account_password_var.get().strip() if self._password_session_ready() else ""

    def _handle_order_account_verification(self) -> None:
        if self.service.account_info.connection_method == "REST API":
            return
        if self.service.last_order_account_access_verified is False:
            self._clear_account_password_session(status="확인 실패")
            self.status_text.set(self.service.last_api_message)

    def _open_login_dialog(self) -> None:
        dialog = KiwoomLoginDialog(self)
        self.wait_window(dialog)
        if dialog.result is None:
            return
        user_id = dialog.result
        if not user_id:
            messagebox.showwarning("로그인 ID 필요", "키움 ID를 입력해 주세요.")
            return
        self.service.storage.log("INFO", "계좌", "입력한 ID와 OpenAPI+ 로그인 ID 확인을 시작합니다.")
        self._connect_account(user_id)

    def _connect_account(self, expected_user_id: str) -> None:
        self._set_login_buttons_state("disabled")
        self._clear_real_order_authorization()
        self._clear_account_password_session()
        self._selected_account_full = ""
        self._set_account_display("")
        self._update_connection_badge(False)
        self._account_poll_count = 0
        message = self.service.start_account_connection(expected_user_id)
        self.status_text.set(f"키움 계좌 연결: {message}")
        if "로그인 창" in message or "이미" in message:
            self._schedule_account_poll()
        else:
            self._set_login_buttons_state("normal")
            self._refresh()

    def _open_rest_login_dialog(self) -> None:
        dialog = KiwoomRestLoginDialog(self)
        self.wait_window(dialog)
        if dialog.result is None:
            return
        app_key, secret_key, mock = dialog.result
        dialog.result = None
        if not app_key or not secret_key:
            app_key = ""
            secret_key = ""
            messagebox.showwarning("REST API 키 필요", "AppKey와 SecretKey를 모두 입력해 주세요.")
            return
        self._connect_rest_account(app_key, secret_key, mock)
        app_key = ""
        secret_key = ""

    def _connect_rest_account(self, app_key: str, secret_key: str, mock: bool) -> None:
        self._set_login_buttons_state("disabled")
        self._clear_real_order_authorization()
        self._clear_account_password_session(status="REST 불필요")
        self._update_connection_badge(False)
        server_type = "모의투자" if mock else "실전투자"
        self.status_text.set(f"키움 REST API {server_type} 토큰과 계좌를 확인하고 있습니다.")
        self.update_idletasks()
        account_info = self.service.start_rest_connection(app_key, secret_key, mock=mock)
        app_key = ""
        secret_key = ""
        if account_info.connected and account_info.accounts:
            self._selected_account_full = account_info.accounts[0]
            self._set_account_display(self._selected_account_full)
            self._account_access_verified = True
            if self._selected_symbol_ready():
                self.service.request_current_price(self.symbol_var.get())
                self.service.request_chart_candles(3, self.symbol_var.get())
                self.service.register_real_time_price(self.symbol_var.get())
            self.service.request_balance(self._selected_account_full)
        else:
            self._account_access_verified = False
            self._selected_account_full = ""
            self._set_account_display("")
        self._set_login_buttons_state("normal")
        self._refresh()
        if account_info.connected:
            self._show_account_info_window()

    def _set_login_buttons_state(self, state: str) -> None:
        self.account_button.configure(state=state)
        self.rest_account_button.configure(state=state)

    def _check_account_environment(self) -> None:
        message = self.service.check_account_environment()
        self.status_text.set(f"키움 연결환경: {message}")
        if self.service.account_info.accounts:
            if self._selected_account_full not in self.service.account_info.accounts:
                self._selected_account_full = self.service.account_info.accounts[0]
            self._set_account_display(self._selected_account_full)
        if not self.service.account_info.connected:
            self._clear_account_password_session()
        elif self.service.account_info.connection_method == "REST API":
            self._clear_account_password_session(status="REST 불필요")
            self._account_access_verified = True
        self._refresh()
        if self._account_connection_confirmed(self.service.account_info):
            self._show_account_info_window()

    def _open_watchlist_window(self) -> None:
        if self._watchlist_window is not None and self._watchlist_window.winfo_exists():
            self._watchlist_window.deiconify()
            self._watchlist_window.lift()
            self._render_watchlist_rows()
            return

        window = tk.Toplevel(self)
        self._watchlist_window = window
        window.title("키움 관심종목")
        window.geometry("980x520")
        window.minsize(820, 420)
        window.transient(self)
        window.protocol("WM_DELETE_WINDOW", self._close_watchlist_window)
        window.columnconfigure(0, weight=1)
        window.rowconfigure(1, weight=1)

        self.watchlist_symbol_var = tk.StringVar(value=self.symbol_var.get())
        self.watchlist_auto_link_var = tk.BooleanVar(value=True)
        self.watchlist_status_var = tk.StringVar(value="관심종목을 선택하면 메인 차트와 자동 연결됩니다.")
        self.watchlist_detail_vars = {
            key: tk.StringVar(value="-")
            for key in (
                "종목",
                "현재가",
                "전일대비",
                "등락률",
                "거래량",
                "거래대금",
                "시가",
                "고가",
                "저가",
                "매도호가",
                "매수호가",
                "체결시간",
            )
        }

        toolbar = ttk.Frame(window, padding=(12, 12, 12, 8))
        toolbar.grid(row=0, column=0, sticky="ew")
        ttk.Label(toolbar, text="종목코드").pack(side="left")
        entry = ttk.Entry(toolbar, textvariable=self.watchlist_symbol_var, width=10)
        entry.pack(side="left", padx=(5, 5))
        entry.bind("<Return>", lambda _event: self._register_watchlist_symbol())
        ttk.Button(toolbar, text="등록", command=self._register_watchlist_symbol).pack(side="left")
        ttk.Button(toolbar, text="삭제", command=self._remove_watchlist_symbol).pack(
            side="left",
            padx=(5, 0),
        )
        ttk.Button(toolbar, text="새로고침", command=self._refresh_watchlist_quotes).pack(
            side="left",
            padx=(5, 0),
        )
        ttk.Button(toolbar, text="선택 연결", command=self._activate_watchlist_selection).pack(
            side="left",
            padx=(5, 0),
        )
        ttk.Checkbutton(
            toolbar,
            text="선택 시 차트 자동 연결",
            variable=self.watchlist_auto_link_var,
        ).pack(side="left", padx=(12, 0))
        ttk.Button(toolbar, text="닫기", command=self._close_watchlist_window).pack(side="right")

        body = ttk.Frame(window, padding=(12, 0, 12, 8))
        body.grid(row=1, column=0, sticky="nsew")
        body.columnconfigure(0, weight=3)
        body.columnconfigure(1, weight=1)
        body.rowconfigure(0, weight=1)

        table_frame = ttk.Frame(body)
        table_frame.grid(row=0, column=0, sticky="nsew", padx=(0, 10))
        table_frame.columnconfigure(0, weight=1)
        table_frame.rowconfigure(0, weight=1)
        columns = ("시장", "종목코드", "종목명", "현재가", "대비", "등락률", "거래량")
        table = ttk.Treeview(
            table_frame,
            columns=columns,
            show="headings",
            selectmode="browse",
        )
        self._watchlist_table = table
        widths = (55, 76, 140, 94, 82, 76, 110)
        for column, width in zip(columns, widths):
            table.heading(column, text=column)
            table.column(column, width=width, minwidth=50, anchor="e" if column not in ("시장", "종목코드", "종목명") else "center")
        table.tag_configure("up", foreground="#c92f3c")
        table.tag_configure("down", foreground="#245db5")
        table.tag_configure("flat", foreground="#343a40")
        table.grid(row=0, column=0, sticky="nsew")
        scrollbar = ttk.Scrollbar(table_frame, orient="vertical", command=table.yview)
        scrollbar.grid(row=0, column=1, sticky="ns")
        table.configure(yscrollcommand=scrollbar.set)
        table.bind("<<TreeviewSelect>>", self._on_watchlist_row_selected)
        table.bind("<Double-1>", lambda _event: self._activate_watchlist_selection())

        detail_panel = ttk.LabelFrame(body, text="선택 종목 정보", padding=12)
        detail_panel.grid(row=0, column=1, sticky="nsew")
        detail_panel.columnconfigure(1, weight=1)
        for row, key in enumerate(self.watchlist_detail_vars):
            ttk.Label(detail_panel, text=key).grid(row=row, column=0, sticky="w", pady=4)
            ttk.Label(
                detail_panel,
                textvariable=self.watchlist_detail_vars[key],
                anchor="e",
                font=("Malgun Gothic", 9, "bold") if key in ("종목", "현재가") else None,
            ).grid(row=row, column=1, sticky="ew", padx=(12, 0), pady=4)

        ttk.Label(
            window,
            textvariable=self.watchlist_status_var,
            padding=(12, 4, 12, 10),
        ).grid(row=2, column=0, sticky="ew")

        self._render_watchlist_rows()
        entry.focus_set()
        if self.service.account_info.connected:
            window.after_idle(self._refresh_watchlist_quotes)

    def _close_watchlist_window(self) -> None:
        if self._watchlist_link_after_id is not None:
            self.after_cancel(self._watchlist_link_after_id)
            self._watchlist_link_after_id = None
        if self._watchlist_window is not None and self._watchlist_window.winfo_exists():
            self._watchlist_window.destroy()
        self._watchlist_window = None
        self._watchlist_table = None
        self.watchlist_symbol_var = None
        self.watchlist_auto_link_var = None
        self.watchlist_status_var = None
        self.watchlist_detail_vars = {}

    def _register_watchlist_symbol(self) -> None:
        if self.watchlist_symbol_var is None:
            return
        symbol = self.service.add_watchlist_symbol(self.watchlist_symbol_var.get())
        if self.watchlist_status_var is not None:
            self.watchlist_status_var.set(self.service.last_api_message)
        if not symbol:
            return
        self.watchlist_symbol_var.set("")
        if self.service.account_info.connected:
            self._refresh_watchlist_quotes(select_symbol=symbol)
        else:
            self._render_watchlist_rows(select_symbol=symbol)

    def _remove_watchlist_symbol(self) -> None:
        symbol = self._selected_watchlist_symbol()
        if not symbol:
            messagebox.showwarning("관심종목 선택", "삭제할 관심종목을 선택해 주세요.")
            return
        if not messagebox.askyesno("관심종목 삭제", f"{symbol} 종목을 관심목록에서 삭제할까요?"):
            return
        self.service.remove_watchlist_symbol(symbol)
        if self.watchlist_status_var is not None:
            self.watchlist_status_var.set(self.service.last_api_message)
        self._render_watchlist_rows()

    def _refresh_watchlist_quotes(self, select_symbol: str = "") -> None:
        if self.service.account_info.connected:
            self.service.refresh_watchlist_quotes()
        elif self.watchlist_status_var is not None:
            self.watchlist_status_var.set("키움 API 연결 후 현재가와 거래 정보를 불러올 수 있습니다.")
        if self.watchlist_status_var is not None and self.service.account_info.connected:
            self.watchlist_status_var.set(self.service.last_api_message)
        self._render_watchlist_rows(select_symbol=select_symbol)

    def _render_watchlist_rows(self, select_symbol: str = "") -> None:
        table = self._watchlist_table
        if table is None or not table.winfo_exists():
            return
        current_selection = select_symbol or self._selected_watchlist_symbol()
        self._watchlist_suppress_auto_connect = True
        for item in table.get_children():
            table.delete(item)
        for quote in self.service.watchlist_rows():
            table.insert(
                "",
                "end",
                iid=quote.symbol,
                values=self._watchlist_values(quote),
                tags=(self._watchlist_tag(quote),),
            )
        if current_selection and table.exists(current_selection):
            table.selection_set(current_selection)
            table.focus(current_selection)
            table.see(current_selection)
            self._show_watchlist_details(self._watchlist_quote(current_selection))
        else:
            self._clear_watchlist_details()
        self.after(120, self._allow_watchlist_auto_connect)

    def _allow_watchlist_auto_connect(self) -> None:
        self._watchlist_suppress_auto_connect = False

    def _on_watchlist_row_selected(self, _event: tk.Event | None = None) -> None:
        symbol = self._selected_watchlist_symbol()
        self._show_watchlist_details(self._watchlist_quote(symbol))
        if self._watchlist_suppress_auto_connect:
            return
        if self.watchlist_auto_link_var is None or not self.watchlist_auto_link_var.get():
            return
        if not self.service.account_info.connected:
            return
        if self._watchlist_link_after_id is not None:
            self.after_cancel(self._watchlist_link_after_id)
        self._watchlist_link_after_id = self.after(350, self._activate_watchlist_selection)

    def _activate_watchlist_selection(self) -> None:
        self._watchlist_link_after_id = None
        symbol = self._selected_watchlist_symbol()
        if not symbol:
            messagebox.showwarning("관심종목 선택", "메인 차트와 연결할 관심종목을 선택해 주세요.")
            return
        if not self.service.account_info.connected:
            if self.watchlist_status_var is not None:
                self.watchlist_status_var.set("키움 API 연결 후 관심종목을 차트와 연결할 수 있습니다.")
            return

        self.symbol_var.set(symbol)
        self._load_trading_baseline(symbol)
        self.service.configure(symbol, self._operating_capital(), self._settings())
        self.service.request_current_price(symbol)
        timeframe = self.chart_timeframe_var.get()
        if timeframe.endswith("s"):
            self.service.register_real_time_price(symbol)
            self.service.select_realtime_chart(int(timeframe[:-1]))
        else:
            self.service.request_chart_candles(int(timeframe[:-1]), symbol)
            self.service.register_real_time_price(symbol)
        self.symbol_name_var.set(self.service.symbol_name)
        self._refresh()
        self._render_watchlist_rows(select_symbol=symbol)
        self.main_notebook.select(self.dmi_chart_tab)
        if self.watchlist_status_var is not None:
            self.watchlist_status_var.set(
                f"{symbol} {self.service.symbol_name} 시세·실시간·차트를 자동 연결했습니다."
            )

    def _selected_watchlist_symbol(self) -> str:
        table = self._watchlist_table
        if table is None or not table.winfo_exists():
            return ""
        selected = table.selection()
        return normalize_symbol(selected[0]) if selected else ""

    def _watchlist_quote(self, symbol: str) -> WatchlistQuote | None:
        normalized = normalize_symbol(symbol)
        return next(
            (quote for quote in self.service.watchlist_rows() if quote.symbol == normalized),
            None,
        )

    def _show_watchlist_details(self, quote: WatchlistQuote | None) -> None:
        if quote is None or not self.watchlist_detail_vars:
            self._clear_watchlist_details()
            return
        has_price = quote.current_price > 0
        values = {
            "종목": f"{quote.symbol} {quote.name or '미조회'}",
            "현재가": f"{quote.current_price:,.0f}원" if has_price else "-",
            "전일대비": self._format_watchlist_change(quote.change) if has_price else "-",
            "등락률": f"{quote.change_rate:+.2f}%" if has_price else "-",
            "거래량": f"{quote.volume:,}주" if has_price else "-",
            "거래대금": f"{quote.trade_value:,.0f}원" if quote.trade_value else "-",
            "시가": f"{quote.open_price:,.0f}원" if quote.open_price else "-",
            "고가": f"{quote.high_price:,.0f}원" if quote.high_price else "-",
            "저가": f"{quote.low_price:,.0f}원" if quote.low_price else "-",
            "매도호가": f"{quote.ask_price:,.0f}원" if quote.ask_price else "-",
            "매수호가": f"{quote.bid_price:,.0f}원" if quote.bid_price else "-",
            "체결시간": quote.timestamp or "-",
        }
        for key, value in values.items():
            self.watchlist_detail_vars[key].set(value)

    def _clear_watchlist_details(self) -> None:
        for variable in self.watchlist_detail_vars.values():
            variable.set("-")

    def _update_watchlist_live_row(self) -> None:
        table = self._watchlist_table
        quote = self.service.real_time_quote
        if table is None or quote is None or not table.winfo_exists() or not table.exists(quote.symbol):
            return
        watch_quote = self._watchlist_quote(quote.symbol)
        if watch_quote is None:
            return
        table.item(
            quote.symbol,
            values=self._watchlist_values(watch_quote),
            tags=(self._watchlist_tag(watch_quote),),
        )
        if self._selected_watchlist_symbol() == quote.symbol:
            self._show_watchlist_details(watch_quote)

    @staticmethod
    def _watchlist_values(quote: WatchlistQuote) -> tuple:
        has_price = quote.current_price > 0
        return (
            quote.market,
            quote.symbol,
            quote.name or "미조회",
            f"{quote.current_price:,.0f}" if has_price else "-",
            TraderApp._format_watchlist_change(quote.change) if has_price else "-",
            f"{quote.change_rate:+.2f}%" if has_price else "-",
            f"{quote.volume:,}" if has_price else "-",
        )

    @staticmethod
    def _format_watchlist_change(value: float) -> str:
        return f"{value:+,.0f}"

    @staticmethod
    def _watchlist_tag(quote: WatchlistQuote) -> str:
        if quote.change_rate > 0:
            return "up"
        if quote.change_rate < 0:
            return "down"
        return "flat"

    def _set_symbol(self) -> None:
        digits = "".join(character for character in self.symbol_var.get() if character.isdigit())
        if len(digits) != 6 or digits == "000000":
            self.symbol_name_var.set("")
            self._clear_all_price_triggers()
            self._load_trading_baseline("000000")
            self.current_price_display_var.set("미조회")
            messagebox.showwarning("종목번호 확인", "000000이 아닌 6자리 종목번호를 입력해 주세요.")
            return

        normalized = normalize_symbol(digits)
        previous_symbol = self.service.symbol
        if normalized != previous_symbol:
            if self.service.running:
                self.service.stop()
            self._clear_real_order_authorization(
                "종목 변경으로 실거래 세션 승인을 해제했습니다."
            )
        self.symbol_var.set(normalized)
        self._load_trading_baseline(normalized)
        self.service.configure(normalized, self._operating_capital(), self._settings())
        name = self.service.lookup_symbol_name(normalized)
        self.symbol_name_var.set(name or "조회 실패")
        if normalized != previous_symbol:
            self._clear_all_price_triggers()
            self.current_price_display_var.set("미조회")
        self.service.storage.log(
            "INFO" if name else "WARN",
            "종목",
            f"종목 세팅: {normalized} {name or '종목명 조회 실패'}",
        )
        self._refresh()

    def _on_symbol_profile_selected(self, _event=None) -> None:
        try:
            index = int(self.symbol_profile_var.get().replace("설정", "").strip()) - 1
        except ValueError:
            return
        if not 0 <= index < len(self._strategy_profiles):
            return
        profile = self._strategy_profiles[index]
        self._active_strategy_profile = index
        symbol = str(profile.get("symbol", "")).strip()
        name = str(profile.get("symbol_name", "")).strip()
        if symbol:
            self.symbol_var.set(symbol)
            self.symbol_name_var.set(name)
            self._load_trading_baseline(symbol)
        else:
            self.symbol_var.set("000000")
            self.symbol_name_var.set("")
        self.dmi_period_var.set(str(profile.get("dmi_period", 14)))
        if self._strategy_settings_panel is not None:
            self._strategy_settings_panel.select_profile(index)
        self._save_strategy_profiles()

    def _schedule_account_poll(self) -> None:
        if self._account_after_id is None:
            self._account_after_id = self.after(1000, self._poll_account_connection)

    def _poll_account_connection(self) -> None:
        self._account_after_id = None
        self._account_poll_count += 1
        account_info = self.service.refresh_account_connection()
        if account_info.accounts:
            if self._selected_account_full not in account_info.accounts:
                self._selected_account_full = account_info.accounts[0]
            self._set_account_display(self._selected_account_full)
        if account_info.connected:
            if self._selected_symbol_ready():
                self.service.request_current_price(self.symbol_var.get())
                self.service.request_chart_candles(3, self.symbol_var.get())
                self.service.register_real_time_price(self.symbol_var.get())
        self._refresh()
        login_failed = self.service.kiwoom_api.last_login_error not in (None, 0)
        identity_rejected = bool(account_info.user_id and not account_info.connected)
        if account_info.connected or login_failed or identity_rejected or self._account_poll_count >= 120:
            self._set_login_buttons_state("normal")
            if self._account_connection_confirmed(account_info):
                self._show_account_info_window()
            return
        self._schedule_account_poll()

    def _fail_sell(self) -> None:
        broker = self.service.broker
        if hasattr(broker, "fail_next_sell"):
            broker.fail_next_sell = True
        self.service.storage.log("WARN", "모의", "다음 매도 주문을 1회 실패 처리합니다.")
        self._refresh()

    def _run_tick(self) -> None:
        current_price = self._selected_current_price()
        if current_price <= 0:
            self.service.last_api_message = "키움 실제 현재가를 불러온 뒤 자동운용을 시작해 주세요."
            self._refresh()
            return
        self.service.step(current_price)
        self._refresh()

    def _request_current_price(self) -> None:
        if not self._require_live_connection():
            return
        if not self._selected_symbol_ready():
            messagebox.showwarning("종목 세팅 필요", "6자리 종목번호를 입력하고 '종목 세팅'을 먼저 눌러 주세요.")
            return
        self.service.configure(self.symbol_var.get(), self._operating_capital(), self._settings())
        self.service.request_current_price(self.symbol_var.get())
        self._refresh()

    def _request_three_minute(self) -> None:
        if not self._require_live_connection():
            return
        self.service.configure(self.symbol_var.get(), self._operating_capital(), self._settings())
        self.chart_timeframe_var.set("3m")
        self.service.request_chart_candles(3, self.symbol_var.get())
        self._refresh()
        self.main_notebook.select(self.dmi_chart_tab)

    def _on_chart_timeframe_changed(self) -> None:
        if not self._require_live_connection():
            self.chart_timeframe_var.set(self.service.chart_timeframe)
            return
        self._load_selected_chart()
        self._refresh()
        self.main_notebook.select(self.dmi_chart_tab)

    def _reload_chart_timeframe(self) -> None:
        if not self._require_live_connection():
            return
        self._load_selected_chart()
        self._refresh()

    def _load_selected_chart(self) -> list[Candle]:
        self.service.configure(self.symbol_var.get(), self._operating_capital(), self._settings())
        timeframe = self.chart_timeframe_var.get()
        if timeframe.endswith("s"):
            if self.service.real_time_symbol != normalize_symbol(self.symbol_var.get()):
                self.service.register_real_time_price(self.symbol_var.get())
            return self.service.select_realtime_chart(int(timeframe[:-1]))
        return self.service.request_chart_candles(int(timeframe[:-1]), self.symbol_var.get())

    def _change_chart_zoom(self, delta: int) -> None:
        self._chart_visible_count = max(40, min(200, self._chart_visible_count + delta))
        self.chart_visible_count_var.set(f"{self._chart_visible_count}봉")
        self._draw_main_dmi_chart()
        self._draw_popup_chart()

    def _request_balance(self) -> None:
        if not self._require_live_connection():
            return
        if self.service.account_info.connection_method != "REST API":
            if not self.account_password_var.get().strip():
                messagebox.showwarning(
                    "계좌 비밀번호 필요",
                    "계좌번호 옆에 숫자 4~8자리 비밀번호를 입력하고 "
                    "'비밀번호 세팅'을 눌러 주세요.",
                )
                self.account_password_entry.focus_set()
                return
            self._set_account_password()
            return

        balance = self.service.request_balance(self._account_for_api())
        self._refresh()
        if balance is not None:
            self._show_account_info_window(refresh=True)

    def _set_account_password(self) -> None:
        if not self._require_live_connection():
            self._clear_account_password_session()
            return
        if self.service.account_info.connection_method == "REST API":
            self._clear_account_password_session(status="REST 불필요")
            self._request_balance()
            return

        account = clean_account_number(self._account_for_api())
        if not account:
            self._clear_account_password_session(status="계좌 대기")
            messagebox.showwarning(
                "계좌번호 확인",
                "키움 로그인 후 계좌번호가 표시되면 비밀번호를 입력해 주세요.",
            )
            return

        password = self.account_password_var.get().strip()
        if not is_valid_account_password(password):
            self._clear_account_password_session(status="미확인", clear_entry=False)
            messagebox.showwarning(
                "계좌 비밀번호 확인",
                "계좌 비밀번호는 숫자 4~8자리로 입력해 주세요.",
            )
            self.account_password_entry.focus_set()
            return

        self._clear_account_password_session(status="확인 중", clear_entry=False)
        self.account_password_entry.configure(state="disabled")
        self.account_password_button.configure(state="disabled")
        self._update_connection_badge(False)
        self.status_text.set("키움 계좌 비밀번호와 잔고 접근 권한을 확인하고 있습니다.")
        self.update_idletasks()
        balance = None
        try:
            balance = self.service.request_balance(account, password)
            if balance is not None:
                self._session_password_account = account
                self._account_access_verified = True
        finally:
            password = ""

        if balance is None:
            self._clear_account_password_session(status="확인 실패")
        else:
            self.account_password_status_var.set("확인됨")
        self._refresh()
        if balance is not None:
            self._show_account_info_window(refresh=True)
        else:
            messagebox.showwarning("계좌 연결 실패", self.service.last_api_message)

    def _register_real_time(self) -> None:
        if not self._require_live_connection():
            return
        self.service.configure(self.symbol_var.get(), self._operating_capital(), self._settings())
        self.service.register_real_time_price(self.symbol_var.get())
        self._refresh()

    def _unregister_real_time(self) -> None:
        if not self._require_live_connection():
            return
        self.service.unregister_real_time()
        self._refresh()

    def _evaluate_market_strategy(self) -> None:
        if not self._require_live_connection():
            return
        self.service.configure(self.symbol_var.get(), self._operating_capital(), self._settings())
        self.service.evaluate_strategy_with_market_data(self.symbol_var.get())
        self._refresh()
        self.main_notebook.select(self.dmi_chart_tab)

    def _show_candle_chart(self) -> None:
        if not self._require_live_connection():
            return
        candles = self._load_selected_chart()
        self._refresh()
        if not candles:
            if self.chart_timeframe_var.get().endswith("s"):
                messagebox.showwarning(
                    "초봉 데이터 대기",
                    "키움 ka10079 1틱 이력과 0B 실시간 체결을 아직 받지 못했습니다.\n"
                    "장중 새 체결이 발생하면 초봉이 자동으로 이어집니다.",
                )
            else:
                messagebox.showwarning("차트 데이터 없음", "키움에서 선택한 주기의 차트 데이터를 받지 못했습니다.")
            return

        self._close_candle_chart()
        window = tk.Toplevel(self)
        self._candle_chart_window = window
        label = timeframe_label(self.service.chart_timeframe)
        window.title(f"키움 {label}봉 차트 - {self.service.symbol} {self.service.symbol_name}")
        window.geometry("1040x680")
        window.minsize(760, 520)
        window.transient(self)
        window.protocol("WM_DELETE_WINDOW", self._close_candle_chart)

        body = ttk.Frame(window, padding=12)
        body.pack(fill="both", expand=True)
        ttk.Label(
            body,
            text=(
                f"{self.service.symbol} {self.service.symbol_name} | 키움 {label}봉 | "
                f"DMI({self.service.strategy.settings.dmi_period}) | 자동매매 기준 3분봉"
            ),
            font=("Malgun Gothic", 13, "bold"),
        ).pack(anchor="w", pady=(0, 8))
        canvas = tk.Canvas(
            body,
            background="#ffffff",
            highlightthickness=1,
            highlightbackground="#c8c8c8",
        )
        canvas.pack(fill="both", expand=True)
        self._candle_chart_canvas = canvas
        canvas.bind("<Configure>", lambda _event: self._draw_popup_chart())
        canvas.bind("<Motion>", lambda event: self._on_chart_motion(canvas, event))
        canvas.bind("<Leave>", lambda _event: canvas.delete("crosshair"))
        window.after_idle(self._draw_popup_chart)

    def _close_candle_chart(self) -> None:
        if self._candle_chart_window is not None and self._candle_chart_window.winfo_exists():
            self._candle_chart_window.destroy()
        self._candle_chart_window = None
        self._candle_chart_canvas = None

    def _draw_main_dmi_chart(self) -> None:
        candles = self._chronological_candles(self.service.chart_candles_for_display())
        self._draw_candle_chart(self.main_chart_canvas, candles)

    def _draw_popup_chart(self) -> None:
        if self._candle_chart_canvas is None or not self._candle_chart_canvas.winfo_exists():
            return
        candles = self._chronological_candles(self.service.chart_candles_for_display())
        self._draw_candle_chart(self._candle_chart_canvas, candles)

    @staticmethod
    def _chronological_candles(candles: list[Candle]) -> list[Candle]:
        def timestamp_key(candle: Candle) -> str:
            return "".join(character for character in candle.timestamp if character.isdigit())

        if not candles or not all(timestamp_key(candle) for candle in candles):
            return list(candles)
        return sorted(candles, key=timestamp_key)

    def _draw_candle_chart(self, canvas: tk.Canvas, candles: list[Candle]) -> None:
        canvas.delete("all")
        self._chart_render_state.pop(canvas, None)
        if not candles:
            width = max(1, canvas.winfo_width())
            height = max(1, canvas.winfo_height())
            empty_text = (
                "초봉 데이터 대기\nka10079 1틱 이력 또는 장중 0B 체결 확인"
                if self.service.chart_timeframe.endswith("s")
                else "차트 데이터 대기"
            )
            canvas.create_text(
                width / 2,
                height / 2,
                text=empty_text,
                fill="#777777",
                font=("Malgun Gothic", 12),
            )
            return

        width = max(600, canvas.winfo_width())
        height = max(220, canvas.winfo_height())
        left_pad, right_pad, top_pad, bottom_pad = 18, 82, 28, 38
        plot_width = max(1, width - left_pad - right_pad)
        available_height = max(150, height - top_pad - bottom_pad)
        show_dmi = self.show_dmi_chart_var.get()
        indicator_height = max(50, int(available_height * 0.28)) if show_dmi else 0
        pane_gap = (18 if available_height < 220 else 30) if show_dmi else 0
        price_height = max(82, available_height - indicator_height - pane_gap)
        price_bottom = top_pad + price_height
        dmi_top = price_bottom + pane_gap
        dmi_bottom = dmi_top + indicator_height

        display_start = max(0, len(candles) - self._chart_visible_count)
        displayed = candles[display_start:]
        dmi_series = self.service.strategy.calculate_dmi_series(candles)
        dmi_by_index = {
            point.index - display_start: point
            for point in dmi_series
            if point.index >= display_start
        }
        lowest = min(
            min(candle.low, candle.open or candle.close, candle.close) for candle in displayed
        )
        highest = max(
            max(candle.high, candle.open or candle.close, candle.close) for candle in displayed
        )
        monitor_chart = canvas is getattr(self, "monitor_chart_canvas", None)
        daily_levels = self.monitor_daily_ma_values if monitor_chart else {}
        if daily_levels:
            lowest = min(lowest, *daily_levels.values())
            highest = max(highest, *daily_levels.values())
        price_span = max(1.0, highest - lowest)

        def price_y(price: float) -> float:
            return top_pad + ((highest - price) / price_span) * price_height

        def dmi_y(value: float) -> float:
            bounded = max(0.0, min(100.0, value))
            return dmi_top + ((100.0 - bounded) / 100.0) * indicator_height

        step = plot_width / max(1, len(displayed))
        if self.show_pattern_var.get():
            pattern_bottom = dmi_bottom if show_dmi else price_bottom
            for index, point in dmi_by_index.items():
                if index < 0 or index >= len(displayed) or point.pattern_state == "NONE":
                    continue
                fill = "#fde4e9" if point.pattern_state == "BULLISH" else "#e3f2fb"
                x0 = left_pad + step * index
                x1 = left_pad + step * (index + 1)
                canvas.create_rectangle(x0, top_pad, x1, pattern_bottom, fill=fill, outline="")

        for level_index in range(5):
            ratio = level_index / 4
            y = top_pad + ratio * price_height
            price = highest - ratio * price_span
            canvas.create_line(
                left_pad,
                y,
                left_pad + plot_width,
                y,
                fill="#d5dce1",
                dash=(2, 3),
            )
            canvas.create_text(
                left_pad + plot_width + 8,
                y,
                text=f"{price:,.0f}",
                anchor="w",
                fill="#3f4a52",
                font=("Malgun Gothic", 8),
            )

        label_indexes = sorted(
            {
                round(index * (len(displayed) - 1) / min(5, max(1, len(displayed) - 1)))
                for index in range(min(5, max(1, len(displayed) - 1)) + 1)
            }
        )
        chart_bottom = dmi_bottom if show_dmi else price_bottom
        for index in label_indexes:
            x = left_pad + step * (index + 0.5)
            canvas.create_line(x, top_pad, x, chart_bottom, fill="#e1e5e8", dash=(2, 3))

        def draw_price_line(values: list[float | None], color: str, width_value: int = 2) -> None:
            coordinates: list[float] = []
            for index, value in enumerate(values[display_start:]):
                if value is None:
                    if len(coordinates) >= 4:
                        canvas.create_line(*coordinates, fill=color, width=width_value, smooth=True)
                    coordinates = []
                    continue
                x = left_pad + step * (index + 0.5)
                coordinates.extend((x, price_y(value)))
            if len(coordinates) >= 4:
                canvas.create_line(*coordinates, fill=color, width=width_value, smooth=True)

        body_width = max(2.0, min(10.0, step * 0.62))
        for index, candle in enumerate(displayed):
            x = left_pad + step * (index + 0.5)
            open_price = candle.open or candle.close
            color = "#d64545" if candle.close >= open_price else "#2f62bd"
            canvas.create_line(x, price_y(candle.high), x, price_y(candle.low), fill=color, width=1)
            open_y = price_y(open_price)
            close_y = price_y(candle.close)
            top = min(open_y, close_y)
            bottom = max(open_y, close_y)
            if bottom - top < 1:
                bottom = top + 1
            canvas.create_rectangle(
                x - body_width / 2,
                top,
                x + body_width / 2,
                bottom,
                fill=color,
                outline=color,
            )

        short_ma, long_ma = self.monitor_chart_ma_periods if monitor_chart else (5, 20)
        if self.show_ma5_var.get():
            draw_price_line(moving_average(candles, short_ma), "#d92787")
        if self.show_ma20_var.get():
            draw_price_line(moving_average(candles, long_ma), "#3459c7")
        for index, (period, value) in enumerate(sorted(daily_levels.items())):
            y = price_y(value)
            color = "#087a55" if index == 0 else "#b45a13"
            canvas.create_line(left_pad, y, left_pad + plot_width, y, fill=color, dash=(4, 3))
            canvas.create_text(left_pad + 6, y - 5, text=f"{period}일 {value:,.0f}", anchor="sw", fill=color)

        canvas.create_line(left_pad, price_bottom, left_pad + plot_width, price_bottom, fill="#6f7880")
        canvas.create_line(
            left_pad + plot_width,
            top_pad,
            left_pad + plot_width,
            chart_bottom,
            fill="#6f7880",
        )

        previous_point = None
        for index in sorted(dmi_by_index):
            point = dmi_by_index[index]
            if index < 0 or index >= len(displayed):
                continue
            if previous_point is not None:
                candle = displayed[index]
                x = left_pad + step * (index + 0.5)
                if previous_point.pattern_state == "BEARISH" and point.pattern_state == "BULLISH":
                    marker_y = min(price_bottom - 10, price_y(candle.low) + 13)
                    canvas.create_text(x, marker_y, text="▲ 매수", fill="#b51f63", font=("Malgun Gothic", 8, "bold"))
                elif previous_point.pattern_state == "BULLISH" and point.pattern_state == "BEARISH":
                    marker_y = max(top_pad + 10, price_y(candle.high) - 13)
                    canvas.create_text(x, marker_y, text="▼ 매도", fill="#1769a7", font=("Malgun Gothic", 8, "bold"))
            previous_point = point

        latest = displayed[-1]
        latest_y = price_y(latest.close)
        canvas.create_line(
            left_pad,
            latest_y,
            left_pad + plot_width,
            latest_y,
            fill="#555555",
            dash=(4, 3),
        )
        canvas.create_text(
            left_pad + plot_width + 8,
            latest_y,
            text=f"{latest.close:,.0f}",
            anchor="w",
            fill="#20262b",
            font=("Malgun Gothic", 8, "bold"),
        )

        if show_dmi:
            canvas.create_line(left_pad, dmi_top, left_pad + plot_width, dmi_top, fill="#6f7880")
            canvas.create_line(left_pad, dmi_bottom, left_pad + plot_width, dmi_bottom, fill="#6f7880")
            for level in (0, 25, 50, 75, 100):
                y = dmi_y(float(level))
                canvas.create_line(left_pad, y, left_pad + plot_width, y, fill="#d5dce1", dash=(2, 3))
                canvas.create_text(
                    left_pad + plot_width + 8,
                    y,
                    text=str(level),
                    anchor="w",
                    fill="#555555",
                    font=("Malgun Gothic", 8),
                )

            def draw_dmi_line(attribute: str, color: str, width_value: int = 2) -> None:
                coordinates: list[float] = []
                for index in sorted(dmi_by_index):
                    point = dmi_by_index[index]
                    value = getattr(point, attribute)
                    if value is None or index < 0 or index >= len(displayed):
                        if len(coordinates) >= 4:
                            canvas.create_line(*coordinates, fill=color, width=width_value, smooth=True)
                        coordinates = []
                        continue
                    x = left_pad + step * (index + 0.5)
                    coordinates.extend((x, dmi_y(float(value))))
                if len(coordinates) >= 4:
                    canvas.create_line(*coordinates, fill=color, width=width_value, smooth=True)

            draw_dmi_line("plus_di", "#d92787")
            draw_dmi_line("minus_di", "#1686b8")
            draw_dmi_line("adx", "#555555", 1)
            canvas.create_text(
                left_pad,
                dmi_top - 18,
                text="+DI  -DI  ADX",
                anchor="w",
                fill="#555555",
                font=("Malgun Gothic", 8, "bold"),
            )

        for index in label_indexes:
            timestamp = displayed[index].timestamp
            label = self._format_chart_timestamp(timestamp, compact=True)
            x = left_pad + step * (index + 0.5)
            canvas.create_text(
                x,
                chart_bottom + 14,
                text=label or f"{index + 1}",
                anchor="n",
                fill="#555555",
                font=("Malgun Gothic", 8),
            )

        self._chart_render_state[canvas] = {
            "displayed": displayed,
            "dmi_by_index": dmi_by_index,
            "left": left_pad,
            "right": left_pad + plot_width,
            "top": top_pad,
            "bottom": chart_bottom,
            "price_bottom": price_bottom,
            "step": step,
        }

    def _on_chart_motion(self, canvas: tk.Canvas, event: tk.Event) -> None:
        canvas.delete("crosshair")
        state = self._chart_render_state.get(canvas)
        if not state or event.x < state["left"] or event.x > state["right"]:
            return
        if event.y < state["top"] or event.y > state["bottom"]:
            return

        displayed = state["displayed"]
        index = int((event.x - state["left"]) / state["step"])
        index = max(0, min(len(displayed) - 1, index))
        candle = displayed[index]
        x = state["left"] + state["step"] * (index + 0.5)
        canvas.create_line(
            x,
            state["top"],
            x,
            state["bottom"],
            fill="#59666f",
            dash=(3, 3),
            tags="crosshair",
        )
        if event.y <= state["price_bottom"]:
            canvas.create_line(
                state["left"],
                event.y,
                state["right"],
                event.y,
                fill="#59666f",
                dash=(3, 3),
                tags="crosshair",
            )

        point = state["dmi_by_index"].get(index)
        dmi_text = ""
        if point is not None:
            adx = "-" if point.adx is None else f"{point.adx:.2f}"
            dmi_text = f"\n+DI {point.plus_di:.2f}  -DI {point.minus_di:.2f}  ADX {adx}"
        tooltip = (
            f"{self._format_chart_timestamp(candle.timestamp)}\n"
            f"시가 {candle.open or candle.close:,.0f}  고가 {candle.high:,.0f}\n"
            f"저가 {candle.low:,.0f}  종가 {candle.close:,.0f}\n"
            f"거래량 {candle.volume:,}{dmi_text}"
        )
        tooltip_x = x + 12 if x < state["right"] - 235 else x - 225
        tooltip_y = state["top"] + 10
        text_id = canvas.create_text(
            tooltip_x,
            tooltip_y,
            text=tooltip,
            anchor="nw",
            justify="left",
            fill="#20262b",
            font=("Malgun Gothic", 9),
            tags="crosshair",
        )
        bounds = canvas.bbox(text_id)
        if bounds:
            background = canvas.create_rectangle(
                bounds[0] - 6,
                bounds[1] - 5,
                bounds[2] + 6,
                bounds[3] + 5,
                fill="#f5f6f7",
                outline="#59666f",
                tags="crosshair",
            )
            canvas.tag_lower(background, text_id)

    @staticmethod
    def _format_chart_timestamp(timestamp: str, compact: bool = False) -> str:
        digits = "".join(character for character in str(timestamp) if character.isdigit())
        if len(digits) >= 14:
            if compact:
                return f"{digits[8:10]}:{digits[10:12]}:{digits[12:14]}"
            return (
                f"{digits[:4]}-{digits[4:6]}-{digits[6:8]} "
                f"{digits[8:10]}:{digits[10:12]}:{digits[12:14]}"
            )
        if len(digits) >= 6:
            return f"{digits[-6:-4]}:{digits[-4:-2]}:{digits[-2:]}"
        return str(timestamp)

    def _send_order(self, side: str) -> None:
        if not self._require_live_connection():
            return
        allow_real = self._real_order_session_ready()
        if not self._trading_ready():
            messagebox.showwarning("주문 준비 필요", self.trade_ready_var.get())
            return
        if allow_real and not self._regular_market_open():
            messagebox.showwarning(
                "정규장 장중 확인 필요",
                "키움 장시작시간(0s) 또는 주식체결(0B)에서 정규장 장중을 "
                "확인한 뒤 실거래 주문할 수 있습니다.",
            )
            return
        if allow_real and not self._confirm_real_order("시장가 주문"):
            return
        self.service.configure(self.symbol_var.get(), self._operating_capital(), self._settings())
        self.service.send_kiwoom_order(
            account=self._account_for_api(),
            side=side,
            quantity=self._order_quantity(),
            allow_real_order=allow_real,
            account_password=self._account_password_for_order(),
        )
        self._handle_order_account_verification()
        self._refresh()

    def _evaluate_and_send_order(self, auto: bool = False) -> None:
        if not self._ensure_live_connection():
            if not auto:
                messagebox.showwarning("키움 API 연결 필요", self.service.account_info.message)
            self._refresh()
            return
        if not self._trading_ready():
            if not auto:
                messagebox.showwarning("주문 준비 필요", self.trade_ready_var.get())
            return
        allow_real = self._real_order_session_ready()
        if allow_real and not self._regular_market_open():
            if not auto:
                messagebox.showwarning(
                    "정규장 장중 확인 필요",
                    "키움 장시작시간(0s) 또는 주식체결(0B)에서 정규장 장중을 "
                    "확인한 뒤 실거래 주문할 수 있습니다.",
                )
            return
        if allow_real and not auto and not self._confirm_real_order("전략 판단 후 주문"):
            return
        self.service.configure(self.symbol_var.get(), self._operating_capital(), self._settings())
        self.service.evaluate_and_send_order_with_market_data(
            account=self._account_for_api(),
            quantity=self._order_quantity(),
            allow_real_order=allow_real,
            account_password=self._account_password_for_order(),
            auto=auto,
        )
        self._handle_order_account_verification()
        self._refresh()

    def _confirm_real_order(self, title: str) -> bool:
        return messagebox.askyesno(
            "실거래 주문 최종 확인",
            f"{title}을 실행하려고 합니다.\n"
            f"종목 {self.symbol_var.get()} / 주문수량 {self._order_quantity()}주\n"
            "실거래 세션 승인이 켜져 있어 실제 시장가 주문이 전송될 수 있습니다.\n"
            "계좌, 종목, 수량을 다시 확인했습니다. 계속하시겠습니까?",
        )

    def _refresh(self) -> None:
        snapshot = self.service.snapshot()
        self._update_current_price_display()
        if self._process_one_shot_price_triggers():
            snapshot = self.service.snapshot()
            self._update_current_price_display()
        account = snapshot.account_info
        connection_method = account.connection_method or "OpenAPI+"
        if not account.connected:
            self._account_access_verified = False
        self._sync_account_password_controls(account)
        self._update_connection_badge(self._account_connection_confirmed(account), connection_method)
        real_order_state = (
            "normal"
            if account.connected
            and account.server_type == "실거래"
            and self._account_connection_confirmed(account)
            else "disabled"
        )
        if real_order_state == "disabled" and self.allow_real_order_var.get():
            self._clear_real_order_authorization()
        self.allow_real_order_checkbutton.configure(state=real_order_state)
        self.market_session_var.set(
            "장 상태: "
            f"{_market_session_text(snapshot.market_session_status, snapshot.regular_market_open, snapshot.real_time_registered)}"
        )
        if snapshot.started_at is not None:
            started_label = snapshot.started_at.strftime("%Y-%m-%d %H:%M:%S")
            running_label = "운용 중" if snapshot.running else "최근 시작"
            self.auto_started_at_var.set(f"자동운용 시작 시각: {started_label} · {running_label}")
        self._update_auto_trade_capability(snapshot)
        self._update_dmi_display(snapshot.dmi)
        self.status_text.set(self._format_main_status(snapshot))
        if snapshot.symbol_name and self.symbol_name_var.get() != snapshot.symbol_name:
            self.symbol_name_var.set(snapshot.symbol_name)
        self.account_summary_var.set(self._format_account_summary(snapshot))
        self.trade_ready_var.set(self._format_trade_ready(snapshot))
        if self.chart_timeframe_var.get() != snapshot.chart_timeframe:
            self.chart_timeframe_var.set(snapshot.chart_timeframe)
        chart_label = timeframe_label(snapshot.chart_timeframe)
        self.chart_caption_var.set(
            f"{snapshot.symbol} {snapshot.symbol_name} | {chart_label}봉 {len(snapshot.chart_candles)}개 | "
            f"{snapshot.chart_source} | DMI({self.service.strategy.settings.dmi_period}) | "
            "자동매매 기준 3분봉"
        )
        self._update_trade_buttons()
        holdings = list(snapshot.balance_summary.holdings) if snapshot.balance_summary else []
        self._replace_rows(self.holdings, self._format_holdings(holdings))
        self._replace_rows(self.orders, self._format_orders(snapshot.orders))
        self._replace_rows(self.logs, self._format_logs(snapshot.logs))
        self._replace_trade_history_rows(self._format_trade_history(snapshot.trade_history))
        self._refresh_dashboard()
        if self.service.storage.trade_history_file_error:
            self.trade_history_file_var.set(
                f"CSV 로그 오류: {self.service.storage.trade_history_file_error}"
            )
        else:
            self.trade_history_file_var.set(
                f"CSV 로그: {self.service.storage.trade_history_path}"
            )
        if self._watchlist_window is not None and self._watchlist_window.winfo_exists():
            self._render_watchlist_rows()
        self.after_idle(self._draw_main_dmi_chart)
        self._schedule_auto_tick()
        self._schedule_realtime_price_refresh()
        self._schedule_chart_refresh()

    def _update_dmi_display(self, dmi: DmiPoint | None) -> None:
        if dmi is None:
            self.dmi_state_var.set("계산 전")
            self.dmi_plus_var.set("-")
            self.dmi_minus_var.set("-")
            self.adx_var.set("-")
            self.dmi_state_badge.configure(bg="#777777", fg="white")
            return
        self.dmi_plus_var.set(f"{dmi.plus_di:.2f}")
        self.dmi_minus_var.set(f"{dmi.minus_di:.2f}")
        self.adx_var.set("계산 중" if dmi.adx is None else f"{dmi.adx:.2f}")
        if dmi.pattern_state == "BULLISH":
            self.dmi_state_var.set("강세")
            self.dmi_state_badge.configure(bg="#d84f88", fg="white")
        elif dmi.pattern_state == "BEARISH":
            self.dmi_state_var.set("약세")
            self.dmi_state_badge.configure(bg="#3a84c6", fg="white")
        else:
            self.dmi_state_var.set("중립")
            self.dmi_state_badge.configure(bg="#777777", fg="white")

    def _update_auto_trade_capability(self, snapshot) -> None:
        real_account = snapshot.account_info.server_type == "실거래"
        authorization_ready = not real_account or self._real_order_session_ready()
        automation_configured = bool(
            self.kiwoom_auto_order_var.get()
            or self.price_triggers.get("BUY")
            or self.price_triggers.get("SELL")
        )
        ready, missing = _automatic_trade_readiness(
            account_ready=self._account_connection_confirmed(snapshot.account_info),
            symbol_ready=self._selected_symbol_ready(),
            quantity_ready=self._order_quantity_valid(),
            baseline_ready=self._selected_trading_baseline() is not None,
            authorization_ready=authorization_ready,
            automation_configured=automation_configured,
        )
        if ready:
            self.auto_trade_capability_var.set("자동매매 가능 ON")
            self.auto_trade_capability_badge.configure(bg="#16833a", fg="white")
            self.auto_trade_detail_var.set("준비 완료 · 장 운영 시간과 무관한 준비 상태")
            return
        self.auto_trade_capability_var.set("자동매매 OFF")
        self.auto_trade_capability_badge.configure(bg="#b3261e", fg="white")
        self.auto_trade_detail_var.set(f"준비 필요: {', '.join(missing)}")

    @staticmethod
    def _format_main_status(snapshot) -> str:
        account = snapshot.account_info
        connection_method = account.connection_method or "OpenAPI+"
        account_label = f"{connection_method} 연결됨" if account.connected else "미연결"
        if account.connected and account.server_type:
            account_label = f"{account_label}({account.server_type})"
        decision_key = snapshot.decision.action if snapshot.decision else "NONE"
        decision = ACTION_LABELS.get(decision_key, decision_key)
        dmi = ""
        if snapshot.dmi is not None:
            adx = "-" if snapshot.dmi.adx is None else f"{snapshot.dmi.adx:.2f}"
            dmi = f" +DI {snapshot.dmi.plus_di:.2f} -DI {snapshot.dmi.minus_di:.2f} ADX {adx}"
        parts = [
            f"키움 계좌 {account_label}",
            f"운용 {'중' if snapshot.running else '중지'}",
            f"종목 {snapshot.symbol} {snapshot.symbol_name}".strip(),
            f"패턴 {PATTERN_VALUE_TO_LABEL.get(snapshot.pattern, snapshot.pattern)}",
            f"현재가 {snapshot.price:,.0f}",
            f"보유 {snapshot.quantity}주",
            f"평균 {snapshot.average_price:,.0f}",
            f"판단 {decision}{dmi}",
        ]
        quote = snapshot.real_time_quote or snapshot.market_quote
        if quote:
            parts.append(f"시세 {quote.symbol} {quote.current_price:,.0f}")
        if snapshot.balance_summary:
            parts.append(
                f"잔고 {len(snapshot.balance_summary.holdings)}종목 "
                f"평가 {snapshot.balance_summary.total_evaluation:,.0f}"
            )
        if account.server_type == "실거래":
            parts.append(
                "장 상태 "
                f"{_market_session_text(snapshot.market_session_status, snapshot.regular_market_open, snapshot.real_time_registered)}"
            )
        return " | ".join(parts)

    def _auto_tick(self) -> None:
        self._refresh_after_id = None
        if self.service.account_info.connected and not self._ensure_live_connection():
            self._refresh()
            return
        if self.service.running:
            if self.kiwoom_auto_order_var.get():
                profile_settings = self._active_pdf_profile_settings()
                pdf_mode = any(profile.get("pdf", {}).get("enabled") for profile in self._strategy_profiles[:3])
                ready = self._profile_trading_ready(profile_settings) if pdf_mode else self._trading_ready()
                if ready:
                    market_status = self.service.latest_market_session_status()
                    if self._real_trading_account():
                        market_code = market_status.operation_code if market_status else ""
                        market_source = market_status.source if market_status else ""
                        market_open = self._regular_market_open()
                        market_state = (market_code, market_source, market_open)
                        if market_state != self._last_auto_market_state:
                            self._last_auto_market_state = market_state
                            if market_open:
                                self.service.storage.log(
                                    "WARN",
                                    "자동주문",
                                    "키움 정규장 장중 실시간 신호를 확인해 실거래 자동운용을 시작합니다.",
                                )
                            else:
                                self.service.storage.log(
                                    "INFO",
                                    "자동주문",
                                    f"{_market_session_text(market_status, market_open, self.service.is_real_time_registered())} "
                                    "상태이므로 "
                                    "주문 없이 대기합니다.",
                                )
                        if not market_open:
                            self._refresh()
                            return
                    if pdf_mode:
                        now = monotonic()
                        if now - self._last_profile_scan_at >= 30:
                            self._last_profile_scan_at = now
                            self.service.execute_profile_orders(
                                settings_by_symbol=profile_settings,
                                account=self._account_for_api(),
                                account_password=self._account_password_for_order(),
                                allow_real_order=self._real_order_session_ready(),
                                regular_market_open=self._regular_market_open(),
                            )
                            self._handle_order_account_verification()
                            self._refresh_monitor()
                            self._refresh()
                    else:
                        self._evaluate_and_send_order(auto=True)
                else:
                    self.service.stop()
                    self.service.storage.log(
                        "ERROR",
                        "자동주문",
                        "키움 API 연결 또는 주문 준비 상태가 해제되어 자동운용을 중지했습니다.",
                    )
                    self._refresh()
            else:
                self._run_tick()
        else:
            self._refresh()

    def _schedule_auto_tick(self) -> None:
        if self._refresh_after_id is None:
            self._refresh_after_id = self.after(3000, self._auto_tick)

    def _schedule_realtime_price_refresh(self) -> None:
        if self._price_refresh_after_id is None:
            self._price_refresh_after_id = self.after(
                REALTIME_PRICE_REFRESH_MS,
                self._realtime_price_tick,
            )

    def _realtime_price_tick(self) -> None:
        self._price_refresh_after_id = None
        if (self.service.running and self.kiwoom_auto_order_var.get()
                and self.service.profile_real_time_symbols):
            settings = self._active_pdf_profile_settings()
            if self._profile_trading_ready(settings):
                submitted = self.service.execute_profile_tick_orders(
                    settings_by_symbol=settings,
                    account=self._account_for_api(),
                    account_password=self._account_password_for_order(),
                    allow_real_order=self._real_order_session_ready(),
                    regular_market_open=self._regular_market_open(),
                )
                if submitted:
                    self._handle_order_account_verification()
                    self._refresh_monitor()
                    self._refresh()
                elif (self.monitor_window is not None and self.monitor_window.winfo_viewable()
                      and monotonic() - self._last_monitor_tick_refresh >= 1.0):
                    self._last_monitor_tick_refresh = monotonic()
                    if self.monitor_chart_symbol:
                        self._update_monitor_indicators(self.monitor_chart_symbol)
                    self._refresh_monitor()
                if self._dashboard.winfo_ismapped() and submitted:
                    self._refresh_dashboard()
        if self.service.real_time_symbol:
            quote = self.service.refresh_real_time_quote()
            if quote is not None:
                display_key = (
                    quote.symbol,
                    quote.timestamp,
                    quote.current_price,
                    quote.volume,
                )
                if display_key != self._last_realtime_display_key:
                    self._last_realtime_display_key = display_key
                    self._update_current_price_display()
                    if self._process_one_shot_price_triggers():
                        self._refresh()
                    self._update_watchlist_live_row()
        self._schedule_realtime_price_refresh()

    def _schedule_chart_refresh(self) -> None:
        if self._chart_refresh_after_id is None:
            delay = 250 if self.service.chart_timeframe.endswith("s") else 1000
            self._chart_refresh_after_id = self.after(delay, self._chart_refresh_tick)

    def _chart_refresh_tick(self) -> None:
        self._chart_refresh_after_id = None
        if self.service.real_time_symbol:
            if self.service.chart_timeframe.endswith("s"):
                candles = self.service.chart_candles_for_display()
                label = timeframe_label(self.service.chart_timeframe)
                self.chart_caption_var.set(
                    f"{self.service.symbol} {self.service.symbol_name} | {label}봉 {len(candles)}개 | "
                    f"{self.service.chart_source} | DMI({self.service.strategy.settings.dmi_period}) | "
                    "자동매매 기준 3분봉"
                )
                self._draw_main_dmi_chart()
                self._draw_popup_chart()
        self._schedule_chart_refresh()

    def _replace_rows(self, table: ttk.Treeview, rows: list[tuple]) -> None:
        for item in table.get_children():
            table.delete(item)
        for row in rows:
            table.insert("", "end", values=row)

    def _replace_trade_history_rows(self, rows: list[tuple]) -> None:
        for item in self.trade_history.get_children():
            self.trade_history.delete(item)
        for row in rows:
            side = row[1]
            result = row[7]
            tag = "FAILED" if result == "실패" else ("BUY" if side == "매수" else "SELL")
            self.trade_history.insert("", "end", values=row, tags=(tag,))

    def _format_orders(self, rows: list[tuple]) -> list[tuple]:
        formatted = []
        for timestamp, symbol, side, quantity, price, success, message in rows:
            formatted.append(
                (
                    timestamp,
                    symbol,
                    SIDE_LABELS.get(side, side),
                    quantity,
                    f"{price:,.0f}",
                    "성공" if success else "실패",
                    message,
                )
            )
        return formatted

    def _format_trade_history(self, rows: list[tuple]) -> list[tuple]:
        formatted = []
        for (
            timestamp,
            side,
            symbol,
            symbol_name,
            quantity,
            price,
            total_amount,
            success,
            order_no,
            order_mode,
            message,
        ) in rows:
            formatted.append(
                (
                    str(timestamp).replace("T", " "),
                    SIDE_LABELS.get(side, side),
                    normalize_symbol(symbol),
                    symbol_name or "-",
                    f"{int(quantity):,}주",
                    f"{float(price):,.0f}원" if price else "-",
                    f"{float(total_amount):,.0f}원" if total_amount else "-",
                    "접수" if success else "실패",
                    order_no or "-",
                    order_mode or "-",
                    message,
                )
            )
        return formatted

    def _format_holdings(self, rows: list) -> list[tuple]:
        formatted = []
        for holding in rows:
            formatted.append(
                (
                    normalize_symbol(holding.symbol),
                    holding.name,
                    holding.quantity,
                    f"{holding.average_price:,.0f}",
                    f"{holding.current_price:,.0f}",
                    f"{holding.profit_loss:,.0f}",
                    f"{holding.profit_rate:.2f}%",
                )
            )
        return formatted

    def _format_logs(self, rows: list[tuple]) -> list[tuple]:
        formatted = []
        for timestamp, level, category, message in rows:
            formatted.append((timestamp, LEVEL_LABELS.get(level, level), category, message))
        return formatted

    def _format_account_summary(self, snapshot) -> str:
        selected = self._account_for_api() or self.account_var.get().strip()
        if not selected and snapshot.account_info.accounts:
            selected = snapshot.account_info.accounts[0]
        selected_label = mask_account_number(selected)
        if not snapshot.account_info.connected:
            return (
                f"계좌 창: 미연결 | 선택 계좌 {selected_label} | "
                "OpenAPI+ 로그인 또는 REST API 연결 후 계좌번호 앞4자리+뒤4자리와 잔고가 표시됩니다."
            )
        connection_method = snapshot.account_info.connection_method or "OpenAPI+"
        if not self._account_connection_confirmed(snapshot.account_info):
            return (
                f"계좌 창: {connection_method} 로그인 완료 / 계좌 미연결 | 선택 계좌 {selected_label} | "
                "'계좌잔고 불러오기'를 눌러 계좌 접근을 확인해 주세요."
            )
        if not snapshot.balance_summary:
            balance_help = (
                "'계좌잔고 불러오기'를 누르면 잔고가 표시됩니다."
                if connection_method == "REST API"
                else "계좌 비밀번호 입력 후 '비밀번호 세팅'을 누르면 잔고가 표시됩니다."
            )
            return (
                f"계좌 창: {connection_method} 연결됨({snapshot.account_info.server_type}) | "
                f"선택 계좌 {selected_label} | {balance_help}"
            )
        balance = snapshot.balance_summary
        return (
            f"계좌 창: {connection_method} 연결됨({snapshot.account_info.server_type}) | "
            f"선택 계좌 {mask_account_number(balance.account)} | "
            f"예수금 {balance.deposit:,.0f}원 | 주문가능 {balance.orderable_amount:,.0f}원 | "
            f"출금가능 {balance.withdrawable_amount:,.0f}원 | 보유 {len(balance.holdings)}종목 | "
            f"추정예탁자산 {balance.estimated_assets:,.0f}원 | "
            f"평가금액 {balance.total_evaluation:,.0f} | 평가손익 {balance.total_profit_loss:,.0f} | "
            f"수익률 {balance.total_profit_rate:.2f}%"
        )

    def _format_trade_ready(self, snapshot) -> str:
        account = clean_account_number(self._account_for_api())
        name = snapshot.symbol_name or self.symbol_name_var.get().strip()
        quantity_ok = self._order_quantity_valid()
        baseline_ready = self._selected_trading_baseline() is not None
        account_connected = self._account_connection_confirmed(snapshot.account_info)
        server_ready = (
            snapshot.account_info.server_type == "모의투자" or self._real_order_session_ready()
        )
        baseline = self._selected_trading_baseline()
        if (
            account_connected
            and account
            and name
            and quantity_ok
            and baseline is not None
            and server_ready
        ):
            order_mode = "모의주문" if snapshot.account_info.server_type == "모의투자" else "실거래 주문"
            return (
                f"거래 준비 완료: {snapshot.symbol} {name} | 계좌 {mask_account_number(account)} | "
                f"고정 운용금액 {baseline.capital_limit:,.0f}원 | "
                f"{self._order_quantity()}주 시장가 매수/매도 및 전략 판단 후 {order_mode} 가능"
            )
        missing = []
        if not snapshot.account_info.connected:
            missing.append("키움 API 로그인")
        elif not account_connected:
            missing.append("계좌연결")
        if not account:
            missing.append("계좌번호")
        if not name or name == "키움 로그인 후 조회 필요":
            missing.append("회사명")
        if not quantity_ok:
            missing.append("주문수량")
        if not baseline_ready:
            missing.append("금액 세팅")
        if snapshot.account_info.server_type == "실거래" and not self.allow_real_order_var.get():
            missing.append("실거래 세션 승인")
        elif snapshot.account_info.server_type == "실거래" and not self._real_order_session_armed:
            missing.append("실거래 세션 승인 확인")
        return f"거래 준비: {', '.join(missing)} 확인이 필요합니다."

    def _trading_ready(self) -> bool:
        account = clean_account_number(self._account_for_api())
        name = self.symbol_name_var.get().strip()
        baseline_ready = self._selected_trading_baseline() is not None
        server_ready = (
            self.service.account_info.server_type == "모의투자" or self._real_order_session_ready()
        )
        return bool(
            self._account_connection_confirmed(self.service.account_info)
            and account
            and name
            and name != "키움 로그인 후 조회 필요"
            and self._order_quantity_valid()
            and baseline_ready
            and server_ready
        )

    def _order_quantity_valid(self) -> bool:
        return self._order_quantity() > 0

    def _update_buy_ratio_labels(self, _value=None) -> None:
        close_ratio = max(0, min(100, int(round(float(self.close_buy_ratio_var.get())))))
        self.close_buy_ratio_var.set(close_ratio)
        self.open_buy_ratio_var.set(f"일봉 {close_ratio}% · 시초가 {100 - close_ratio}%")

    def _order_quantity(self) -> int:
        return _parse_order_quantity(self.order_qty_var.get())

    def _change_order_quantity(self, delta: int) -> None:
        quantity = max(0, self._order_quantity() + int(delta))
        if quantity != self._order_quantity() and self._real_order_session_ready():
            if self.service.running:
                self.service.stop()
            self._clear_real_order_authorization(
                "주문 수량 변경으로 실거래 세션 승인을 해제했습니다."
            )
        self.order_qty_var.set(str(quantity))
        self.order_qty_display_var.set(f"{quantity}주")
        self._refresh()

    def _selected_symbol_ready(self) -> bool:
        symbol = normalize_symbol(self.symbol_var.get())
        name = self.symbol_name_var.get().strip()
        invalid_names = {"조회 실패", "키움 로그인 후 조회 필요"}
        return bool(symbol and symbol != "000000" and name and name not in invalid_names)

    def _selected_current_price(self) -> float:
        symbol = normalize_symbol(self.symbol_var.get())
        for quote in (self.service.real_time_quote, self.service.market_quote):
            if quote is None or normalize_symbol(quote.symbol) != symbol:
                continue
            if quote.current_price > 0:
                return float(quote.current_price)
        return 0.0

    def _update_current_price_display(self) -> None:
        current_price = self._selected_current_price()
        self.current_price_display_var.set(f"{current_price:,.0f}원" if current_price > 0 else "미조회")

    def _arm_price_trigger(self, side: str) -> None:
        if not self._require_live_connection():
            return
        if not self._selected_symbol_ready():
            messagebox.showwarning("종목 세팅 필요", "6자리 종목번호를 입력하고 '종목 세팅'을 먼저 눌러 주세요.")
            return
        if not self._account_connection_confirmed(self.service.account_info):
            messagebox.showwarning("계좌 연결 필요", "계좌 연결과 잔고 확인을 먼저 완료해 주세요.")
            return
        if (
            self.service.account_info.connection_method != "REST API"
            and not self._password_session_ready()
        ):
            messagebox.showwarning(
                "계좌 비밀번호 확인 필요",
                "화면의 계좌 비밀번호를 숫자 4~8자리로 입력하고 '비밀번호 세팅'을 먼저 눌러 주세요.",
            )
            return

        baseline = self._selected_trading_baseline()
        if baseline is None:
            messagebox.showwarning(
                "금액 세팅 필요",
                "계좌 주문가능금액과 현재가를 확인한 뒤 '금액 세팅'을 먼저 눌러 주세요.",
            )
            return

        quantity = self._order_quantity()
        percentage_var = self.buy_percent_var if side == "BUY" else self.sell_percent_var
        try:
            percent = float(percentage_var.get().strip())
            candidate = OneShotPriceTrigger.create(
                side,
                self.symbol_var.get(),
                baseline.reference_price,
                percent,
                quantity,
                account=self._account_for_api(),
            )
        except (TypeError, ValueError) as exc:
            messagebox.showwarning("자동주문 설정 확인", str(exc))
            return

        allow_real_order = False
        session_armed_by_setting = False
        direction = "상승" if side == "BUY" else "하락"
        direction_sign = "+" if side == "BUY" else "-"
        if self.service.account_info.server_type != "모의투자":
            session_approval_needed = not self._real_order_session_ready()
            action = "매수" if side == "BUY" else "매도"
            credential_note = (
                "키움 REST 접근토큰으로 계좌와 잔고를 다시 확인합니다."
                if self.service.account_info.connection_method == "REST API"
                else "화면에서 세팅한 계좌 비밀번호로 주문 직전 잔고를 다시 확인합니다."
            )
            session_note = (
                "이 설정과 동시에 현재 실행의 실거래 자동주문 세션을 승인합니다.\n"
                "모의투자 연결은 필요하지 않으며, 정규장 시작 전에는 주문하지 않고 대기합니다."
                if session_approval_needed
                else "현재 실행의 실거래 자동주문 세션 승인을 사용합니다."
            )
            if not messagebox.askyesno(
                "실거래 일회성 자동주문 확인",
                f"고정 기준가 {candidate.base_price:,.0f}원 대비 "
                f"{direction_sign}{candidate.percent:.2f}% {direction} 조건으로\n"
                f"목표가 {candidate.target_price:,.0f}원 도달 시 {candidate.quantity}주를 자동 {action}합니다.\n\n"
                f"{credential_note}\n{session_note}\n"
                "조건 충족 시 추가 확인 없이 실제 주문이 1회 전송됩니다. 설정하시겠습니까?",
            ):
                return
            if session_approval_needed:
                self._real_order_session_armed = True
                self.allow_real_order_var.set(True)
                session_armed_by_setting = True
                self.service.storage.log(
                    "WARN",
                    "주문",
                    f"{mask_account_number(candidate.account)} 실거래 자동주문 세션을 "
                    "가격 조건 설정과 함께 승인했습니다.",
                )
            allow_real_order = True

        trigger = self.price_triggers.arm(
            side,
            candidate.symbol,
            candidate.base_price,
            candidate.percent,
            candidate.quantity,
            allow_real_order,
            candidate.account,
        )
        self._update_price_trigger_status(side)
        if self.service.real_time_symbol != trigger.symbol:
            self.service.register_real_time_price(trigger.symbol)
        if self.service.real_time_symbol != trigger.symbol:
            self.price_triggers.clear(side)
            if session_armed_by_setting:
                self._clear_real_order_authorization(
                    "실시간 시세 연결 실패로 방금 승인한 실거래 세션을 해제했습니다."
                )
            self._update_price_trigger_status(side)
            messagebox.showwarning("실시간 시세 연결 실패", self.service.last_api_message)
            return

        action = "자동매수" if side == "BUY" else "자동매도"
        self.service.storage.log(
            "WARN" if trigger.allow_real_order else "INFO",
            action,
            f"일회성 {direction} {action} 설정: 기준 {trigger.base_price:,.0f}원 / "
            f"목표 {trigger.target_price:,.0f}원 / {direction_sign}{trigger.percent:.2f}% / "
            f"{trigger.quantity}주",
        )
        self._refresh()

    def _update_price_trigger_status(self, side: str) -> None:
        trigger = self.price_triggers.get(side)
        status_var = self.buy_trigger_status_var if side == "BUY" else self.sell_trigger_status_var
        button = self.buy_trigger_button if side == "BUY" else self.sell_trigger_button
        action = "자동매수" if side == "BUY" else "자동매도"
        direction = "상승" if side == "BUY" else "하락"
        direction_sign = "+" if side == "BUY" else "-"
        if trigger is None:
            value = (self.buy_percent_var if side == "BUY" else self.sell_percent_var).get().strip()
            status_var.set(f"{value}% 입력됨 · 설정 버튼 필요" if value else "입력 후 설정 필요")
            button.configure(text=f"{action} 설정")
            return
        if self.service.account_info.server_type == "모의투자":
            order_mode = "모의주문 대기"
        elif self.service.account_info.connection_method == "REST API":
            order_mode = "실주문 대기·REST 토큰"
        else:
            order_mode = "실주문 대기·비밀번호 확인"
        if self._real_trading_account() and not self._regular_market_open():
            if self.service.is_real_time_registered():
                order_mode += "·다음 체결 대기"
            else:
                order_mode += "·실시간 등록 대기"
        status_var.set(
            f"{order_mode} | {direction} {direction_sign}{trigger.percent:g}% → "
            f"{trigger.target_price:,.0f}원 | {trigger.quantity}주"
        )
        button.configure(text=f"{action} 재설정")

    def _on_price_trigger_percent_changed(self, side: str) -> None:
        trigger = self.price_triggers.get(side)
        if trigger is not None:
            self.price_triggers.clear(side)
            self.service.storage.log(
                "WARN",
                "자동매수" if side == "BUY" else "자동매도",
                "등락률 입력값이 변경되어 기존 자동주문 설정을 해제했습니다.",
            )
        self._update_price_trigger_status(side)

    def _clear_price_trigger(self, side: str) -> None:
        self.price_triggers.clear(side)
        if side == "BUY":
            self.buy_percent_var.set("")
        else:
            self.sell_percent_var.set("")
        self._update_price_trigger_status(side)

    def _clear_all_price_triggers(self) -> None:
        self.price_triggers.clear()
        self.buy_percent_var.set("")
        self.sell_percent_var.set("")
        self._update_price_trigger_status("BUY")
        self._update_price_trigger_status("SELL")

    def _process_one_shot_price_triggers(self) -> bool:
        if self._processing_price_triggers:
            return False
        if self._real_trading_account() and not self._regular_market_open():
            return False
        current_price = self._selected_current_price()
        if current_price <= 0:
            return False
        triggered = self.price_triggers.pop_triggered(self.symbol_var.get(), current_price)
        if not triggered:
            return False

        self._processing_price_triggers = True
        try:
            for trigger in triggered:
                if trigger.side == "BUY":
                    self.buy_percent_var.set("")
                else:
                    self.sell_percent_var.set("")
                self._update_price_trigger_status(trigger.side)

                action = "자동매수" if trigger.side == "BUY" else "자동매도"
                if not self._account_connection_confirmed(self.service.account_info):
                    self.service.storage.log("ERROR", action, "계좌 연결이 해제되어 일회성 설정만 종료했습니다.")
                    continue
                if trigger.account and clean_account_number(self._account_for_api()) != trigger.account:
                    self.service.storage.log(
                        "ERROR",
                        action,
                        "자동주문을 설정한 계좌와 현재 선택 계좌가 달라 주문하지 않았습니다.",
                    )
                    continue
                if (
                    self.service.account_info.connection_method != "REST API"
                    and not self._password_session_ready()
                ):
                    self.service.storage.log(
                        "ERROR",
                        action,
                        "화면의 계좌 비밀번호 확인 상태가 해제되어 주문하지 않았습니다.",
                    )
                    continue
                if trigger.allow_real_order:
                    real_ready = (
                        self.service.account_info.server_type != "모의투자"
                        and self._real_order_session_ready()
                        and self._regular_market_open()
                    )
                    if not real_ready:
                        self.service.storage.log("ERROR", action, "실거래 안전장치가 해제되어 주문하지 않았습니다.")
                        continue
                elif self.service.account_info.server_type != "모의투자":
                    self.service.storage.log("ERROR", action, "모의투자 연결이 아니어서 주문하지 않았습니다.")
                    continue

                self.service.configure(trigger.symbol, self._operating_capital(), self._settings())
                self.service.current_price = current_price
                direction = "상승" if trigger.side == "BUY" else "하락"
                direction_sign = "+" if trigger.side == "BUY" else "-"
                self.service.storage.log(
                    "WARN" if trigger.allow_real_order else "INFO",
                    action,
                    f"현재가 {current_price:,.0f}원이 {direction} "
                    f"{direction_sign}{trigger.percent:g}% 목표 {trigger.target_price:,.0f}원에 도달했습니다. "
                    "설정을 해제하고 주문을 1회 요청합니다.",
                )
                self.service.send_kiwoom_order(
                    account=self._account_for_api(),
                    side=trigger.side,
                    quantity=trigger.quantity,
                    allow_real_order=trigger.allow_real_order,
                    account_password=self._account_password_for_order(),
                )
                self._handle_order_account_verification()
        finally:
            self._processing_price_triggers = False
        return True

    def _update_trade_buttons(self) -> None:
        state = "normal" if self._trading_ready() else "disabled"
        self.buy_button.configure(state=state)
        self.sell_button.configure(state=state)
        self.strategy_order_button.configure(state=state)
        chart_state = "normal" if self.service.account_info.connected else "disabled"
        self.chart_button.configure(state=chart_state)

    def _require_live_connection(self) -> bool:
        if self._ensure_live_connection():
            return True
        self._refresh()
        messagebox.showwarning("키움 API 연결 필요", self.service.account_info.message)
        return False

    def _ensure_live_connection(self) -> bool:
        if self.service.sync_account_connection():
            return True
        self._clear_real_order_authorization()
        self._clear_account_password_session()
        self._selected_account_full = ""
        self._set_account_display("")
        if self._account_info_window is not None and self._account_info_window.winfo_exists():
            self._account_info_window.destroy()
        self._account_info_window = None
        self._close_candle_chart()
        self._update_connection_badge(False)
        self._update_trade_buttons()
        return False

    def _sync_account_password_controls(self, account_info) -> None:
        connection_method = account_info.connection_method or "OpenAPI+"
        if not account_info.connected:
            self._clear_account_password_session()
            state = "disabled"
        elif connection_method == "REST API":
            self._clear_account_password_session(status="REST 불필요")
            state = "disabled"
        else:
            account = clean_account_number(self._account_for_api())
            if not account:
                self._clear_account_password_session(status="계좌 대기")
                state = "disabled"
            else:
                state = "normal"
            if self._account_access_verified and self._password_session_ready():
                self.account_password_status_var.set("확인됨")
            elif self.account_password_status_var.get() not in {
                "계좌 대기",
                "입력 중",
                "확인 중",
                "확인 실패",
            }:
                self.account_password_status_var.set("미확인")
        self.account_password_entry.configure(state=state)
        button_text = (
            "비밀번호 재설정"
            if connection_method != "REST API" and self._password_session_ready()
            else "비밀번호 세팅"
        )
        self.account_password_button.configure(state=state, text=button_text)

    def _update_connection_badge(self, connected: bool, connection_method: str = "") -> None:
        if connected:
            live = self.service.account_info.server_type == "실거래"
            self.connection_state_var.set("ON 실거래 연결됨" if live else "ON 모의투자 연결됨")
            self.connection_badge.configure(bg="#b32626" if live else "#16833a", fg="white")
            self.connection_light.itemconfigure(
                self._connection_light_id,
                fill="#e24848" if live else "#2ecc71",
                outline="#8f1717" if live else "#1e8449",
            )
        else:
            self.connection_state_var.set("OFF 연결 안됨")
            self.connection_badge.configure(bg="#7a7a7a", fg="white")
            self.connection_light.itemconfigure(
                self._connection_light_id,
                fill="#b0b0b0",
                outline="#808080",
            )

    def _account_connection_confirmed(self, account_info) -> bool:
        account = self._account_for_api()
        if not account and account_info.accounts:
            account = account_info.accounts[0]
        password_verified = self._account_access_verified and _account_password_session_ready(
            account_info.connection_method,
            account,
            self._session_password_account,
            self.account_password_var.get(),
        )
        return _account_access_confirmed(
            account_info.connected,
            account_info.connection_method,
            account,
            password_verified,
        )

    def _show_account_info_window(self, refresh: bool = False) -> None:
        snapshot = self.service.snapshot()
        account_info = snapshot.account_info
        if not account_info.connected:
            return
        if self._account_info_window is not None and self._account_info_window.winfo_exists():
            if not refresh:
                self._account_info_window.lift()
                return
            self._account_info_window.destroy()

        window = tk.Toplevel(self)
        self._account_info_window = window
        window.title("키움 계좌정보")
        window.geometry("680x590")
        window.resizable(False, False)
        window.transient(self)
        window.protocol("WM_DELETE_WINDOW", window.destroy)

        body = ttk.Frame(window, padding=18)
        body.grid(row=0, column=0, sticky="nsew")
        ttk.Label(body, text="계좌정보", font=("Malgun Gothic", 15, "bold")).grid(
            row=0, column=0, columnspan=2, sticky="w", pady=(0, 14)
        )
        login_event = (
            "접근토큰 발급 성공"
            if account_info.connection_method == "REST API"
            else "성공 (0)"
            if account_info.login_event_code == 0
            else "기존 연결 확인"
            if account_info.login_event_code is None
            else f"오류 ({account_info.login_event_code})"
        )
        rows = [
            ("연결 상태", f"ON {account_info.connection_method or 'OpenAPI+'} 연결됨"),
            ("연결 방식", account_info.connection_method or "OpenAPI+ ActiveX"),
            ("로그인 이벤트", login_event),
            ("정보 수신", "완료" if account_info.login_data_received else "확인 필요"),
            ("접속 서버", account_info.server_type or "확인 필요"),
            ("고객명", account_info.user_name or "확인 필요"),
            ("사용자 ID", account_info.user_id or "확인 필요"),
            ("API 확인 계좌", mask_account_number(self._account_for_api() or self._selected_account_full)),
            (
                "계좌 수",
                f"{len(account_info.accounts)}개 (키움 보고 {account_info.reported_account_count}개)",
            ),
            ("정보 활용", self._account_capability_label(account_info)),
        ]
        if snapshot.balance_summary:
            balance = snapshot.balance_summary
            rows.extend(
                [
                    ("예수금", f"{balance.deposit:,.0f}원"),
                    ("주문가능금액", f"{balance.orderable_amount:,.0f}원"),
                    ("출금가능금액", f"{balance.withdrawable_amount:,.0f}원"),
                    ("D+2 추정예수금", f"{balance.d2_estimated_deposit:,.0f}원"),
                    ("보유 종목", f"{len(balance.holdings)}종목"),
                    ("추정예탁자산", f"{balance.estimated_assets:,.0f}원"),
                ]
            )
        else:
            balance_help = (
                "연결 상태 확인 후 계좌잔고 불러오기를 눌러 주세요."
                if account_info.connection_method == "REST API"
                else "메인 화면에서 계좌 비밀번호 입력 후 비밀번호 세팅을 눌러 주세요."
            )
            rows.append(("계좌 금액", balance_help))

        for row_index, (label, value) in enumerate(rows, start=1):
            ttk.Label(body, text=label, width=14).grid(row=row_index, column=0, sticky="w", pady=3)
            ttk.Label(body, text=value, width=48).grid(row=row_index, column=1, sticky="w", pady=3)

        action_row = len(rows) + 1
        if account_info.connection_method != "REST API":
            cash_actions = ttk.Frame(body)
            cash_actions.grid(
                row=action_row,
                column=0,
                columnspan=2,
                sticky="ew",
                pady=(12, 0),
            )
            ttk.Button(
                cash_actions,
                text="예수금·잔고 조회",
                command=self._request_balance,
            ).pack(side="left")
            action_row += 1

        ttk.Button(body, text="닫기", command=window.destroy).grid(
            row=action_row, column=0, columnspan=2, sticky="e", pady=(14, 0)
        )

    @staticmethod
    def _account_capability_label(account_info) -> str:
        if account_info.connection_method == "REST API" and account_info.server_type == "실거래":
            return "계좌 / 현재가 / 0B 실시간 / 0s 장 상태 / 3분봉 / 잔고 / 실주문(세션 승인·정규장)"
        if account_info.connection_method == "REST API":
            return "계좌 / 현재가 / 0B 실시간 / 0s 장 상태 / 3분봉 / 잔고 / 모의주문"
        return "계좌 / 현재가 / 장 상태 / 실시간 시세 / 3분봉 / 잔고 / 주문"

    def _account_for_api(self) -> str:
        entered = clean_account_number(self.account_var.get())
        selected = clean_account_number(self._selected_account_full)
        if selected and entered == clean_account_number(mask_account_number(selected)):
            return selected
        return entered or selected

    def _set_account_display(self, account: str) -> None:
        digits = display_account_number(account)
        if self._session_password_account and clean_account_number(
            self._session_password_account
        ) != clean_account_number(account):
            self._clear_account_password_session()
        self.account_first_var.set(digits[:4] if len(digits) >= 4 else "")
        self.account_last_var.set(digits[4:8] if len(digits) >= 8 else "")
        self.account_var.set(mask_account_number(digits) if digits else "")

    def _settings(self) -> StrategySettings:
        profile = None
        if 0 <= self._active_strategy_profile < len(self._strategy_profiles):
            profile = deepcopy(self._strategy_profiles[self._active_strategy_profile])
        return StrategySettings(
            dmi_period=max(1, int(float(self.dmi_period_var.get()))),
            profile=profile,
        )
