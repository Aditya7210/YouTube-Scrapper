"""YouTube-themed Material 3 desktop UI (Flet) for Creator Discovery & Marketing Analytics."""

from __future__ import annotations

import asyncio
from datetime import datetime
import logging
import os
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
from typing import Any, Dict, List, Optional, Tuple
import webbrowser

import flet as ft

import analyze_target_creators
from api_key_store import ApiKeyProfile, ApiKeyStore, ApiKeyStoreError
from app_updater import (
    UpdateCheckResult,
    UpdaterPrefsStore,
    check_for_github_update,
    download_and_verify_update,
    get_current_executable_path,
    is_frozen_executable,
    launch_windows_self_replace_and_restart,
)
import extract_channel_videos
import main as discovery_main
from run_state import (
    CheckpointStore,
    CheckpointSummary,
    DEFAULT_GENERAL_DAILY_LIMIT,
    QuotaSnapshot,
    QuotaTracker,
)
from version import (
    APP_VERSION,
    CHECKSUM_ASSET_NAME,
    EXE_ASSET_NAME,
    GITHUB_OWNER,
    GITHUB_REPO,
)
from yt_scraper_core import (
    ConfigError,
    RunAudit,
    ScraperError,
    build_youtube_client,
    configure_persistent_file_logging,
    export_audit_report,
    export_to_csv,
    quota_runtime_scope,
    resolve_output_paths,
    run_with_auto_key_cycling,
    write_error_log,
)

def _resolve_assets_dir() -> Path:
    base_dir = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    return base_dir / "assets"


ASSETS_DIR = _resolve_assets_dir()
LOGO_PNG_PATH = ASSETS_DIR / "app_logo.png"
LOGO_ICO_PATH = ASSETS_DIR / "app_logo.ico"

YT_RED = "#FF0000"
YT_RED_DARK = "#CC0000"

YT_PALETTES: Dict[str, Dict[str, str]] = {
    "dark": {
        "page_bg": "#0F0F0F",
        "surface": "#181818",
        "elevated": "#272727",
        "border": "#303030",
        "text_primary": "#F1F1F1",
        "text_secondary": "#AAAAAA",
        "accent_blue": "#3EA6FF",
        "pill_bg": "#272727",
        "pill_active_bg": "#F1F1F1",
        "pill_active_fg": "#0F0F0F",
        "log_bg": "#0F0F0F",
    },
    "light": {
        "page_bg": "#FFFFFF",
        "surface": "#F9F9F9",
        "elevated": "#F2F2F2",
        "border": "#E5E5E5",
        "text_primary": "#0F0F0F",
        "text_secondary": "#606060",
        "accent_blue": "#065FD4",
        "pill_bg": "#F2F2F2",
        "pill_active_bg": "#0F0F0F",
        "pill_active_fg": "#FFFFFF",
        "log_bg": "#FFFFFF",
    },
}

LANGUAGE_OPTIONS: List[Tuple[str, str]] = [
    ("en", "English"),
    ("es", "Spanish"),
    ("hi", "Hindi"),
    ("fr", "French"),
    ("de", "German"),
    ("pt", "Portuguese"),
    ("ja", "Japanese"),
    ("ko", "Korean"),
    ("ar", "Arabic"),
    ("it", "Italian"),
    ("nl", "Dutch"),
    ("ru", "Russian"),
    ("id", "Indonesian"),
    ("tr", "Turkish"),
    ("vi", "Vietnamese"),
    ("pl", "Polish"),
    ("th", "Thai"),
    ("zh-Hans", "Chinese (Simplified)"),
]
LANGUAGE_LABELS = dict(LANGUAGE_OPTIONS)


def parse_user_entries(raw_text: str) -> List[str]:
    """Parse newline- and/or comma-separated entries, ignoring blank and `#` comment lines."""
    entries: List[str] = []
    for line in raw_text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        for part in stripped.split(","):
            item = part.strip()
            if item:
                entries.append(item)
    return entries


def parse_channel_entries(raw_text: str) -> List[str]:
    """Parse channel handles, URLs, Markdown links, and UC... IDs for Audit Specific Channels."""
    return analyze_target_creators.extract_channel_entries(raw_text)


def resolve_existing_directory(raw_path: Optional[str]) -> str:
    """Return the nearest existing directory for file/folder dialog initialization."""
    if raw_path and raw_path.strip():
        candidate = Path(raw_path.strip()).expanduser()
        for current in (candidate, *candidate.parents):
            try:
                if current.is_dir():
                    return str(current)
            except OSError:
                break
    cwd = Path.cwd()
    if cwd.is_dir():
        return str(cwd)
    return str(Path.home())


def _native_pick_directory(initial_dir: str, title: str) -> Optional[str]:
    import tkinter as tk
    from tkinter import filedialog

    root = tk.Tk()
    try:
        root.withdraw()
        root.attributes("-topmost", True)
        chosen = filedialog.askdirectory(
            parent=root,
            title=title,
            initialdir=initial_dir,
            mustexist=False,
        )
        return str(Path(chosen)) if chosen else None
    finally:
        root.destroy()


def _native_pick_txt_file(initial_dir: str, title: str) -> Optional[str]:
    import tkinter as tk
    from tkinter import filedialog

    root = tk.Tk()
    try:
        root.withdraw()
        root.attributes("-topmost", True)
        chosen = filedialog.askopenfilename(
            parent=root,
            title=title,
            initialdir=initial_dir,
            filetypes=[("Text files", "*.txt"), ("All files", "*.*")],
        )
        return str(Path(chosen)) if chosen else None
    finally:
        root.destroy()


def format_languages_summary(selected_codes: List[str]) -> str:
    """Format selected language codes for the multi-select dropdown button."""
    if not selected_codes:
        return "Any Language (All)"
    labels = [f"{LANGUAGE_LABELS.get(code, code)} ({code})" for code in selected_codes]
    if len(labels) <= 2:
        return ", ".join(labels)
    return f"{labels[0]}, {labels[1]} +{len(labels) - 2} more"


def open_path_in_os(target: Path) -> None:
    """Open a file or folder in the native file manager / default viewer."""
    resolved = str(target.resolve())
    if sys.platform.startswith("win"):
        os.startfile(resolved)  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", resolved])
    else:
        subprocess.Popen(["xdg-open", resolved])


class QueueLoggingHandler(logging.Handler):
    """Forward Python logger records into a thread-safe queue for the UI log viewer."""

    def __init__(self, msg_queue: "queue.Queue[str]") -> None:
        super().__init__()
        self.msg_queue = msg_queue

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.msg_queue.put(self.format(record))
        except Exception:
            pass


class YouTubeMarketingApp:
    """YouTube-styled Flet desktop application for non-technical marketing users."""

    def __init__(
        self,
        page: ft.Page,
        key_store: Optional[ApiKeyStore] = None,
        quota_tracker: Optional[QuotaTracker] = None,
        checkpoint_store: Optional[CheckpointStore] = None,
        updater_prefs: Optional[UpdaterPrefsStore] = None,
        auto_check_updates: bool = True,
    ) -> None:
        self.page = page
        self.key_store = key_store if key_store is not None else ApiKeyStore()
        self.quota_tracker = quota_tracker if quota_tracker is not None else QuotaTracker()
        self.checkpoint_store = (
            checkpoint_store if checkpoint_store is not None else CheckpointStore()
        )
        self.updater_prefs = (
            updater_prefs if updater_prefs is not None else UpdaterPrefsStore()
        )
        self._update_check_in_progress = False
        self.log_queue: "queue.Queue[str]" = queue.Queue()
        self.quota_queue: "queue.Queue[QuotaSnapshot]" = queue.Queue()
        self.progress_queue: "queue.Queue[Tuple[int, int]]" = queue.Queue()
        self.key_switch_queue: "queue.Queue[str]" = queue.Queue()
        self._cancel_event: Optional[threading.Event] = None
        self.log_file_path: Optional[Path] = None
        self.profiles: List[ApiKeyProfile] = []
        self.checkpoints: List[CheckpointSummary] = []
        self.selected_languages: List[str] = ["en"]
        self.active_mode = "keywords"
        self.is_running = False
        self.last_csv_path: Optional[Path] = None
        self.last_output_dir: Optional[Path] = None
        self._cards: List[ft.Container] = []
        self._title_texts: List[ft.Text] = []
        self._subtitle_texts: List[ft.Text] = []

        self.file_picker = ft.FilePicker()
        self.page.services.append(self.file_picker)

        self._setup_logging()
        self._configure_page()
        self._build_ui()
        self._apply_youtube_theme(update_ui=False)
        self.refresh_api_profiles(update_ui=False)
        self._refresh_quota_display(update_ui=False)
        self.refresh_checkpoints(update_ui=False)
        if auto_check_updates:
            self._schedule_startup_update_check()

    def _palette(self) -> Dict[str, str]:
        return YT_PALETTES["dark" if self.page.theme_mode == ft.ThemeMode.DARK else "light"]

    def _setup_logging(self) -> None:
        self.log_file_path = configure_persistent_file_logging()
        root_logger = logging.getLogger("youtube_scraper")
        root_logger.setLevel(logging.INFO)
        for handler in list(root_logger.handlers):
            if isinstance(handler, QueueLoggingHandler):
                root_logger.removeHandler(handler)
        q_handler = QueueLoggingHandler(self.log_queue)
        q_handler.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%H:%M:%S")
        )
        root_logger.addHandler(q_handler)

    def _configure_page(self) -> None:
        self.page.title = "YouTube Creator Finder & Marketing Analyzer"
        self.page.theme_mode = ft.ThemeMode.DARK
        self.page.theme = ft.Theme(
            color_scheme_seed=YT_RED,
            use_material3=True,
        )
        self.page.bgcolor = YT_PALETTES["dark"]["page_bg"]
        self.page.padding = 20
        self.page.scroll = ft.ScrollMode.AUTO
        self.page.window.width = 1060
        self.page.window.height = 880
        self.page.window.min_width = 880
        self.page.window.min_height = 700
        if LOGO_ICO_PATH.exists():
            self.page.window.icon = str(LOGO_ICO_PATH)

    def _section_card(self, title: str, subtitle: str, content: ft.Control) -> ft.Container:
        pal = self._palette()
        t_txt = ft.Text(title, size=15, weight=ft.FontWeight.W_600, color=pal["text_primary"])
        s_txt = ft.Text(subtitle, size=12, color=pal["text_secondary"])
        self._title_texts.append(t_txt)
        self._subtitle_texts.append(s_txt)

        card = ft.Container(
            padding=ft.Padding.all(16),
            border_radius=ft.BorderRadius.all(14),
            border=ft.Border.all(1, pal["border"]),
            bgcolor=pal["surface"],
            content=ft.Column(
                spacing=10,
                controls=[ft.Column(spacing=2, controls=[t_txt, s_txt]), content],
            ),
        )
        self._cards.append(card)
        return card

    def _build_ui(self) -> None:
        pal = self._palette()

        logo_control: ft.Control
        if LOGO_PNG_PATH.exists():
            logo_control = ft.Image(
                src="app_logo.png",
                width=48,
                height=48,
                border_radius=ft.BorderRadius.all(12),
            )
        else:
            logo_control = ft.Icon(ft.Icons.PLAY_CIRCLE_FILLED, size=48, color=YT_RED)

        self.header_title = ft.Text(
            "YouTube Creator Finder",
            size=22,
            weight=ft.FontWeight.BOLD,
            color=pal["text_primary"],
        )
        self.header_subtitle = ft.Text(
            f"v{APP_VERSION} · Creator discovery & channel analytics for marketing teams",
            size=13,
            color=pal["text_secondary"],
        )
        self._title_texts.append(self.header_title)
        self._subtitle_texts.append(self.header_subtitle)

        self.check_updates_btn = ft.OutlinedButton(
            content=f"Check Updates (v{APP_VERSION})",
            icon=ft.Icons.SYSTEM_UPDATE_ALT,
            style=ft.ButtonStyle(shape=ft.RoundedRectangleBorder(radius=20)),
            on_click=self._on_check_updates_click,
        )
        self.theme_switch = ft.Switch(
            label="YouTube Dark",
            value=True,
            active_color=YT_RED,
            on_change=self._on_toggle_theme,
        )

        self.header_bar = ft.Container(
            padding=ft.Padding.symmetric(horizontal=16, vertical=12),
            border_radius=ft.BorderRadius.all(14),
            bgcolor=pal["surface"],
            border=ft.Border.all(1, pal["border"]),
            content=ft.Row(
                alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
                controls=[
                    ft.Row(
                        spacing=14,
                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                        controls=[
                            logo_control,
                            ft.Column(
                                spacing=2,
                                controls=[self.header_title, self.header_subtitle],
                            ),
                        ],
                    ),
                    ft.Row(
                        spacing=12,
                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                        controls=[self.check_updates_btn, self.theme_switch],
                    ),
                ],
            ),
        )
        self._cards.append(self.header_bar)

        # Card 1: API Key Profiles
        self.profile_dropdown = ft.Dropdown(
            label="Saved API Key Profile",
            expand=True,
            border_radius=10,
            on_select=self._on_profile_selected,
        )
        self.add_key_btn = ft.FilledButton(
            content="+ Add / Update Key",
            icon=ft.Icons.VPN_KEY_OUTLINED,
            style=ft.ButtonStyle(
                bgcolor=YT_RED,
                color="#FFFFFF",
                shape=ft.RoundedRectangleBorder(radius=20),
            ),
            on_click=self._open_add_key_dialog,
        )
        self.remove_key_btn = ft.OutlinedButton(
            content="Remove Key",
            icon=ft.Icons.DELETE_OUTLINE,
            style=ft.ButtonStyle(shape=ft.RoundedRectangleBorder(radius=20)),
            on_click=self._open_remove_key_dialog,
        )
        self.onetime_switch = ft.Switch(
            label="Use a one-time API key for this run only (don't save)",
            value=False,
            active_color=YT_RED,
            on_change=self._on_toggle_onetime,
        )
        self.onetime_field = ft.TextField(
            label="One-time YouTube Data API v3 Key",
            password=True,
            can_reveal_password=True,
            disabled=True,
            border_radius=10,
            expand=True,
            on_change=self._on_onetime_key_change,
        )
        self.auto_cycle_keys_switch = ft.Switch(
            label="Auto-cycle saved API keys when one key hits its 10,000 daily quota",
            value=True,
            active_color=YT_RED,
        )

        # Live Per-API-Key Daily Quota Tracker
        self.quota_title_text = ft.Text(
            "Daily API Quota (Current Key)",
            size=12,
            weight=ft.FontWeight.W_600,
            color=pal["text_primary"],
        )
        self.quota_sub_text = ft.Text(
            f"0 / {DEFAULT_GENERAL_DAILY_LIMIT:,} used • {DEFAULT_GENERAL_DAILY_LIMIT:,} left • Resets midnight PT • Search bucket: 0 / 100",
            size=11,
            color=pal["text_secondary"],
        )
        self.quota_bar = ft.ProgressBar(
            value=0.0,
            height=10,
            border_radius=5,
            expand=True,
            color="#2BA640",
            bgcolor=pal["elevated"],
        )
        self.quota_count_text = ft.Text(
            f"0 / {DEFAULT_GENERAL_DAILY_LIMIT:,}",
            size=13,
            weight=ft.FontWeight.W_600,
            color=pal["text_primary"],
        )
        self.reset_quota_btn = ft.IconButton(
            icon=ft.Icons.RESTART_ALT,
            icon_size=18,
            tooltip="Reset local daily quota counter for the selected API key",
            on_click=self._on_reset_quota_clicked,
        )
        self._title_texts.append(self.quota_title_text)
        self._subtitle_texts.append(self.quota_sub_text)

        self.quota_box = ft.Container(
            padding=ft.Padding.symmetric(horizontal=12, vertical=10),
            border_radius=ft.BorderRadius.all(10),
            bgcolor=pal["elevated"],
            border=ft.Border.all(1, pal["border"]),
            content=ft.Column(
                spacing=6,
                controls=[
                    ft.Row(
                        alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                        controls=[
                            self.quota_title_text,
                            self.quota_sub_text,
                        ],
                    ),
                    ft.Row(
                        spacing=10,
                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                        controls=[
                            self.quota_bar,
                            self.quota_count_text,
                            self.reset_quota_btn,
                        ],
                    ),
                ],
            ),
        )

        api_card = self._section_card(
            "1. YouTube API Key",
            "Keys are encrypted in your OS Credential Vault. Save multiple keys and switch anytime.",
            ft.Column(
                spacing=10,
                controls=[
                    ft.Row(
                        spacing=10,
                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                        controls=[
                            self.profile_dropdown,
                            self.add_key_btn,
                            self.remove_key_btn,
                        ],
                    ),
                    ft.Row(
                        spacing=12,
                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                        controls=[self.onetime_switch, self.onetime_field],
                    ),
                    self.auto_cycle_keys_switch,
                    self.quota_box,
                ],
            ),
        )

        # Card 2: Mode Switcher + Panels
        self.kw_tab_btn = ft.FilledButton(
            content="Discover by Keywords",
            icon=ft.Icons.SEARCH,
            on_click=lambda _: self._switch_mode("keywords"),
        )
        self.ch_tab_btn = ft.OutlinedButton(
            content="Audit Specific Channels",
            icon=ft.Icons.FACT_CHECK_OUTLINED,
            on_click=lambda _: self._switch_mode("channels"),
        )
        self.vid_tab_btn = ft.OutlinedButton(
            content="Extract Channel Videos",
            icon=ft.Icons.VIDEO_LIBRARY_OUTLINED,
            on_click=lambda _: self._switch_mode("videos"),
        )

        self.keywords_field = ft.TextField(
            label="Search Keywords (one per line or comma-separated)",
            hint_text="e.g. wireless earbuds review, desk setup tour, mini split review",
            multiline=True,
            min_lines=3,
            max_lines=5,
            border_radius=10,
            expand=True,
        )
        self.kw_country_field = ft.TextField(
            label="Country (blank = any)", value="US", width=150, border_radius=10
        )

        # Multi-select Language Dropdown Trigger + Selected Chips
        self.lang_summary_text = ft.Text(
            format_languages_summary(self.selected_languages),
            size=13,
            color=pal["text_primary"],
            overflow=ft.TextOverflow.ELLIPSIS,
            expand=True,
        )
        self.lang_dropdown_box = ft.Container(
            width=260,
            height=48,
            padding=ft.Padding.symmetric(horizontal=12, vertical=6),
            border_radius=ft.BorderRadius.all(10),
            border=ft.Border.all(1, pal["border"]),
            bgcolor=pal["elevated"],
            on_click=self._open_language_dialog,
            tooltip="Click to select one or more search languages",
            content=ft.Row(
                alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
                controls=[
                    ft.Column(
                        spacing=0,
                        expand=True,
                        alignment=ft.MainAxisAlignment.CENTER,
                        controls=[
                            ft.Text(
                                "Languages (Multi-Select)",
                                size=10,
                                color=pal["text_secondary"],
                            ),
                            self.lang_summary_text,
                        ],
                    ),
                    ft.Icon(ft.Icons.ARROW_DROP_DOWN, color=pal["text_secondary"]),
                ],
            ),
        )
        self.lang_chips_row = ft.Row(wrap=True, spacing=6, controls=[])
        self._refresh_language_chips(update_ui=False)

        self.kw_pages_field = ft.TextField(
            label="Pages / Keyword", value="2", width=140, border_radius=10
        )
        self.kw_min_subs_field = ft.TextField(
            label="Min Subscribers", value="10000", width=150, border_radius=10
        )
        self.kw_max_subs_field = ft.TextField(
            label="Max Subscribers", value="500000", width=150, border_radius=10
        )
        self.kw_max_videos_field = ft.TextField(
            label="Max Videos / Channel", hint_text="All", width=165, border_radius=10
        )
        self.kw_niche_field = ft.TextField(
            label="Optional Niche Keywords (comma-separated)",
            hint_text="e.g. camera, audio, skincare",
            border_radius=10,
            expand=True,
        )

        self.keywords_panel = ft.Column(
            spacing=10,
            visible=True,
            controls=[
                ft.Row(
                    alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                    controls=[
                        ft.Text(
                            "Enter campaign keywords to discover matching YouTube channels.",
                            size=12,
                            color=pal["text_secondary"],
                        ),
                        ft.OutlinedButton(
                            content="Load .txt File",
                            icon=ft.Icons.UPLOAD_FILE,
                            style=ft.ButtonStyle(
                                shape=ft.RoundedRectangleBorder(radius=20)
                            ),
                            on_click=self._pick_keywords_file,
                        ),
                    ],
                ),
                self.keywords_field,
                ft.Row(
                    wrap=True,
                    spacing=10,
                    vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    controls=[
                        self.kw_country_field,
                        self.lang_dropdown_box,
                        self.kw_pages_field,
                        self.kw_min_subs_field,
                        self.kw_max_subs_field,
                        self.kw_max_videos_field,
                    ],
                ),
                self.lang_chips_row,
                self.kw_niche_field,
            ],
        )

        self.channels_field = ft.TextField(
            label="Channel Handles, URLs, or UC... IDs (one per line or comma-separated)",
            hint_text="e.g. @mkbhd, https://www.youtube.com/@Dave2D",
            multiline=True,
            min_lines=3,
            max_lines=5,
            border_radius=10,
            expand=True,
        )
        self.ch_apply_filters = ft.Checkbox(
            label="Only keep channels matching Country & Subscriber Range below",
            value=False,
            active_color=YT_RED,
        )
        self.ch_country_field = ft.TextField(
            label="Country", value="US", width=130, border_radius=10
        )
        self.ch_min_subs_field = ft.TextField(
            label="Min Subscribers", value="10000", width=150, border_radius=10
        )
        self.ch_max_subs_field = ft.TextField(
            label="Max Subscribers", value="500000", width=150, border_radius=10
        )
        self.ch_max_videos_field = ft.TextField(
            label="Max Videos / Channel", hint_text="All", width=170, border_radius=10
        )
        self.ch_niche_field = ft.TextField(
            label="Optional Niche Keywords (comma-separated)",
            hint_text="e.g. fitness, cooking, tech",
            border_radius=10,
            expand=True,
        )

        self.channels_panel = ft.Column(
            spacing=10,
            visible=False,
            controls=[
                ft.Row(
                    alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                    controls=[
                        ft.Text(
                            "Paste specific creator channels to audit directly (uses 0 search quota).",
                            size=12,
                            color=pal["text_secondary"],
                        ),
                        ft.OutlinedButton(
                            content="Load .txt File",
                            icon=ft.Icons.UPLOAD_FILE,
                            style=ft.ButtonStyle(
                                shape=ft.RoundedRectangleBorder(radius=20)
                            ),
                            on_click=self._pick_channels_file,
                        ),
                    ],
                ),
                self.channels_field,
                self.ch_apply_filters,
                ft.Row(
                    wrap=True,
                    spacing=10,
                    controls=[
                        self.ch_country_field,
                        self.ch_min_subs_field,
                        self.ch_max_subs_field,
                        self.ch_max_videos_field,
                    ],
                ),
                self.ch_niche_field,
            ],
        )

        self.videos_channels_field = ft.TextField(
            label="Channel URLs, @Handles, or UC... IDs (one per line or comma-separated)",
            hint_text="e.g. https://www.youtube.com/@VansWorld/, https://www.youtube.com/@theresatrickforthat/",
            multiline=True,
            min_lines=3,
            max_lines=5,
            border_radius=10,
            expand=True,
        )
        self.videos_sort_dropdown = ft.Dropdown(
            label="Sort Order in CSV",
            value="views",
            width=240,
            border_radius=10,
            options=[
                ft.DropdownOption(key="views", text="Views (Highest First)"),
                ft.DropdownOption(key="date", text="Published Date (Oldest First)"),
            ],
        )
        self.videos_max_videos_field = ft.TextField(
            label="Max Videos / Channel", hint_text="All", width=180, border_radius=10
        )
        self.videos_panel = ft.Column(
            spacing=10,
            visible=False,
            controls=[
                ft.Row(
                    alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                    controls=[
                        ft.Text(
                            "Paste channel URLs or handles to export every video with Views, Likes, Comments, Published Date & Duration into 1 combined CSV.",
                            size=12,
                            color=pal["text_secondary"],
                            expand=True,
                        ),
                        ft.OutlinedButton(
                            content="Load .txt File",
                            icon=ft.Icons.UPLOAD_FILE,
                            style=ft.ButtonStyle(
                                shape=ft.RoundedRectangleBorder(radius=20)
                            ),
                            on_click=self._pick_videos_file,
                        ),
                    ],
                ),
                self.videos_channels_field,
                ft.Row(
                    wrap=True,
                    spacing=10,
                    controls=[
                        self.videos_sort_dropdown,
                        self.videos_max_videos_field,
                    ],
                ),
            ],
        )

        self.enrich_contacts_checkbox = ft.Checkbox(
            label="Enrich contacts from public YouTube About links & creator websites (best-effort)",
            value=True,
            active_color=YT_RED,
        )

        mode_card = self._section_card(
            "2. What Do You Want to Scrape?",
            "Discover channels by keyword, audit specific creators, or export all videos & view counts from target channels.",
            ft.Column(
                spacing=12,
                controls=[
                    ft.Row(
                        wrap=True,
                        spacing=10,
                        controls=[self.kw_tab_btn, self.ch_tab_btn, self.vid_tab_btn],
                    ),
                    self.keywords_panel,
                    self.channels_panel,
                    self.videos_panel,
                    self.enrich_contacts_checkbox,
                ],
            ),
        )

        # Card 3: Output Destination & Mandatory File Name
        self.output_dir_field = ft.TextField(
            label="Destination Folder",
            value=str((Path.cwd() / "output").resolve()),
            border_radius=10,
            expand=True,
        )
        self.browse_dir_btn = ft.OutlinedButton(
            content="Browse Folder",
            icon=ft.Icons.FOLDER_OPEN,
            style=ft.ButtonStyle(shape=ft.RoundedRectangleBorder(radius=20)),
            on_click=self._pick_output_dir,
        )
        self.output_name_field = ft.TextField(
            label="New Output File Name (Required Every Run)",
            hint_text="e.g. q4_tech_influencers",
            border_radius=10,
            expand=True,
            on_change=self._on_output_name_change,
        )
        self.filename_preview = ft.Text(
            "Timestamp added automatically — existing files are never overwritten.",
            size=12,
            color=pal["text_secondary"],
        )
        self._subtitle_texts.append(self.filename_preview)
        self.audit_report_checkbox = ft.Checkbox(
            label="Generate optional audit report (.txt)",
            value=False,
            active_color=YT_RED,
        )

        output_card = self._section_card(
            "3. Save Location & File Name",
            "Every run creates a brand-new CSV file. Enable the checkbox below if you also want a .txt audit report.",
            ft.Column(
                spacing=10,
                controls=[
                    ft.Row(
                        spacing=10,
                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                        controls=[self.output_dir_field, self.browse_dir_btn],
                    ),
                    ft.Row(
                        spacing=12,
                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                        controls=[self.output_name_field, self.filename_preview],
                    ),
                    self.audit_report_checkbox,
                ],
            ),
        )

        # Resumable Runs Card (shown when paused/saved checkpoints exist)
        self.checkpoint_dropdown = ft.Dropdown(
            label="Saved Checkpoint (Paused / Quota Finished)",
            expand=True,
            border_radius=10,
        )
        self.resume_btn = ft.FilledButton(
            content="Resume Selected",
            icon=ft.Icons.PLAY_CIRCLE_OUTLINE,
            style=ft.ButtonStyle(
                bgcolor=YT_RED,
                color="#FFFFFF",
                shape=ft.RoundedRectangleBorder(radius=20),
            ),
            on_click=self._on_resume_checkpoint,
        )
        self.discard_checkpoint_btn = ft.OutlinedButton(
            content="Discard",
            icon=ft.Icons.DELETE_OUTLINE,
            style=ft.ButtonStyle(shape=ft.RoundedRectangleBorder(radius=20)),
            on_click=self._on_discard_checkpoint,
        )
        self.resume_title = ft.Text(
            "Resume Unfinished Run",
            size=14,
            weight=ft.FontWeight.W_600,
            color=pal["text_primary"],
        )
        self.resume_subtitle = ft.Text(
            "Continue exactly where a paused or quota-exhausted run left off (switch API keys anytime).",
            size=12,
            color=pal["text_secondary"],
        )
        self._title_texts.append(self.resume_title)
        self._subtitle_texts.append(self.resume_subtitle)
        self.resume_container = ft.Container(
            visible=False,
            padding=ft.Padding.all(14),
            border_radius=ft.BorderRadius.all(14),
            border=ft.Border.all(1, pal["border"]),
            bgcolor=pal["surface"],
            content=ft.Column(
                spacing=8,
                controls=[
                    ft.Column(spacing=2, controls=[self.resume_title, self.resume_subtitle]),
                    ft.Row(
                        spacing=10,
                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                        controls=[
                            self.checkpoint_dropdown,
                            self.resume_btn,
                            self.discard_checkpoint_btn,
                        ],
                    ),
                ],
            ),
        )
        self._cards.append(self.resume_container)

        # Action Bar + Progress
        self.run_btn = ft.FilledButton(
            content="Start Extraction",
            icon=ft.Icons.PLAY_ARROW_ROUNDED,
            style=ft.ButtonStyle(
                bgcolor=YT_RED,
                color="#FFFFFF",
                shape=ft.RoundedRectangleBorder(radius=20),
                padding=ft.Padding.symmetric(horizontal=22, vertical=14),
            ),
            on_click=self._on_start_run,
        )
        self.stop_btn = ft.OutlinedButton(
            content="Stop & Save",
            icon=ft.Icons.PAUSE_CIRCLE_OUTLINE,
            style=ft.ButtonStyle(shape=ft.RoundedRectangleBorder(radius=20)),
            visible=False,
            on_click=self._on_stop_run,
        )
        self.progress_bar = ft.ProgressBar(
            width=220, visible=False, color=YT_RED, bgcolor=pal["elevated"]
        )
        self.status_text = ft.Text(
            "Ready.", size=13, weight=ft.FontWeight.W_500, color=pal["text_primary"]
        )
        self.open_csv_btn = ft.OutlinedButton(
            content="Open CSV",
            icon=ft.Icons.TABLE_VIEW,
            style=ft.ButtonStyle(shape=ft.RoundedRectangleBorder(radius=20)),
            disabled=True,
            on_click=self._open_last_csv,
        )
        self.open_folder_btn = ft.OutlinedButton(
            content="Open Folder",
            icon=ft.Icons.FOLDER,
            style=ft.ButtonStyle(shape=ft.RoundedRectangleBorder(radius=20)),
            disabled=True,
            on_click=self._open_last_folder,
        )

        action_bar = ft.Row(
            alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
            vertical_alignment=ft.CrossAxisAlignment.CENTER,
            controls=[
                ft.Row(
                    spacing=12,
                    vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    controls=[
                        self.run_btn,
                        self.stop_btn,
                        self.progress_bar,
                        self.status_text,
                    ],
                ),
                ft.Row(spacing=8, controls=[self.open_csv_btn, self.open_folder_btn]),
            ],
        )

        # Results Preview Table
        self.results_table = ft.DataTable(
            columns=[
                ft.DataColumn(ft.Text("Channel")),
                ft.DataColumn(ft.Text("Country")),
                ft.DataColumn(ft.Text("Subscribers"), numeric=True),
                ft.DataColumn(ft.Text("Recent Long-Form Avg"), numeric=True),
                ft.DataColumn(ft.Text("Emails")),
                ft.DataColumn(ft.Text("Sponsors")),
                ft.DataColumn(ft.Text("Status")),
            ],
            rows=[],
        )
        self.results_title = ft.Text(
            "Results Preview", size=15, weight=ft.FontWeight.W_600, color=pal["text_primary"]
        )
        self._title_texts.append(self.results_title)

        self.results_container = ft.Container(
            visible=False,
            padding=ft.Padding.all(14),
            border_radius=ft.BorderRadius.all(14),
            border=ft.Border.all(1, pal["border"]),
            bgcolor=pal["surface"],
            content=ft.Column(
                spacing=8,
                controls=[
                    self.results_title,
                    ft.Row(scroll=ft.ScrollMode.AUTO, controls=[self.results_table]),
                ],
            ),
        )
        self._cards.append(self.results_container)

        # Live Activity Log
        self.log_list = ft.ListView(height=170, spacing=2, auto_scroll=True)
        self.log_inner_box = ft.Container(
            padding=ft.Padding.all(10),
            border_radius=ft.BorderRadius.all(10),
            bgcolor=pal["log_bg"],
            border=ft.Border.all(1, pal["border"]),
            content=self.log_list,
        )
        log_card = self._section_card(
            "Activity & Error Log",
            "Real-time progress, API retries, and exact diagnostics if anything goes wrong.",
            self.log_inner_box,
        )

        self.page.add(
            ft.Column(
                spacing=14,
                controls=[
                    self.header_bar,
                    api_card,
                    mode_card,
                    output_card,
                    self.resume_container,
                    action_bar,
                    self.results_container,
                    log_card,
                ],
            )
        )

    def _apply_youtube_theme(self, update_ui: bool = True) -> None:
        pal = self._palette()
        self.page.bgcolor = pal["page_bg"]
        for card in self._cards:
            card.bgcolor = pal["surface"]
            card.border = ft.Border.all(1, pal["border"])
        for t in self._title_texts:
            t.color = pal["text_primary"]
        for s in self._subtitle_texts:
            s.color = pal["text_secondary"]

        self.status_text.color = pal["text_primary"]
        self.quota_count_text.color = pal["text_primary"]
        self.quota_box.bgcolor = pal["elevated"]
        self.quota_box.border = ft.Border.all(1, pal["border"])
        self.quota_bar.bgcolor = pal["surface"]
        self.log_inner_box.bgcolor = pal["log_bg"]
        self.log_inner_box.border = ft.Border.all(1, pal["border"])
        self.lang_dropdown_box.bgcolor = pal["elevated"]
        self.lang_dropdown_box.border = ft.Border.all(1, pal["border"])
        self.lang_summary_text.color = pal["text_primary"]
        self.progress_bar.bgcolor = pal["elevated"]

        self._style_mode_pills()
        self._refresh_language_chips(update_ui=False)
        if update_ui:
            self.page.update()

    def _style_mode_pills(self) -> None:
        pal = self._palette()
        mode_buttons = (
            ("keywords", self.kw_tab_btn),
            ("channels", self.ch_tab_btn),
            ("videos", self.vid_tab_btn),
        )
        for mode_name, btn in mode_buttons:
            is_active = self.active_mode == mode_name
            btn.style = ft.ButtonStyle(
                bgcolor=pal["pill_active_bg"] if is_active else pal["pill_bg"],
                color=pal["pill_active_fg"] if is_active else pal["text_primary"],
                shape=ft.RoundedRectangleBorder(radius=20),
            )

    def _on_toggle_theme(self, _e: Any) -> None:
        self.page.theme_mode = (
            ft.ThemeMode.DARK if self.theme_switch.value else ft.ThemeMode.LIGHT
        )
        self.theme_switch.label = (
            "YouTube Dark" if self.theme_switch.value else "YouTube Light"
        )
        self._apply_youtube_theme(update_ui=True)

    def _switch_mode(self, mode: str) -> None:
        self.active_mode = mode
        self.keywords_panel.visible = mode == "keywords"
        self.channels_panel.visible = mode == "channels"
        self.videos_panel.visible = mode == "videos"
        self.enrich_contacts_checkbox.visible = mode in ("keywords", "channels")
        self._style_mode_pills()
        self.page.update()

    def _refresh_language_chips(self, update_ui: bool = True) -> None:
        pal = self._palette()
        self.lang_summary_text.value = format_languages_summary(self.selected_languages)
        chips: List[ft.Control] = []
        for code in self.selected_languages:
            label = LANGUAGE_LABELS.get(code, code)
            chips.append(
                ft.Chip(
                    label=ft.Text(f"{label} ({code})", size=12, color=pal["text_primary"]),
                    bgcolor=pal["elevated"],
                    delete_icon_color=pal["text_secondary"],
                    on_delete=lambda _e, c=code: self._remove_language(c),
                )
            )
        if not chips:
            chips.append(
                ft.Chip(
                    label=ft.Text(
                        "Any Language (All)", size=12, color=pal["text_secondary"]
                    ),
                    bgcolor=pal["elevated"],
                    on_click=self._open_language_dialog,
                )
            )
        self.lang_chips_row.controls = chips
        if update_ui:
            self.page.update()

    def _remove_language(self, code: str) -> None:
        self.selected_languages = [c for c in self.selected_languages if c != code]
        self._refresh_language_chips(update_ui=True)

    def _open_language_dialog(self, _e: Any) -> None:
        temp_selected = set(self.selected_languages)
        checkbox_map: Dict[str, ft.Checkbox] = {}
        list_column = ft.Column(scroll=ft.ScrollMode.AUTO, height=280, spacing=4)

        def rebuild_list(filter_text: str = "") -> None:
            q = filter_text.strip().lower()
            controls: List[ft.Control] = []
            for code, label in LANGUAGE_OPTIONS:
                if q and q not in label.lower() and q not in code.lower():
                    continue
                cb = checkbox_map.get(code)
                if cb is None:
                    cb = ft.Checkbox(
                        label=f"{label} ({code})",
                        value=(code in temp_selected),
                        active_color=YT_RED,
                        on_change=lambda ev, c=code: (
                            temp_selected.add(c)
                            if ev.control.value
                            else temp_selected.discard(c)
                        ),
                    )
                    checkbox_map[code] = cb
                else:
                    cb.value = code in temp_selected
                controls.append(cb)
            list_column.controls = controls

        search_box = ft.TextField(
            label="Filter languages...",
            prefix_icon=ft.Icons.SEARCH,
            border_radius=10,
            on_change=lambda ev: (rebuild_list(ev.control.value or ""), self.page.update()),
        )
        rebuild_list()

        def clear_all(_ev: Any) -> None:
            temp_selected.clear()
            for cb in checkbox_map.values():
                cb.value = False
            self.page.update()

        def select_done(_ev: Any) -> None:
            self.selected_languages = [
                code for code, _ in LANGUAGE_OPTIONS if code in temp_selected
            ]
            self.page.pop_dialog()
            self._refresh_language_chips(update_ui=True)

        dialog = ft.AlertDialog(
            modal=True,
            title=ft.Text("Select Search Languages"),
            content=ft.Column(
                tight=True,
                width=380,
                spacing=10,
                controls=[
                    ft.Text(
                        "Pick one or more languages, or clear all to search every language.",
                        size=12,
                    ),
                    search_box,
                    list_column,
                ],
            ),
            actions=[
                ft.TextButton("Clear (Any Language)", on_click=clear_all),
                ft.TextButton("Cancel", on_click=lambda _: self.page.pop_dialog()),
                ft.FilledButton(
                    "Done",
                    style=ft.ButtonStyle(bgcolor=YT_RED, color="#FFFFFF"),
                    on_click=select_done,
                ),
            ],
        )
        self.page.show_dialog(dialog)

    def refresh_api_profiles(self, update_ui: bool = True) -> None:
        try:
            self.profiles = self.key_store.list_profiles()
        except ApiKeyStoreError as exc:
            self.profiles = []
            self._append_log(f"[ERROR] Failed to read saved API key profiles: {exc}")

        options = [
            ft.DropdownOption(key=p.name, text=p.display_label())
            for p in self.profiles
        ]
        self.profile_dropdown.options = options
        if self.profiles:
            active = next((p for p in self.profiles if p.is_active), self.profiles[0])
            self.profile_dropdown.value = active.name
            self.remove_key_btn.disabled = False
        else:
            self.profile_dropdown.value = None
            self.remove_key_btn.disabled = True

        if update_ui:
            self.page.update()

    def _resolve_current_api_key_silent(self) -> str:
        if self.onetime_switch.value:
            return (self.onetime_field.value or "").strip()
        selected = self.profile_dropdown.value
        if not selected:
            return ""
        try:
            return self.key_store.get_api_key(selected)
        except ApiKeyStoreError:
            return ""

    def _render_quota_snapshot(self, snap: QuotaSnapshot) -> None:
        used = snap.effective_general_used
        limit = max(1, snap.general_limit)
        ratio = min(1.0, max(0.0, used / limit))
        self.quota_bar.value = ratio
        if snap.general_exhausted or ratio >= 0.95:
            self.quota_bar.color = YT_RED
        elif ratio >= 0.75:
            self.quota_bar.color = "#FFB300"
        else:
            self.quota_bar.color = "#2BA640"

        self.quota_count_text.value = f"{used:,} / {limit:,}"
        key_selected = bool(snap.key_fingerprint)
        if not key_selected:
            self.quota_sub_text.value = (
                f"No API key selected • {limit:,} daily general limit • Search bucket: 0 / {snap.search_limit}"
            )
        else:
            status_tag = "EXHAUSTED" if snap.general_exhausted else f"{snap.general_remaining:,} left"
            self.quota_sub_text.value = (
                f"{status_tag} ({snap.pacific_date} PT) • Search bucket: "
                f"{snap.effective_search_used} / {snap.search_limit}"
            )

    def _refresh_quota_display(self, update_ui: bool = True) -> None:
        api_key = self._resolve_current_api_key_silent()
        snap = self.quota_tracker.get_snapshot(api_key)
        self._render_quota_snapshot(snap)
        if update_ui:
            self.page.update()

    def _on_onetime_key_change(self, _e: Any) -> None:
        self._refresh_quota_display(update_ui=True)

    def _on_reset_quota_clicked(self, _e: Any) -> None:
        api_key = self._resolve_current_api_key_silent()
        if not api_key:
            self._show_error_dialog(
                "No API Key Selected",
                "Select a saved API key profile or paste a one-time API key first.",
            )
            return
        snap = self.quota_tracker.reset_key(api_key)
        self._render_quota_snapshot(snap)
        self._append_log(
            f"[INFO] Reset local daily quota counter for active key ({snap.effective_general_used:,} / {snap.general_limit:,})."
        )
        self.page.update()

    def refresh_checkpoints(self, update_ui: bool = True) -> None:
        self.checkpoints = self.checkpoint_store.list_summaries()
        self.checkpoint_dropdown.options = [
            ft.DropdownOption(key=cp.job_id, text=cp.display_label())
            for cp in self.checkpoints
        ]
        if self.checkpoints:
            if not self.checkpoint_dropdown.value or not any(
                cp.job_id == self.checkpoint_dropdown.value for cp in self.checkpoints
            ):
                self.checkpoint_dropdown.value = self.checkpoints[0].job_id
            self.resume_container.visible = True
            self.resume_btn.disabled = self.is_running
            self.discard_checkpoint_btn.disabled = self.is_running
        else:
            self.checkpoint_dropdown.value = None
            self.resume_container.visible = False
        if update_ui:
            self.page.update()

    def _on_discard_checkpoint(self, _e: Any) -> None:
        job_id = self.checkpoint_dropdown.value
        if not job_id or self.is_running:
            return
        self.checkpoint_store.delete(job_id)
        self._append_log(f"[INFO] Discarded saved checkpoint '{job_id}'.")
        self.refresh_checkpoints(update_ui=True)

    def _on_stop_run(self, _e: Any) -> None:
        if self._cancel_event is not None and not self._cancel_event.is_set():
            self._cancel_event.set()
            self.stop_btn.disabled = True
            self.status_text.value = "Stopping and saving checkpoint..."
            self._append_log("[INFO] Stop requested — saving progress so you can resume later...")
            self.page.update()

    def _on_profile_selected(self, _e: Any) -> None:
        selected = self.profile_dropdown.value
        if not selected:
            return
        try:
            self.key_store.set_active_profile(selected)
            self.refresh_api_profiles(update_ui=False)
            self._refresh_quota_display(update_ui=True)
            self._append_log(f"[INFO] Active API key switched to '{selected}'.")
        except ApiKeyStoreError as exc:
            self._show_error_dialog("Profile Selection Failed", str(exc))

    def _on_toggle_onetime(self, _e: Any) -> None:
        use_onetime = bool(self.onetime_switch.value)
        self.onetime_field.disabled = not use_onetime
        self.profile_dropdown.disabled = use_onetime
        self._refresh_quota_display(update_ui=True)

    def _open_add_key_dialog(self, _e: Any) -> None:
        name_input = ft.TextField(
            label="Profile Name",
            hint_text="e.g. Marketing Team Key",
            border_radius=10,
            autofocus=True,
        )
        key_input = ft.TextField(
            label="YouTube Data API v3 Key",
            password=True,
            can_reveal_password=True,
            border_radius=10,
        )
        error_label = ft.Text("", color=ft.Colors.ERROR, size=12, visible=False)

        def save_clicked(_ev: Any) -> None:
            try:
                saved = self.key_store.add_or_update_profile(
                    name=name_input.value or "",
                    api_key=key_input.value or "",
                    set_active=True,
                )
                self.page.pop_dialog()
                self.onetime_switch.value = False
                self._on_toggle_onetime(None)
                self.refresh_api_profiles(update_ui=False)
                self._refresh_quota_display(update_ui=True)
                self._append_log(
                    f"[INFO] Saved API key profile '{saved.name}' ({saved.masked_key}) in OS credential vault."
                )
                self.page.show_dialog(
                    ft.SnackBar(ft.Text(f"Saved API key profile '{saved.name}'."))
                )
            except ApiKeyStoreError as exc:
                error_label.value = str(exc)
                error_label.visible = True
                self.page.update()

        dialog = ft.AlertDialog(
            modal=True,
            title=ft.Text("Add / Update YouTube API Key"),
            content=ft.Column(
                tight=True,
                width=430,
                spacing=10,
                controls=[
                    ft.Text(
                        "Stored securely in your OS Credential Vault. "
                        "Save multiple keys to switch if one hits its daily quota.",
                        size=12,
                    ),
                    name_input,
                    key_input,
                    error_label,
                ],
            ),
            actions=[
                ft.TextButton("Cancel", on_click=lambda _: self.page.pop_dialog()),
                ft.FilledButton(
                    "Save Key",
                    style=ft.ButtonStyle(bgcolor=YT_RED, color="#FFFFFF"),
                    on_click=save_clicked,
                ),
            ],
        )
        self.page.show_dialog(dialog)

    def _open_remove_key_dialog(self, _e: Any) -> None:
        selected = self.profile_dropdown.value
        if not selected:
            return

        def confirm_remove(_ev: Any) -> None:
            try:
                new_active = self.key_store.remove_profile(selected)
                self.page.pop_dialog()
                self.refresh_api_profiles(update_ui=False)
                self._refresh_quota_display(update_ui=True)
                msg = f"Removed API key profile '{selected}'."
                if new_active:
                    msg += f" Active profile is now '{new_active}'."
                self._append_log(f"[INFO] {msg}")
                self.page.show_dialog(ft.SnackBar(ft.Text(msg)))
            except ApiKeyStoreError as exc:
                self.page.pop_dialog()
                self._show_error_dialog("Remove Key Failed", str(exc))

        dialog = ft.AlertDialog(
            modal=True,
            title=ft.Text("Remove Saved API Key?"),
            content=ft.Text(
                f"Delete '{selected}' from your saved profiles and OS Credential Vault?"
            ),
            actions=[
                ft.TextButton("Cancel", on_click=lambda _: self.page.pop_dialog()),
                ft.FilledButton(
                    "Remove",
                    style=ft.ButtonStyle(bgcolor=YT_RED, color="#FFFFFF"),
                    on_click=confirm_remove,
                ),
            ],
        )
        self.page.show_dialog(dialog)

    async def _pick_txt_file_path(self, dialog_title: str) -> Optional[str]:
        initial_dir = resolve_existing_directory(self.output_dir_field.value)
        if not getattr(self.page, "web", False):
            try:
                return await asyncio.to_thread(_native_pick_txt_file, initial_dir, dialog_title)
            except Exception as exc:
                self._append_log(f"[WARNING] Native file picker fallback to Flet: {exc}")

        files = await self.file_picker.pick_files(
            dialog_title=dialog_title,
            initial_directory=initial_dir,
            allowed_extensions=["txt"],
            file_type=ft.FilePickerFileType.CUSTOM,
        )
        if files and files[0].path:
            return files[0].path
        return None

    async def _load_txt_into_field(
        self, target_field: ft.TextField, dialog_title: str
    ) -> None:
        try:
            chosen_path = await self._pick_txt_file_path(dialog_title)
            if chosen_path:
                target_field.value = Path(chosen_path).read_text(encoding="utf-8")
                self.page.update()
        except Exception as exc:
            self._append_log(f"[ERROR] Failed selecting file: {exc}")
            self._show_error_dialog("Could Not Read File", str(exc))

    async def _pick_keywords_file(self, _e: Any) -> None:
        await self._load_txt_into_field(self.keywords_field, "Select Keywords .txt File")

    async def _pick_channels_file(self, _e: Any) -> None:
        await self._load_txt_into_field(self.channels_field, "Select Channels .txt File")

    async def _pick_videos_file(self, _e: Any) -> None:
        await self._load_txt_into_field(
            self.videos_channels_field, "Select Channels .txt File"
        )

    async def _pick_output_dir(self, _e: Any) -> None:
        initial_dir = resolve_existing_directory(self.output_dir_field.value)
        chosen: Optional[str] = None
        try:
            if not getattr(self.page, "web", False):
                try:
                    chosen = await asyncio.to_thread(
                        _native_pick_directory, initial_dir, "Select Destination Folder"
                    )
                except Exception as exc:
                    self._append_log(f"[WARNING] Native folder picker fallback to Flet: {exc}")
                    chosen = await self.file_picker.get_directory_path(
                        dialog_title="Select Destination Folder",
                        initial_directory=initial_dir,
                    )
            else:
                chosen = await self.file_picker.get_directory_path(
                    dialog_title="Select Destination Folder",
                    initial_directory=initial_dir,
                )
        except Exception as exc:
            self._append_log(f"[ERROR] Could not open folder selector: {exc}")
            self._show_error_dialog("Folder Selector Error", str(exc))
            return

        if chosen:
            self.output_dir_field.value = chosen
            self.page.update()

    def _on_output_name_change(self, _e: Any) -> None:
        raw = (self.output_name_field.value or "").strip()
        if not raw:
            self.filename_preview.value = (
                "Timestamp added automatically — existing files are never overwritten."
            )
        else:
            clean = raw[:-4] if raw.lower().endswith(".csv") else raw
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            self.filename_preview.value = f"Will save as: {clean}_{stamp}.csv"
        self.page.update()

    def _parse_int(
        self, raw_value: Optional[str], label: str, allow_blank: bool = False
    ) -> Optional[int]:
        stripped = (raw_value or "").strip()
        if not stripped:
            if allow_blank:
                return None
            raise ConfigError(f"Please enter a whole number for '{label}'.")
        try:
            num = int(stripped)
        except ValueError as exc:
            raise ConfigError(f"'{label}' must be a whole number (got '{stripped}').") from exc
        if num < 0:
            raise ConfigError(f"'{label}' cannot be negative.")
        return num

    def _resolve_api_key_for_run(self) -> str:
        if self.onetime_switch.value:
            key = (self.onetime_field.value or "").strip()
            if not key:
                raise ConfigError(
                    "One-time API key mode is enabled — please paste your YouTube API key."
                )
            return key
        selected = self.profile_dropdown.value
        if not selected:
            raise ConfigError(
                "No YouTube API key selected. Click '+ Add / Update Key' to save one, "
                "or turn on 'Use a one-time API key'."
            )
        try:
            return self.key_store.get_api_key(selected)
        except ApiKeyStoreError as exc:
            raise ConfigError(str(exc)) from exc

    def _collect_run_params(self) -> Dict[str, Any]:
        api_key = self._resolve_api_key_for_run()
        output_dir_str = (self.output_dir_field.value or "").strip()
        if not output_dir_str:
            raise ConfigError(
                "Please select or enter a Destination Folder before starting extraction."
            )
        output_name_str = (self.output_name_field.value or "").strip()
        if not output_name_str:
            raise ConfigError(
                "Please enter a New Output File Name before starting extraction."
            )
        output_csv, audit_path = resolve_output_paths(
            output_dir=output_dir_str,
            output_name=output_name_str,
            input_fn=lambda _: "",
            include_audit=bool(self.audit_report_checkbox.value),
        )

        if self.active_mode == "keywords":
            queries = parse_user_entries(self.keywords_field.value or "")
            if not queries:
                raise ConfigError("Please enter at least one search keyword (or load a .txt file).")
            min_subs = self._parse_int(self.kw_min_subs_field.value, "Min Subscribers")
            max_subs = self._parse_int(self.kw_max_subs_field.value, "Max Subscribers")
            if min_subs is not None and max_subs is not None and min_subs > max_subs:
                raise ConfigError("Min Subscribers cannot be greater than Max Subscribers.")
            max_pages = self._parse_int(self.kw_pages_field.value, "Pages / Keyword")
            if max_pages is not None and max_pages < 1:
                raise ConfigError("Pages / Keyword must be at least 1.")
            max_videos = self._parse_int(
                self.kw_max_videos_field.value, "Max Videos / Channel", allow_blank=True
            )
            niche_raw = parse_user_entries(self.kw_niche_field.value or "")
            return {
                "mode": "keywords",
                "api_key": api_key,
                "output_csv": output_csv,
                "audit_path": audit_path,
                "queries": queries,
                "country": (self.kw_country_field.value or "").strip().upper(),
                "languages": list(self.selected_languages),
                "max_pages": max_pages,
                "min_subs": min_subs,
                "max_subs": max_subs,
                "max_videos": max_videos,
                "niche_keywords": {k.lower() for k in niche_raw} if niche_raw else None,
                "enrich_contacts": bool(self.enrich_contacts_checkbox.value),
            }

        if self.active_mode == "videos":
            channels = parse_channel_entries(self.videos_channels_field.value or "")
            if not channels:
                raise ConfigError(
                    "Please enter at least one YouTube @handle, channel URL, or UC... ID."
                )
            max_videos = self._parse_int(
                self.videos_max_videos_field.value, "Max Videos / Channel", allow_blank=True
            )
            sort_by = (self.videos_sort_dropdown.value or "views").strip()
            return {
                "mode": "videos",
                "api_key": api_key,
                "output_csv": output_csv,
                "audit_path": audit_path,
                "channels": channels,
                "sort_by": sort_by if sort_by in ("views", "date") else "views",
                "max_videos": max_videos,
            }

        channels = parse_channel_entries(self.channels_field.value or "")
        if not channels:
            raise ConfigError(
                "Please enter at least one YouTube @handle, channel URL, or UC... ID."
            )
        apply_filters = bool(self.ch_apply_filters.value)
        if apply_filters:
            min_subs = self._parse_int(self.ch_min_subs_field.value, "Min Subscribers")
            max_subs = self._parse_int(self.ch_max_subs_field.value, "Max Subscribers")
            if min_subs is not None and max_subs is not None and min_subs > max_subs:
                raise ConfigError("Min Subscribers cannot be greater than Max Subscribers.")
        else:
            min_subs = self._parse_int(
                self.ch_min_subs_field.value, "Min Subscribers", allow_blank=True
            )
            max_subs = self._parse_int(
                self.ch_max_subs_field.value, "Max Subscribers", allow_blank=True
            )
            if min_subs is None:
                min_subs = 0
            if max_subs is None:
                max_subs = 0
        max_videos = self._parse_int(
            self.ch_max_videos_field.value, "Max Videos / Channel", allow_blank=True
        )
        niche_raw = parse_user_entries(self.ch_niche_field.value or "")
        return {
            "mode": "channels",
            "api_key": api_key,
            "output_csv": output_csv,
            "audit_path": audit_path,
            "channels": channels,
            "apply_filters": apply_filters,
            "country": (self.ch_country_field.value or "").strip().upper(),
            "min_subs": min_subs,
            "max_subs": max_subs,
            "max_videos": max_videos,
            "niche_keywords": {k.lower() for k in niche_raw} if niche_raw else None,
            "enrich_contacts": bool(self.enrich_contacts_checkbox.value),
        }

    @staticmethod
    def _execute_scrape(
        params: Dict[str, Any],
        quota_tracker: Optional[QuotaTracker] = None,
        checkpoint_store: Optional[CheckpointStore] = None,
        on_quota_update: Optional[Any] = None,
        on_progress: Optional[Any] = None,
        cancel_event: Optional[threading.Event] = None,
        resume_state: Optional[Dict[str, Any]] = None,
        key_store: Optional[ApiKeyStore] = None,
        auto_cycle_keys: bool = False,
        on_key_switched: Optional[Any] = None,
    ) -> Dict[str, Any]:
        output_csv: Path = params["output_csv"]
        audit_path: Optional[Path] = params.get("audit_path")
        include_audit = audit_path is not None

        if resume_state is not None:
            state = resume_state
            mode = str(state.get("mode", "channels"))
        elif params["mode"] == "keywords":
            mode = "keywords"
            state = discovery_main.build_discovery_initial_state(
                queries=params["queries"],
                languages=params.get("languages") or [],
                country=params["country"],
                max_pages=params["max_pages"],
                output_dir=str(output_csv.parent),
                base_output_name=params.get("base_output_name") or output_csv.stem,
                include_audit=include_audit,
                min_subs=params["min_subs"],
                max_subs=params["max_subs"],
                max_videos=params["max_videos"],
                niche_keywords=params["niche_keywords"],
                enrich_contacts=params.get("enrich_contacts", False),
            )
        elif params["mode"] == "videos":
            mode = "videos"
            state = extract_channel_videos.build_video_extract_initial_state(
                raw_inputs=params["channels"],
                output_dir=str(output_csv.parent),
                base_output_name=params.get("base_output_name") or output_csv.stem,
                include_audit=include_audit,
                sort_by=params.get("sort_by", "views"),
                max_videos=params.get("max_videos"),
            )
        else:
            mode = "channels"
            state = analyze_target_creators.build_targeted_initial_state(
                raw_inputs=params["channels"],
                output_dir=str(output_csv.parent),
                base_output_name=params.get("base_output_name") or output_csv.stem,
                include_audit=include_audit,
                apply_filters=params["apply_filters"],
                country=params["country"],
                min_subs=params["min_subs"],
                max_subs=params["max_subs"],
                max_videos=params["max_videos"],
                niche_keywords=params["niche_keywords"],
                enrich_contacts=params.get("enrich_contacts", False),
            )

        def _run_once(
            key_val: str,
            job_state: Dict[str, Any],
            csv_p: Path,
            aud_p: Optional[Path],
        ) -> Dict[str, Any]:
            youtube = build_youtube_client(key_val)
            with quota_runtime_scope(
                quota_tracker,
                key_val,
                on_update=on_quota_update,
                cancel_event=cancel_event,
            ):
                if mode == "keywords":
                    return discovery_main.run_discovery_job(
                        youtube=youtube,
                        state=job_state,
                        output_csv=csv_p,
                        audit_path=aud_p,
                        checkpoint_store=checkpoint_store,
                        script_name="gui_app.py (discovery)",
                        on_progress=on_progress,
                    )
                if mode == "videos":
                    return extract_channel_videos.run_extract_videos_job(
                        youtube=youtube,
                        state=job_state,
                        output_csv=csv_p,
                        audit_path=aud_p,
                        checkpoint_store=checkpoint_store,
                        script_name="gui_app.py (videos)",
                        on_progress=on_progress,
                    )
                return analyze_target_creators.run_targeted_job(
                    youtube=youtube,
                    state=job_state,
                    output_csv=csv_p,
                    audit_path=aud_p,
                    checkpoint_store=checkpoint_store,
                    script_name="gui_app.py (targeted)",
                    on_progress=on_progress,
                )

        return run_with_auto_key_cycling(
            state=state,
            run_once_fn=_run_once,
            initial_api_key=params["api_key"],
            output_dir=output_csv.parent,
            base_output_name=state.get("base_output_name") or output_csv.stem,
            include_audit=include_audit,
            quota_tracker=quota_tracker,
            key_store=key_store,
            auto_cycle_keys=auto_cycle_keys,
            initial_output_csv=output_csv,
            initial_audit_path=audit_path,
            on_key_switched=on_key_switched,
        )

    def _collect_resume_params(self) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        job_id = self.checkpoint_dropdown.value
        if not job_id:
            raise ConfigError("Please select a saved checkpoint to resume.")
        state = self.checkpoint_store.load(job_id)
        api_key = self._resolve_api_key_for_run()

        output_dir_str = (self.output_dir_field.value or "").strip() or str(
            state.get("output_dir") or ""
        )
        output_name_str = (self.output_name_field.value or "").strip() or str(
            state.get("base_output_name") or job_id
        )
        include_audit = bool(
            self.audit_report_checkbox.value or state.get("include_audit", False)
        )
        output_csv, audit_path = resolve_output_paths(
            output_dir=output_dir_str,
            output_name=output_name_str,
            input_fn=lambda _: "",
            include_audit=include_audit,
        )
        params = {
            "mode": state.get("mode", "channels"),
            "api_key": api_key,
            "output_csv": output_csv,
            "audit_path": audit_path,
            "base_output_name": output_name_str,
        }
        return params, state

    async def _on_start_run(self, _e: Any) -> None:
        if self.is_running:
            return
        try:
            params = self._collect_run_params()
            params["base_output_name"] = (self.output_name_field.value or "").strip()
        except ScraperError as exc:
            self._append_log(f"[WARNING] Input validation failed: {exc}")
            self._show_error_dialog("Check Your Inputs", str(exc))
            return
        except Exception as exc:
            self._append_log(f"[ERROR] Failed preparing extraction: {exc}")
            self._show_error_dialog("Unexpected Input Error", str(exc))
            return

        target_count = (
            len(params["queries"])
            if params["mode"] == "keywords"
            else len(params["channels"])
        )
        target_label = "keyword(s)" if params["mode"] == "keywords" else "channel entry/entries"
        await self._run_extraction_flow(
            params=params,
            resume_state=None,
            start_log=f"[INFO] Starting {params['mode']} extraction ({target_count} {target_label}) -> {params['output_csv']}",
            clear_name_after=True,
        )

    async def _on_resume_checkpoint(self, _e: Any) -> None:
        if self.is_running:
            return
        try:
            params, state = self._collect_resume_params()
        except ScraperError as exc:
            self._append_log(f"[WARNING] Cannot resume checkpoint: {exc}")
            self._show_error_dialog("Check Your Inputs", str(exc))
            return
        except Exception as exc:
            self._append_log(f"[ERROR] Failed loading checkpoint: {exc}")
            self._show_error_dialog("Resume Failed", str(exc))
            return

        await self._run_extraction_flow(
            params=params,
            resume_state=state,
            start_log=(
                f"[INFO] Resuming '{state.get('job_id')}' ({state.get('completed_count', 0)} done, "
                f"{state.get('remaining_count', 0)} remaining) -> {params['output_csv']}"
            ),
            clear_name_after=False,
        )

    async def _run_extraction_flow(
        self,
        params: Dict[str, Any],
        resume_state: Optional[Dict[str, Any]],
        start_log: str,
        clear_name_after: bool,
    ) -> None:
        auto_cycle = bool(self.auto_cycle_keys_switch.value)
        snap = self.quota_tracker.get_snapshot(params["api_key"])
        if snap.general_exhausted:
            has_backup = False
            if auto_cycle:
                for p in self.profiles:
                    try:
                        k = self.key_store.get_api_key(p.name)
                        if self.quota_tracker.can_consume(k, bucket="general", units=1):
                            has_backup = True
                            break
                    except ApiKeyStoreError:
                        continue
            if not has_backup:
                self._show_error_dialog(
                    "API Key Quota Exhausted",
                    f"All available API key quota is exhausted for today "
                    f"({snap.effective_general_used:,} / {snap.general_limit:,}, resets midnight Pacific Time).\n\n"
                    "Add another API key profile or paste a new one-time API key to continue.",
                )
                return

        self._cancel_event = threading.Event()
        self.is_running = True
        self.run_btn.disabled = True
        self.stop_btn.visible = True
        self.stop_btn.disabled = False
        self.resume_btn.disabled = True
        self.discard_checkpoint_btn.disabled = True
        self.open_csv_btn.disabled = True
        self.open_folder_btn.disabled = True
        self.progress_bar.visible = True
        self.status_text.value = "Extracting YouTube creator data..."
        self._append_log(start_log)
        self.page.update()

        def on_quota_update(new_snap: QuotaSnapshot) -> None:
            self.quota_queue.put(new_snap)

        def on_progress(done_count: int, remaining_count: int) -> None:
            self.progress_queue.put((done_count, remaining_count))

        def on_key_switched(label: str, _new_key: str, new_snap: QuotaSnapshot) -> None:
            self.quota_queue.put(new_snap)
            self.key_switch_queue.put(label)

        worker_task = asyncio.create_task(
            asyncio.to_thread(
                self._execute_scrape,
                params,
                self.quota_tracker,
                self.checkpoint_store,
                on_quota_update,
                on_progress,
                self._cancel_event,
                resume_state,
                self.key_store,
                auto_cycle,
                on_key_switched,
            )
        )
        while not worker_task.done():
            self._drain_live_queues()
            await asyncio.sleep(0.15)
        self._drain_live_queues()

        self.is_running = False
        self._cancel_event = None
        self.progress_bar.visible = False
        self.run_btn.disabled = False
        self.stop_btn.visible = False
        self.stop_btn.disabled = False

        try:
            summary = worker_task.result()
        except Exception as exc:
            err_log = write_error_log(
                output_dir=params["output_csv"].parent,
                base_name=params.get("base_output_name") or params["output_csv"].stem,
                summary=str(exc),
                exc=exc,
                extra_details={"mode": params.get("mode", "")},
            )
            self.status_text.value = "Error occurred (see error log)."
            self._append_log(f"[ERROR] {exc}")
            if err_log is not None:
                self._append_log(f"[ERROR] Detailed error log saved -> {err_log}")
            self.refresh_api_profiles(update_ui=False)
            self._refresh_quota_display(update_ui=False)
            self.refresh_checkpoints(update_ui=True)
            log_note = f"\n\nError log saved to:\n{err_log}" if err_log else ""
            self._show_error_dialog("Extraction Error", f"{exc}{log_note}")
            return

        creators: List[Dict[str, Any]] = summary["creators"]
        csv_path: Optional[Path] = summary.get("csv_path")
        error_log_path: Optional[Path] = summary.get("error_log_path")
        if csv_path is not None and csv_path.exists():
            self.last_csv_path = csv_path
            self.last_output_dir = csv_path.parent
            self.open_csv_btn.disabled = False
            self.open_folder_btn.disabled = False
            self._append_log(f"[INFO] Saved CSV -> {csv_path}")
        if summary.get("audit_path") is not None:
            self._append_log(f"[INFO] Saved audit report -> {summary['audit_path']}")
        if error_log_path is not None:
            self._append_log(f"[ERROR] Error report saved -> {error_log_path}")

        run_mode = summary.get("mode", params.get("mode", "channels"))
        self._populate_results_table(creators[:25], mode=run_mode)
        self.refresh_api_profiles(update_ui=False)
        self._refresh_quota_display(update_ui=False)
        self.refresh_checkpoints(update_ui=False)

        status = summary.get("status", "completed")
        item_word = "video" if run_mode == "videos" else "creator"
        item_label = "Videos" if run_mode == "videos" else "Creators"
        cycled_profiles = summary.get("cycled_profiles") or []
        cycled_line = (
            f"\nAPI keys cycled during run: {', '.join(cycled_profiles)}"
            if cycled_profiles
            else ""
        )
        err_log_line = (
            f"\n\nError log saved to:\n{error_log_path}"
            if error_log_path is not None
            else ""
        )

        if status in {"paused_quota", "paused_user", "paused_error"}:
            done_cnt = summary.get("completed_count", len(creators))
            rem_cnt = summary.get("remaining_count", 0)
            self.status_text.value = (
                f"Paused ({done_cnt} done, {rem_cnt} left) — checkpoint saved."
            )
            self._append_log(
                f"[WARNING] {summary.get('stop_reason', 'Run paused.')} "
                f"Checkpoint saved: {summary.get('checkpoint_id')}"
            )
            self.page.update()

            if status == "paused_quota":
                title = "Quota Limit Reached — Progress Saved"
                hint = (
                    "All available API key quota has finished for today. "
                    "Add/select another API key (or wait until midnight Pacific Time) and click 'Resume Selected'."
                )
            elif status == "paused_error":
                title = "Run Paused After Error — Progress Saved"
                hint = (
                    "Your completed progress and checkpoint were saved before stopping. "
                    "Review the error log, fix the issue if needed, and click 'Resume Selected' to continue."
                )
            else:
                title = "Run Paused — Progress Saved"
                hint = "Click 'Resume Selected' anytime to continue from where you left off."

            csv_line = (
                f"\nPartial CSV saved to:\n{csv_path}"
                if csv_path is not None
                else "\nNo channels had completed before stopping."
            )
            actions: List[ft.Control] = [
                ft.TextButton("Close", on_click=lambda _: self.page.pop_dialog())
            ]
            if csv_path is not None:
                actions.append(
                    ft.FilledButton(
                        "Open Partial CSV",
                        style=ft.ButtonStyle(bgcolor=YT_RED, color="#FFFFFF"),
                        on_click=lambda _: (
                            self.page.pop_dialog(),
                            self._open_last_csv(None),
                        ),
                    )
                )
            self.page.show_dialog(
                ft.AlertDialog(
                    title=ft.Text(title),
                    content=ft.Text(
                        f"{summary.get('stop_reason', '')}\n\n"
                        f"Channels completed: {done_cnt}\n"
                        f"Remaining queued: {rem_cnt}\n"
                        f"{item_label} exported so far: {len(creators)}"
                        f"{cycled_line}{csv_line}{err_log_line}\n\n{hint}"
                    ),
                    actions=actions,
                )
            )
            return

        self.status_text.value = f"Done — exported {len(creators)} {item_word}(s)."
        if clear_name_after:
            self.output_name_field.value = ""
            self._on_output_name_change(None)
        self.page.update()

        audit_line = (
            f"\n\nAudit report saved to:\n{summary['audit_path']}"
            if summary["audit_path"] is not None
            else ""
        )
        unresolved_samples = summary.get("unresolved_samples") or []
        unresolved_hint = ""
        if unresolved_samples:
            sample_lines = "\n".join(
                f"  • {item.get('input', '')}: {item.get('reason', '')}"
                for item in unresolved_samples
            )
            unresolved_hint = f"\n\nSample unresolved inputs:\n{sample_lines}"
        self.page.show_dialog(
            ft.AlertDialog(
                title=ft.Text("Extraction Complete"),
                content=ft.Text(
                    f"{item_label} exported: {len(creators)}\n"
                    f"Skipped by filters: {summary['skipped_count']}\n"
                    f"Unresolved inputs: {summary['unresolved_count']}\n"
                    f"Errors recorded: {summary['error_count']}\n"
                    f"API units used: {summary['search_calls']} search + {summary['unit_calls']} general"
                    f"{cycled_line}\n\n"
                    f"CSV saved to:\n{csv_path}{audit_line}{err_log_line}{unresolved_hint}"
                ),
                actions=[
                    ft.TextButton("Close", on_click=lambda _: self.page.pop_dialog()),
                    ft.FilledButton(
                        "Open CSV",
                        style=ft.ButtonStyle(bgcolor=YT_RED, color="#FFFFFF"),
                        on_click=lambda _: (
                            self.page.pop_dialog(),
                            self._open_last_csv(None),
                        ),
                    ),
                ],
            )
        )

    def _populate_results_table(
        self, rows: List[Dict[str, Any]], mode: str = "channels"
    ) -> None:
        if mode == "videos":
            self.results_table.columns = [
                ft.DataColumn(ft.Text("Channel Name")),
                ft.DataColumn(ft.Text("Video Title")),
                ft.DataColumn(ft.Text("Published Date")),
                ft.DataColumn(ft.Text("Views"), numeric=True),
                ft.DataColumn(ft.Text("Likes"), numeric=True),
                ft.DataColumn(ft.Text("Comments"), numeric=True),
                ft.DataColumn(ft.Text("Duration")),
            ]
            table_rows: List[ft.DataRow] = []
            for row in rows:
                views = row.get("Views", 0)
                likes = row.get("Likes", "N/A")
                comments = row.get("Comments", "N/A")
                table_rows.append(
                    ft.DataRow(
                        cells=[
                            ft.DataCell(ft.Text(str(row.get("Channel Name", ""))[:24])),
                            ft.DataCell(ft.Text(str(row.get("Video Title", ""))[:42])),
                            ft.DataCell(ft.Text(str(row.get("Published Date", ""))[:10])),
                            ft.DataCell(
                                ft.Text(f"{views:,}" if isinstance(views, int) else str(views))
                            ),
                            ft.DataCell(
                                ft.Text(f"{likes:,}" if isinstance(likes, int) else str(likes))
                            ),
                            ft.DataCell(
                                ft.Text(
                                    f"{comments:,}" if isinstance(comments, int) else str(comments)
                                )
                            ),
                            ft.DataCell(ft.Text(str(row.get("Duration", "")))),
                        ]
                    )
                )
        else:
            self.results_table.columns = [
                ft.DataColumn(ft.Text("Channel")),
                ft.DataColumn(ft.Text("Country")),
                ft.DataColumn(ft.Text("Subscribers"), numeric=True),
                ft.DataColumn(ft.Text("Recent Long-Form Avg"), numeric=True),
                ft.DataColumn(ft.Text("Emails")),
                ft.DataColumn(ft.Text("Sponsors")),
                ft.DataColumn(ft.Text("Status")),
            ]
            table_rows = []
            for row in rows:
                subs = row.get("Subscribers", "")
                subs_str = f"{subs:,}" if isinstance(subs, int) else str(subs)
                avg_views = row.get("Recent 50 Long-Form - Top 10 Average Views", 0)
                avg_str = f"{avg_views:,}" if isinstance(avg_views, int) else str(avg_views)
                emails = str(row.get("Contact Emails", ""))
                sponsors = str(row.get("Sponsorship", ""))
                table_rows.append(
                    ft.DataRow(
                        cells=[
                            ft.DataCell(ft.Text(str(row.get("Channel Name", ""))[:32])),
                            ft.DataCell(ft.Text(str(row.get("Country", "")))),
                            ft.DataCell(ft.Text(subs_str)),
                            ft.DataCell(ft.Text(avg_str)),
                            ft.DataCell(ft.Text(emails[:34])),
                            ft.DataCell(ft.Text(sponsors[:30])),
                            ft.DataCell(ft.Text(str(row.get("Scan Status", "")))),
                        ]
                    )
                )
        self.results_table.rows = table_rows
        self.results_container.visible = bool(table_rows)

    def _drain_live_queues(self) -> None:
        changed = False
        while True:
            try:
                line = self.log_queue.get_nowait()
            except queue.Empty:
                break
            self._append_log(line, update_ui=False)
            changed = True

        latest_snap: Optional[QuotaSnapshot] = None
        while True:
            try:
                latest_snap = self.quota_queue.get_nowait()
            except queue.Empty:
                break
        if latest_snap is not None:
            self._render_quota_snapshot(latest_snap)
            changed = True

        latest_prog: Optional[Tuple[int, int]] = None
        while True:
            try:
                latest_prog = self.progress_queue.get_nowait()
            except queue.Empty:
                break
        if latest_prog is not None:
            done_cnt, rem_cnt = latest_prog
            self.status_text.value = (
                f"Extracting... {done_cnt:,} done, {rem_cnt:,} remaining"
            )
            changed = True

        latest_label: Optional[str] = None
        while True:
            try:
                latest_label = self.key_switch_queue.get_nowait()
            except queue.Empty:
                break
        if latest_label is not None and latest_label != "Active Key":
            self.refresh_api_profiles(update_ui=False)
            changed = True

        if changed:
            self.page.update()

    def _drain_log_queue(self) -> None:
        self._drain_live_queues()

    def _append_log(self, line: str, update_ui: bool = True) -> None:
        pal = self._palette()
        color = (
            "#FF4E45"
            if "[ERROR]" in line
            else ("#FFB300" if "[WARNING]" in line else pal["text_primary"])
        )
        self.log_list.controls.append(
            ft.Text(line, size=12, font_family="Consolas", color=color, selectable=True)
        )
        if len(self.log_list.controls) > 500:
            del self.log_list.controls[:-500]
        if update_ui:
            self.page.update()

    def _schedule_startup_update_check(self) -> None:
        """Schedule a silent background GitHub release check if running inside an event loop."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        loop.create_task(self._check_for_updates_on_startup())

    async def _check_for_updates_on_startup(self) -> None:
        await asyncio.sleep(1.2)
        if self._update_check_in_progress or self.is_running:
            return
        await self._check_for_updates_flow(manual=False)

    def _on_check_updates_click(self, _e: Any) -> None:
        if self._update_check_in_progress:
            return
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(self._check_for_updates_flow(manual=True))
        except RuntimeError:
            result = check_for_github_update(
                current_version=APP_VERSION,
                owner=GITHUB_OWNER,
                repo=GITHUB_REPO,
                exe_asset_name=EXE_ASSET_NAME,
                checksum_asset_name=CHECKSUM_ASSET_NAME,
                ignore_skipped=True,
                prefs_store=self.updater_prefs,
            )
            self._handle_update_check_result(result, manual=True)

    async def _check_for_updates_flow(self, manual: bool) -> None:
        if self._update_check_in_progress:
            return
        self._update_check_in_progress = True
        if manual:
            self.check_updates_btn.disabled = True
            self.check_updates_btn.content = "Checking..."
            self.page.update()
        try:
            result = await asyncio.to_thread(
                check_for_github_update,
                APP_VERSION,
                GITHUB_OWNER,
                GITHUB_REPO,
                EXE_ASSET_NAME,
                CHECKSUM_ASSET_NAME,
                manual,
                self.updater_prefs,
            )
        finally:
            self._update_check_in_progress = False
            if manual:
                self.check_updates_btn.disabled = False
                self.check_updates_btn.content = f"Check Updates (v{APP_VERSION})"
                self.page.update()

        self._handle_update_check_result(result, manual=manual)

    def _handle_update_check_result(self, result: UpdateCheckResult, manual: bool) -> None:
        if result.has_update:
            self._append_log(
                f"Update available on GitHub: v{result.latest_version} (installed v{result.current_version})."
            )
            self._show_update_available_dialog(result)
            return

        if not manual:
            return

        if result.status == "up_to_date":
            extra = (
                f"\n\n{result.release_notes}"
                if result.release_notes and "No GitHub Releases" in result.release_notes
                else ""
            )
            self._show_update_status_dialog(
                "You're Up to Date",
                f"You are running the latest version (v{APP_VERSION}).{extra}",
                result.release_url,
            )
        else:
            self._show_update_status_dialog(
                "Update Check Failed",
                (
                    f"Could not check GitHub for updates:\n{result.error_message}\n\n"
                    "You can keep using the current version normally without updating."
                ),
                result.release_url,
            )

    def _show_update_status_dialog(self, title: str, message: str, release_url: str) -> None:
        def open_releases(_e: Any) -> None:
            if release_url:
                webbrowser.open(release_url)
            self.page.pop_dialog()

        self.page.show_dialog(
            ft.AlertDialog(
                modal=True,
                title=ft.Text(title),
                content=ft.Text(message, selectable=True),
                actions=[
                    ft.TextButton("Open GitHub Releases", on_click=open_releases),
                    ft.FilledButton(
                        "OK",
                        style=ft.ButtonStyle(bgcolor=YT_RED, color="#FFFFFF"),
                        on_click=lambda _: self.page.pop_dialog(),
                    ),
                ],
            )
        )

    def _show_update_available_dialog(self, result: UpdateCheckResult) -> None:
        pal = self._palette()
        size_mb = (
            f" ({result.asset_size / (1024 * 1024):.1f} MB)"
            if result.asset_size > 0
            else ""
        )
        notes_text = result.release_notes or "Bug fixes and improvements."
        frozen = is_frozen_executable()

        progress_bar = ft.ProgressBar(
            value=0,
            color=YT_RED,
            bgcolor=pal["elevated"],
            visible=False,
        )
        status_label = ft.Text(
            "",
            size=12,
            color=pal["text_secondary"],
            visible=False,
        )
        not_now_btn = ft.TextButton("Not Now")
        skip_btn = ft.TextButton("Skip This Version")
        update_btn = ft.FilledButton(
            f"Update & Restart{size_mb}" if frozen else "Open Release Page",
            icon=ft.Icons.DOWNLOAD if frozen else ft.Icons.OPEN_IN_NEW,
            style=ft.ButtonStyle(bgcolor=YT_RED, color="#FFFFFF"),
        )

        def close_not_now(_e: Any) -> None:
            self.page.pop_dialog()

        def skip_version(_e: Any) -> None:
            self.updater_prefs.set_skipped_version(result.latest_version)
            self._append_log(
                f"Skipped update prompt for v{result.latest_version}. You can still update anytime via Check Updates."
            )
            self.page.pop_dialog()

        async def perform_self_update() -> None:
            current_exe = get_current_executable_path()
            if current_exe is None:
                if result.release_url:
                    webbrowser.open(result.release_url)
                self.page.pop_dialog()
                return

            update_btn.disabled = True
            skip_btn.disabled = True
            not_now_btn.disabled = True
            progress_bar.visible = True
            progress_bar.value = None
            status_label.visible = True
            status_label.value = f"Downloading v{result.latest_version} from GitHub..."
            self.page.update()

            download_queue: "queue.Queue[Tuple[int, int]]" = queue.Queue()
            staged_exe = Path(tempfile.gettempdir()) / f"{current_exe.stem}.update_new.exe"

            def on_dl_progress(done: int, total: int) -> None:
                download_queue.put((done, total))

            task = asyncio.create_task(
                asyncio.to_thread(
                    download_and_verify_update,
                    result.download_url,
                    staged_exe,
                    None,
                    result.checksum_url or None,
                    result.asset_name or EXE_ASSET_NAME,
                    on_dl_progress,
                )
            )
            while not task.done():
                latest_prog: Optional[Tuple[int, int]] = None
                while True:
                    try:
                        latest_prog = download_queue.get_nowait()
                    except queue.Empty:
                        break
                if latest_prog is not None:
                    done_bytes, total_bytes = latest_prog
                    if total_bytes > 0:
                        progress_bar.value = min(done_bytes / total_bytes, 1.0)
                        status_label.value = (
                            f"Downloading v{result.latest_version}: "
                            f"{done_bytes / (1024 * 1024):.1f} / {total_bytes / (1024 * 1024):.1f} MB"
                        )
                    else:
                        status_label.value = (
                            f"Downloading v{result.latest_version}: "
                            f"{done_bytes / (1024 * 1024):.1f} MB"
                        )
                    self.page.update()
                await asyncio.sleep(0.1)

            try:
                verified_path = task.result()
            except Exception as exc:
                update_btn.disabled = False
                skip_btn.disabled = False
                not_now_btn.disabled = False
                progress_bar.visible = False
                status_label.color = "#FF4E45"
                status_label.value = f"Update failed: {exc}. Your current app is unchanged."
                self.page.update()
                return

            progress_bar.value = 1.0
            status_label.value = "Update verified! Restarting into the new version..."
            self.page.update()
            launch_windows_self_replace_and_restart(current_exe, verified_path)
            await asyncio.sleep(0.25)
            try:
                await self.page.window.destroy()
            except Exception:
                try:
                    await self.page.window.close()
                except Exception:
                    pass
            await asyncio.sleep(0.1)
            os._exit(0)

        def on_update_click(_e: Any) -> None:
            if not frozen:
                if result.release_url:
                    webbrowser.open(result.release_url)
                self.page.pop_dialog()
                return
            try:
                loop = asyncio.get_running_loop()
                loop.create_task(perform_self_update())
            except RuntimeError:
                if result.release_url:
                    webbrowser.open(result.release_url)
                self.page.pop_dialog()

        not_now_btn.on_click = close_not_now
        skip_btn.on_click = skip_version
        update_btn.on_click = on_update_click

        source_note = (
            ""
            if frozen
            else "\n\nRunning from Python source: pull latest changes on GitHub or download the .exe from Releases."
        )

        self.page.show_dialog(
            ft.AlertDialog(
                modal=True,
                title=ft.Text(f"Update Available: v{result.latest_version}"),
                content=ft.Container(
                    width=480,
                    content=ft.Column(
                        tight=True,
                        spacing=10,
                        controls=[
                            ft.Text(
                                f"Installed: v{result.current_version}  ->  Latest: v{result.latest_version}",
                                weight=ft.FontWeight.W_600,
                            ),
                            ft.Text(
                                "Updating is optional — click 'Not Now' to keep using your current version."
                                + source_note,
                                size=12,
                                color=pal["text_secondary"],
                            ),
                            ft.Container(
                                padding=ft.Padding.all(10),
                                border_radius=8,
                                bgcolor=pal["elevated"],
                                border=ft.Border.all(1, pal["border"]),
                                height=140,
                                content=ft.Column(
                                    scroll=ft.ScrollMode.AUTO,
                                    controls=[ft.Text(notes_text, size=12, selectable=True)],
                                ),
                            ),
                            progress_bar,
                            status_label,
                        ],
                    ),
                ),
                actions=[skip_btn, not_now_btn, update_btn],
            )
        )

    def _show_error_dialog(self, title: str, message: str) -> None:
        self.page.show_dialog(
            ft.AlertDialog(
                modal=True,
                title=ft.Text(title),
                content=ft.Text(message, selectable=True),
                actions=[
                    ft.FilledButton(
                        "OK",
                        style=ft.ButtonStyle(bgcolor=YT_RED, color="#FFFFFF"),
                        on_click=lambda _: self.page.pop_dialog(),
                    )
                ],
            )
        )

    def _open_last_csv(self, _e: Any) -> None:
        if self.last_csv_path and self.last_csv_path.exists():
            open_path_in_os(self.last_csv_path)

    def _open_last_folder(self, _e: Any) -> None:
        if self.last_output_dir and self.last_output_dir.exists():
            open_path_in_os(self.last_output_dir)


def main(page: ft.Page) -> None:
    page.data = YouTubeMarketingApp(page)


if __name__ == "__main__":
    ft.run(main, assets_dir=str(ASSETS_DIR))
