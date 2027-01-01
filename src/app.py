from __future__ import annotations

import json
import queue
import re
import shutil
import sqlite3
import sys
import threading
import time
import tkinter as tk
import tkinter.font as tkfont
import traceback
import webbrowser
from collections.abc import Callable
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from tkinterdnd2 import COPY, DND_FILES, Tk as DndTk
from tkinterdnd2.TkinterDnD import DnDEvent

from platformdirs import user_data_dir, user_downloads_dir

from .app_config import (
    OUTPUT_LOG_ENABLED_SETTING,
    OUTPUT_LOG_PATH_SETTING,
    USENET_AUTO_OPEN_BROWSER_SETTING,
    AppConfiguration,
    reset_application_settings,
    setting_is_enabled as _setting_is_enabled,
)
from .app_info import (
    GITHUB_REPOSITORY_URL,
    LatestRelease,
    ReleaseAsset,
    UpdateCheckError,
    __version__ as APP_VERSION,
    fetch_latest_release_details,
    is_newer_version,
    platform_release_asset,
)
from .app_events import (
    AccountInfoLoadedEvent,
    ApiKeyCheckEvent,
    ApiKeyErrorEvent,
    BackgroundEvent,
    HostsErrorEvent,
    HostsLoadedEvent,
    LogEvent,
    ProgressEvent,
    RefreshEvent,
    StartupApiKeyProblemEvent,
    StartupUpdateEvent,
    StatusEvent,
    UpdateCheckEvent,
    UpdateDownloadedEvent,
    UpdateDownloadFailedEvent,
    UpdateProgressEvent,
    UsenetUploadFinishedEvent,
    WorkerDoneEvent,
)
from .account_info import parse_account_info
from .deepbrid_client import DeepbridClient, DeepbridError, safe_filename
from .link_utils import extract_http_links, extract_supported_links, supported_link_status
from .queue_store import QueueItem, QueueStore
from .queue_runner import QueueRunner
from .queue_table import (
    COLUMN_LABELS as QUEUE_COLUMN_LABELS,
    COLUMN_MIN_WIDTHS as QUEUE_COLUMN_MIN_WIDTHS,
    COLUMN_WIDTHS as QUEUE_COLUMN_WIDTHS,
    COLUMN_ORDER,
    QueueTableView,
    format_bytes,
    format_duration,
    format_item_eta,
    progress_indicator_values,
    size_verification_label,
    sort_queue_item,
)
from .queue_types import QueueSource, QueueStatus
from .nzb_upload_dialog import NzbUploadDialog
from .settings_dialog import SettingsDialog
from .usenet_finder_dialog import (
    HOST_COLUMNS,
    HOST_COLUMN_LABELS,
    HOST_COLUMN_MIN_WIDTHS,
    UsenetFinderDialog,
    load_table_column_layout,
    load_table_column_widths,
    save_table_column_layout,
)
from .table_column_menu import show_column_context_menu
from .usenet_browser import UsenetBrowserSession
from .usenet_finder import (
    UsenetFinderClient,
    UsenetFinderError,
    is_valid_finder_link,
)
from .usenet_finder_state import (
    CACHE_DURATION_SETTING,
    DEFAULT_CACHE_DURATION_HOURS,
    HIDE_AUXILIARY_FILES_SETTING,
    UsenetFinderState,
    valid_cache_duration_hours,
)
from .secure_store import SecureStorageError, SecureStore
from .single_instance import acquire_single_instance
from .startup_manager import StartupConfigurationError, StartupManager
from .update_manager import UpdateInstallError, download_update_asset, launch_update_helper


def resolve_app_path(*relative_parts: str) -> Path:
    base_dir = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
    return base_dir.joinpath(*relative_parts)


IS_FROZEN = bool(getattr(sys, "frozen", False))
RESOURCE_ROOT = resolve_app_path()
PROJECT_ROOT = Path(sys.executable).resolve().parent if IS_FROZEN else Path(__file__).resolve().parent.parent
APP_DATA_DIR = Path(user_data_dir("Deepbrid Downloader", "Deepbrid")).expanduser()
OUTPUT_DIR = APP_DATA_DIR / "download"
DATABASE_PATH = APP_DATA_DIR / "queue.sqlite3"
USENET_BROWSER_PROFILE = APP_DATA_DIR / "usenet-browser-profile"
LEGACY_DATABASE_PATH = RESOURCE_ROOT / "src" / "database" / "deepbrid_downloader.sqlite3"
LEGACY_DATABASE_PATHS = (
    LEGACY_DATABASE_PATH,
    RESOURCE_ROOT / "src" / "deepbrid_downloader.sqlite3",
)
LEGACY_QUEUE_DATABASE_PATH = PROJECT_ROOT / "download" / "queue.sqlite3"
LEGACY_STORAGE_PATH = PROJECT_ROOT / "download"
LEGACY_ENV_PATH = PROJECT_ROOT / ".env"
INPUT_PATH = PROJECT_ROOT / "input_links.txt"
README_PATH = RESOURCE_ROOT / "README.md"
RELEASE_NOTES_PATH = RESOURCE_ROOT / "CHANGELOG.md"
LOG_PATH = LEGACY_STORAGE_PATH / "logs.txt"
IMAGE_ROOT = RESOURCE_ROOT / "src" / "img"
ICON_PATH = IMAGE_ROOT / "deepbrid-logo.png"
ICON_ICO_PATH = IMAGE_ROOT / "deepbrid-favicon.ico"
WORDMARK_PATH = IMAGE_ROOT / "deepbrid-wordmark.png"
WORDMARK_LIGHT_PATH = IMAGE_ROOT / "deepbrid-wordmark-light.png"
FILE_HOST_LOGO_LIGHT_PATH = IMAGE_ROOT / "file-host-links-light.png"
FILE_HOST_LOGO_DARK_PATH = IMAGE_ROOT / "file-host-links-dark.png"
TORRENT_LOGO_LIGHT_PATH = IMAGE_ROOT / "torrent-download-light.png"
TORRENT_LOGO_DARK_PATH = IMAGE_ROOT / "torrent-download-dark.png"
USENET_LOGO_LIGHT_PATH = IMAGE_ROOT / "usenet-globe-light.png"
USENET_LOGO_DARK_PATH = IMAGE_ROOT / "usenet-globe-dark.png"
FILE_HOST_LINKS_DRAFT_SETTING = "file_host_links_draft"
FILE_HOST_LINKS_DRAFT_PURPOSE = b"file-host-links-draft-v1"
FILE_HOST_LINKS_PLACEHOLDER = (
    "Examples:\n"
    "https://1fichier.com/?example\n"
    "https://rapidgator.net/file/example/archive.zip"
)
DEFAULT_COLUMNS = (
    "filename",
    "extension",
    "host",
    "size",
    "progress",
    "time_remaining",
    "eta",
    "verification",
)
API_KEY_DASHBOARD_URL = "https://www.deepbrid.com/devices"
DEEPBRID_DASHBOARD_URL = "https://www.deepbrid.com/dashboard"


def _filter_and_sort_host_rows(
    rows: list[tuple[str, str, str]],
    query: str,
    column: str,
    reverse: bool,
) -> list[tuple[str, str, str]]:
    column_index = {"host": 0, "availability": 1, "limit": 2}[column]
    normalized_query = query.casefold()
    matching_rows = (row for row in rows if normalized_query in row[0].casefold())
    return sorted(matching_rows, key=lambda row: row[column_index].casefold(), reverse=reverse)


def _parse_linked_image_badge(markdown_line: str) -> tuple[str, str] | None:
    match = re.fullmatch(r"\[!\[([^\]]+)\]\(([^)]+)\)\]\(([^)]+)\)", markdown_line.strip())
    if not match:
        return None
    return match.group(1), match.group(3)


def default_download_directory() -> Path:
    downloads = Path(user_downloads_dir()).expanduser()
    if downloads.is_dir():
        return downloads
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    return OUTPUT_DIR


class _ConsoleStream:
    encoding = "utf-8"
    errors = "replace"

    def __init__(self, log: Callable[[str], None]):
        self.log = log
        self.pending = ""
        self.lock = threading.Lock()

    def write(self, text: str) -> int:
        if not text:
            return 0
        with self.lock:
            lines = (self.pending + text).splitlines(keepends=True)
            self.pending = ""
            if lines and not lines[-1].endswith(("\n", "\r")):
                self.pending = lines.pop()
        for line in lines:
            self.log(line.rstrip("\r\n"))
        return len(text)

    def flush(self) -> None:
        with self.lock:
            pending = self.pending
            self.pending = ""
        if pending:
            self.log(pending)

    def isatty(self) -> bool:
        return False


def validate_api_key(api_key: str) -> str | None:
    return None if api_key.strip() else "Enter your Deepbrid API key first."


def validate_output_folder(folder: Path | str | None) -> str | None:
    if folder is None or not str(folder).strip():
        return "Choose a download folder before starting."
    folder = Path(folder).expanduser()
    if not folder.exists():
        return f"The download folder does not exist:\n{folder}\nChoose an existing folder or create it first."
    if not folder.is_dir():
        return f"The download location is not a folder:\n{folder}"
    return None


def smooth_rate(previous: float, sample: float, weight: float = 0.1) -> float:
    if sample <= 0:
        return previous
    if previous <= 0:
        return sample
    return previous * (1 - weight) + sample * weight


def redact_log_urls(contents: str) -> str:
    contents = re.sub(
        r"https?%3a%2f%2f[^\s&\"'<>]+",
        "<URL REDACTED>",
        contents,
        flags=re.IGNORECASE,
    )
    return re.sub(r"https?://[^\s\"'<>]+", "<URL REDACTED>", contents, flags=re.IGNORECASE)


def append_output_log_line(path: Path, timestamp: str, message: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as output:
        output.write(f"[{timestamp}] {redact_log_urls(message)}\n")


def redact_legacy_log_file() -> bool:
    if not LOG_PATH.exists():
        return True
    try:
        contents = LOG_PATH.read_text(encoding="utf-8", errors="replace")
        redacted = redact_log_urls(contents)
        if redacted != contents:
            LOG_PATH.write_text(redacted, encoding="utf-8")
        return True
    except OSError:
        return False


def migrate_legacy_database(source: Path, target: Path) -> None:
    if target.exists() or not source.exists():
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    source_connection = sqlite3.connect(source, timeout=30)
    target_connection = sqlite3.connect(target, timeout=30)
    try:
        source_connection.backup(target_connection)
        result = target_connection.execute("PRAGMA integrity_check").fetchone()
        if not result or result[0] != "ok":
            raise sqlite3.DatabaseError("Migrated database did not pass integrity_check.")
    except Exception:
        target_connection.close()
        source_connection.close()
        target.unlink(missing_ok=True)
        raise
    target_connection.close()
    source_connection.close()


def migrate_legacy_databases(
    target: Path = DATABASE_PATH,
    sources: tuple[Path, ...] = (*LEGACY_DATABASE_PATHS, LEGACY_QUEUE_DATABASE_PATH),
) -> None:
    if target.exists():
        return
    for source in sources:
        migrate_legacy_database(source, target)
        if target.exists():
            return


def remove_legacy_storage(output_directory: Path, selected_output: Path) -> bool:
    if not output_directory.exists():
        return True
    try:
        if selected_output.resolve() == output_directory.resolve():
            return False
        allowed_entries = {"queue.sqlite3", "logs.txt"}
        if any(path.name not in allowed_entries for path in output_directory.iterdir()):
            return False
        shutil.rmtree(output_directory)
        return True
    except OSError:
        return False


def read_legacy_api_key() -> str:
    if not LEGACY_ENV_PATH.exists():
        return ""
    for line in LEGACY_ENV_PATH.read_text(encoding="utf-8").splitlines():
        match = re.match(r"^\s*DEEPBRID_API_KEY\s*=\s*(.*?)\s*$", line)
        if match:
            return match.group(1).strip("\"'")
    return ""


def remove_legacy_env() -> None:
    if LEGACY_ENV_PATH.exists():
        LEGACY_ENV_PATH.unlink()


class DownloaderApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        migrate_legacy_databases()
        self.legacy_logs_redacted = redact_legacy_log_file()
        self.secure_store = SecureStore(DATABASE_PATH)
        config = AppConfiguration.load(
            self.secure_store,
            COLUMN_ORDER,
            DEFAULT_COLUMNS,
            default_download_directory,
            read_legacy_api_key,
            remove_legacy_env,
            lambda: PROJECT_ROOT / "deepbrid-output.log",
        )
        self.auto_check_updates = tk.BooleanVar(master=root, value=config.auto_check_updates)
        self.auto_start_downloads = tk.BooleanVar(master=root, value=config.auto_start_downloads)
        self.startup_download_check_pending = True
        self.api_key_problem_shown = False
        self.store = QueueStore(DATABASE_PATH, self.secure_store)
        self.secure_storage_error = config.secure_storage_error
        self.events: queue.Queue[BackgroundEvent] = queue.Queue()
        self.stop_event = threading.Event()
        self.worker: threading.Thread | None = None
        self._queue_active = False
        self.active_cancel_events: dict[int, threading.Event] = {}
        self.api_key = tk.StringVar(value=config.api_key)
        self.usenet_browser = UsenetBrowserSession(
            USENET_BROWSER_PROFILE,
            log=self._log,
        )
        self.startup_manager = StartupManager(project_root=PROJECT_ROOT)
        self.status_text = tk.StringVar(value="Ready")
        self.progress_value = tk.DoubleVar(value=0)
        self.queue_progress_text = tk.StringVar(value="Queue: 0/0 files (0%)")
        self.total_eta_text = tk.StringVar(value="Total remaining: calculating")
        self.item_speeds: dict[int, float] = {}
        self.item_status_messages: dict[int, str] = {}
        self.progress_indicator_values: dict[str, tuple[float | None, str]] = {}
        self.progress_indicator_canvases: dict[str, tk.Canvas] = {}
        self._progress_indicator_layout_pending = False
        self.average_transfer_speed = 0.0
        self.last_eta_refresh = time.monotonic()
        self.sort_column = "filename"
        self.sort_reverse = False
        self._last_saved_priority_order: tuple[int, ...] | None = None
        self.visible_columns = config.visible_columns
        self.column_order = config.column_order
        self.column_widths = config.column_widths
        self.output_dir = config.output_dir
        self.output_dir_text = tk.StringVar(value=str(self.output_dir))
        self.hosts = config.hosts
        self.host_limits: dict[str, str] = {}
        self._hosts_refreshing = False
        self.hosts_popup: tk.Toplevel | None = None
        self.hosts_popup_table: ttk.Treeview | None = None
        self.usenet_finder_dialog: UsenetFinderDialog | None = None
        self.settings_dialog: SettingsDialog | None = None
        self.file_host_links_dialog: tk.Misc | None = None
        self.nzb_upload_dialog: NzbUploadDialog | None = None
        self.torrent_tab_built = False
        self.file_host_links_input: tk.Text | None = None
        self.file_host_links_placeholder: tk.Label | None = None
        self.file_host_links_save_after: str | None = None
        self.file_host_status_button: ttk.Button | None = None
        self.file_host_confirm_button: ttk.Button | None = None
        self._hosts_popup_update = None
        self.console_visible = False
        self.dark_theme = config.dark_theme
        self.usenet_finder_cache_duration_hours = config.usenet_finder_cache_duration_hours
        self.usenet_finder_hide_auxiliary_files = (
            config.usenet_finder_hide_auxiliary_files
        )
        self.usenet_auto_open_browser_for_link_renewal = (
            config.usenet_auto_open_browser_for_link_renewal
        )
        self.append_output_log_enabled = config.append_output_log_enabled
        self.append_output_log_path = tk.StringVar(
            master=root,
            value=str(config.append_output_log_path or ""),
        )
        self._output_log_error_reported = False
        self.key_save_after: str | None = None
        self.closing = False

        self._build_ui()
        self._install_console_capture()
        self._log(f"Deepbrid Downloader {APP_VERSION} started.")
        self._set_window_icon()
        self.api_key.trace_add("write", self._schedule_key_save)
        if self.hosts:
            self._apply_host_statuses(self.hosts)
        self._import_input_file()
        self._refresh_rows()
        self._save_visible_queue_order()
        if remove_legacy_storage(LEGACY_STORAGE_PATH, self.output_dir):
            self._log("Migrated legacy queue data and removed the old download folder.")
        elif LEGACY_STORAGE_PATH.exists():
            self._log("The old download folder contains user files or is selected as the output; it was retained.")
        self.root.protocol("WM_DELETE_WINDOW", self._close)
        self.root.after(1000, self._process_events)
        self._apply_theme()
        if self.secure_storage_error:
            self._log(f"Secure API-key storage unavailable: {self.secure_storage_error}")
        if not self.legacy_logs_redacted:
            self._log("Could not redact URLs from the existing log file; check that it is writable.")
        self._refresh_hosts()
        self.root.after_idle(self._check_api_key_on_startup)
        self.root.after_idle(self._check_for_updates_on_startup)

    def _build_ui(self) -> None:
        self.root.title("Deepbrid Downloader")
        self.root.geometry("1100x620")
        self.root.minsize(800, 450)

        main = ttk.Frame(self.root, padding=12)
        main.pack(fill="both", expand=True)
        main.columnconfigure(0, weight=0)
        main.columnconfigure(1, weight=1)
        main.rowconfigure(1, weight=1)

        self.brand_logo_light = tk.PhotoImage(file=str(WORDMARK_LIGHT_PATH))
        self.brand_logo_dark = tk.PhotoImage(file=str(WORDMARK_PATH))
        self.brand_header = ttk.Frame(main)
        self.brand_header.grid(row=0, column=0, sticky="w", padx=(0, 18))
        self.brand_logo_label = ttk.Label(self.brand_header, image=self.brand_logo_light)
        self.brand_logo_label.grid(row=0, column=0, rowspan=2, sticky="w")
        self.brand_title_primary = ttk.Label(
            self.brand_header,
            font=("Segoe UI", 10, "bold"),
        )
        self.brand_title_primary.grid(row=0, column=1, sticky="sw", padx=(8, 0))
        self.brand_title_secondary = ttk.Label(self.brand_header)
        self.brand_title_secondary.grid(row=1, column=1, sticky="nw", padx=(8, 0))
        header_actions = ttk.Frame(main)
        header_actions.configure(padding=(0, 0, 0, 4))
        header_actions.grid(row=0, column=1, sticky="ne", pady=(0, 4))
        navigation_tab_rule = ttk.Frame(
            header_actions,
            style="NavigationTabRule.TFrame",
        )
        navigation_tab_rule.place(
            relx=0,
            rely=1,
            relwidth=1,
            y=4,
            anchor="sw",
            height=1,
        )
        self.queue_tab_button = ttk.Button(
            header_actions,
            text="Downloader",
            command=self._show_queue_tab,
        )
        self.queue_tab_button.pack(side="left", padx=(0, 8))
        self.add_links_button = ttk.Button(
            header_actions,
            text="Add file-host links",
            command=self._show_add_file_host_links_dialog,
        )
        self.add_links_button.pack(side="left", padx=(0, 8))
        self.add_torrent_button = ttk.Button(
            header_actions,
            text="Add .torrent",
            command=self._show_add_torrent_dialog,
        )
        self.add_torrent_button.pack(side="left", padx=(0, 8))
        self.add_nzb_button = ttk.Button(
            header_actions,
            text="Add .nzb",
            command=self._show_add_nzb_dialog,
        )
        self.add_nzb_button.pack(side="left", padx=(0, 8))
        self.usenet_finder_button = ttk.Button(
            header_actions,
            text="Find Usenet links",
            command=self._show_usenet_finder,
        )
        self.usenet_finder_button.pack(side="left", padx=(0, 8))
        self.settings_tab_button = ttk.Button(
            header_actions,
            text="Settings",
            command=self._show_settings,
        )
        self.settings_tab_button.pack(side="left", padx=(0, 8))
        self.navigation_buttons = {
            "queue": self.queue_tab_button,
            "file-host": self.add_links_button,
            "torrent": self.add_torrent_button,
            "nzb": self.add_nzb_button,
            "usenet": self.usenet_finder_button,
            "settings": self.settings_tab_button,
        }
        for button in self.navigation_buttons.values():
            button.configure(style="Navigation.TButton")

        self.view_host = ttk.Frame(main)
        self.view_host.grid(row=1, column=0, columnspan=2, sticky="nsew")
        self.view_host.columnconfigure(0, weight=1)
        self.view_host.rowconfigure(0, weight=1)
        self.queue_view = ttk.Frame(self.view_host)
        self.queue_view.grid(row=0, column=0, sticky="nsew")
        self.queue_view.columnconfigure(0, weight=1)
        self.queue_view.rowconfigure(1, weight=1)
        self.action_tab_views: dict[str, ttk.Frame] = {}
        self.active_tab = "queue"

        controls = ttk.Frame(self.queue_view)
        controls.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        self.start_button = ttk.Button(controls, text="Start", command=self._start)
        self.start_button.pack(side="left")
        self.stop_button = ttk.Button(
            controls,
            text="Pause",
            command=self._pause,
            state="disabled",
        )
        self.stop_button.pack(side="left", padx=(8, 0))
        self.theme_button = ttk.Button(
            controls,
            text="Dark mode" if not self.dark_theme else "Light mode",
            command=self._toggle_theme,
        )
        self.theme_button.pack(side="left", padx=(8, 0))
        self.account_info_button = ttk.Button(
            controls,
            text="Account info",
            command=self._show_account_info,
        )
        self.account_info_button.pack(side="left", padx=(8, 0))
        ttk.Label(controls, textvariable=self.status_text).pack(side="right")

        self.panes = ttk.Panedwindow(self.queue_view, orient="vertical")
        self.panes.grid(row=1, column=0, sticky="nsew")
        self.queue_table_view = QueueTableView(
            self,
            self.panes,
            self.visible_columns,
            self.column_widths,
        )
        self.table = self.queue_table_view.table
        self.column_labels = QUEUE_COLUMN_LABELS
        self.progress_indicator_values = self.queue_table_view.progress_indicator_values
        self.progress_indicator_canvases = self.queue_table_view.progress_indicator_canvases
        self._selection_anchor: str | None = None
        self.table.bind("<Button-1>", self._select_table_row)
        self.table.bind("<Control-a>", self._select_all_table_rows)
        self.table.bind(
            "<Button-2>" if sys.platform == "darwin" else "<Button-3>",
            self._show_link_menu,
            add="+",
        )
        self.table.bind("<Delete>", self._handle_remove_shortcut)
        self.table.bind("<KP_Delete>", self._handle_remove_shortcut)
        self.table.bind("<Control-c>", self._copy_original_link)
        if sys.platform == "darwin":
            self.table.bind("<Command-c>", self._copy_original_link)
        self.link_menu = tk.Menu(self.root, tearoff=False)
        self.link_menu.add_command(label="Copy original link", command=self._copy_original_link)
        self.link_menu.add_command(label="Copy Deepbrid link", command=self._copy_deepbrid_link)
        self.link_menu.add_command(label="Copy filename", command=self._copy_filename)
        self.link_menu.add_command(label="Disable link", command=self._toggle_link_enabled)
        self.link_menu.add_separator()
        self.link_menu.add_command(label="Retry link", command=self._retry_item)
        self.link_menu.add_command(label="Force re-download", command=self._force_redownload)
        self.link_menu.add_separator()
        self.link_menu.add_command(label="Remove link", command=self._remove_link)

        self.console_frame = ttk.Frame(self.panes)
        self.console_frame.columnconfigure(0, weight=1)
        self.console_frame.rowconfigure(0, weight=1)
        self.console = tk.Text(self.console_frame, height=8, wrap="word", state="disabled")
        self.console.grid(row=0, column=0, sticky="nsew")
        console_scrollbar = ttk.Scrollbar(self.console_frame, orient="vertical", command=self.console.yview)
        console_scrollbar.grid(row=0, column=1, sticky="ns")
        self.console.configure(yscrollcommand=console_scrollbar.set)

        bottom_row = ttk.Frame(self.queue_view)
        bottom_row.grid(row=2, column=0, sticky="ew", pady=(8, 0))
        self.console_button = ttk.Button(bottom_row, text="Show console", command=self._toggle_console)
        self.console_button.pack(side="left", padx=(0, 10))
        progress_frame = ttk.Frame(bottom_row)
        progress_frame.pack(side="left", fill="both", expand=True)
        progress_frame.columnconfigure(0, weight=1)
        summary_frame = ttk.Frame(progress_frame)
        summary_frame.grid(row=0, column=0, sticky="ew", pady=(0, 3))
        summary_frame.columnconfigure(1, weight=1)
        ttk.Label(summary_frame, textvariable=self.queue_progress_text, anchor="w").grid(
            row=0,
            column=0,
            sticky="w",
        )
        ttk.Label(summary_frame, textvariable=self.total_eta_text, anchor="e").grid(
            row=0,
            column=1,
            sticky="e",
        )
        self.progress = ttk.Progressbar(progress_frame, variable=self.progress_value, maximum=100)
        self.progress.grid(row=1, column=0, sticky="ew")
    def _create_action_tab_container(self, name: str) -> ttk.Frame:
        container = self.action_tab_views.get(name)
        if container is None or not container.winfo_exists():
            container = ttk.Frame(self.view_host)
            self.action_tab_views[name] = container
        self._show_action_tab(name, container)
        return container

    def _show_action_tab(self, name: str, container: tk.Misc) -> None:
        self.queue_view.grid_remove()
        for view in self.action_tab_views.values():
            view.grid_remove()
        container.grid(row=0, column=0, sticky="nsew")
        self.active_tab = name
        self._set_navigation_icon(name)

    def _show_queue_tab(self) -> None:
        self.queue_view.grid()
        for view in self.action_tab_views.values():
            view.grid_remove()
        self.active_tab = "queue"
        self._set_navigation_icon("queue")

    def _set_navigation_icon(self, name: str) -> None:
        if name in {"queue", "settings"}:
            image = self.brand_logo_dark if self.dark_theme else self.brand_logo_light
            self.brand_title_primary.grid_remove()
            self.brand_title_secondary.grid_remove()
        elif name in {"file-host", "torrent"}:
            logo_paths = {
                "file-host": (FILE_HOST_LOGO_LIGHT_PATH, FILE_HOST_LOGO_DARK_PATH),
                "torrent": (TORRENT_LOGO_LIGHT_PATH, TORRENT_LOGO_DARK_PATH),
            }
            light_path, dark_path = logo_paths[name]
            image = tk.PhotoImage(
                master=self.root,
                file=str(dark_path if self.dark_theme else light_path),
            )
            self.brand_title_primary.grid_remove()
            self.brand_title_secondary.grid_remove()
        else:
            image = tk.PhotoImage(
                master=self.root,
                file=str(
                    USENET_LOGO_DARK_PATH if self.dark_theme else USENET_LOGO_LIGHT_PATH
                ),
            )
            self.brand_title_primary.configure(text="USENET")
            self.brand_title_secondary.configure(
                text="DOWNLOAD FROM NZB" if name == "nzb" else "FINDER",
                foreground=self.theme_colors["accent"],
            )
            self.brand_title_primary.grid()
            self.brand_title_secondary.grid()
        self.brand_logo_label.configure(image=image)
        self.brand_logo_label.image = image
        for tab, button in self.navigation_buttons.items():
            button.configure(
                style="NavigationActive.TButton"
                if tab == name
                else "Navigation.TButton"
            )

    def _close_action_surface(self, surface: tk.Misc) -> None:
        if surface.master is getattr(self, "view_host", None):
            self._show_queue_tab()
        else:
            surface.destroy()

    def _import_input_file(self) -> None:
        if not INPUT_PATH.exists():
            return
        contents = INPUT_PATH.read_text(encoding="utf-8")
        links = extract_http_links(contents)
        if contents.strip() and not links:
            self._log("input_links.txt contains no valid HTTP/HTTPS links; it was retained for review.")
            return
        try:
            for link in links:
                host = supported_link_status(link, self.hosts) if self.hosts else None
                status, message = host or ("unknown", "Host status not loaded")
                self.store.add(link, status, message)
            INPUT_PATH.unlink()
        except Exception as error:
            self._log(f"Could not migrate input_links.txt into the encrypted queue: {error}")
            return
        self._log(f"Encrypted {len(links)} link(s) into SQLite and removed input_links.txt.")

    def _schedule_key_save(self, *_args: str) -> None:
        if self.key_save_after:
            self.root.after_cancel(self.key_save_after)
        self.key_save_after = self.root.after(800, self._persist_api_key)

    def _persist_api_key(self) -> bool:
        self.key_save_after = None
        key = self.api_key.get().strip()
        try:
            self.secure_store.save_api_key(key)
        except SecureStorageError as error:
            self.status_text.set("Could not securely save API key")
            self._log(str(error))
            return False
        self.status_text.set("API key saved securely" if key else "API key removed")
        self._log("API key encrypted in the SQLite database." if key else "Saved API key removed from the database.")
        return True

    def _show_add_file_host_links_dialog(self) -> None:
        tab = self.action_tab_views.get("file-host")
        if tab is not None and tab.winfo_exists():
            self.file_host_links_dialog = tab
            self._show_action_tab("file-host", tab)
            if self.file_host_links_input is not None:
                self.file_host_links_input.focus_set()
            return
        dialog = self._create_action_tab_container("file-host")
        self.file_host_links_dialog = dialog
        dialog.bind("<Destroy>", lambda event: self._file_host_dialog_destroyed(event, dialog), add="+")

        frame = ttk.Frame(dialog, padding=12)
        frame.pack(fill="both", expand=True)
        frame.rowconfigure(1, weight=1)
        frame.columnconfigure(0, weight=1)

        ttk.Label(
            frame,
            text="Paste supported file-host links or HTML containing links here. Your draft is saved automatically:",
        ).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 6))
        try:
            initial_draft = self.secure_store.get_encrypted_setting(
                FILE_HOST_LINKS_DRAFT_SETTING,
                FILE_HOST_LINKS_DRAFT_PURPOSE,
            ) or ""
        except (SecureStorageError, sqlite3.Error, OSError) as error:
            initial_draft = ""
            self.status_text.set("Could not load saved file-host links")
            self._log(f"Could not load the saved file-host link draft: {error}")

        links_area = ttk.Frame(frame)
        links_area.grid(row=1, column=0, columnspan=2, sticky="nsew")
        links_area.rowconfigure(0, weight=1)
        links_area.columnconfigure(0, weight=1)
        links_input = tk.Text(links_area, wrap="word", undo=True)
        self.file_host_links_input = links_input
        colors = self.theme_colors
        links_input.configure(
            background=colors["field"],
            foreground=colors["foreground"],
            insertbackground=colors["foreground"],
            selectbackground=colors["selection"],
            selectforeground=colors["foreground"],
        )
        links_input.grid(row=0, column=0, sticky="nsew")
        scrollbar = ttk.Scrollbar(links_area, orient="vertical", command=links_input.yview)
        scrollbar.grid(row=0, column=1, sticky="ns")
        links_input.configure(yscrollcommand=scrollbar.set)
        placeholder = tk.Label(
            links_area,
            text=FILE_HOST_LINKS_PLACEHOLDER,
            justify="left",
            anchor="nw",
            background=colors["field"],
            foreground=colors["disabled_foreground"],
            padx=4,
            pady=4,
        )
        self.file_host_links_placeholder = placeholder
        placeholder.place(x=8, y=8)
        placeholder.bind(
            "<Button-1>",
            lambda _event: self._focus_file_host_links_input(links_input, placeholder),
        )
        links_input.insert("1.0", initial_draft)
        links_input.edit_modified(False)
        if initial_draft:
            placeholder.place_forget()
        links_input.bind(
            "<<Modified>>",
            lambda event: self._file_host_links_modified(event, links_input, placeholder),
        )

        actions = ttk.Frame(frame)
        actions.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(10, 0))
        ttk.Button(
            actions,
            text="Cancel",
            command=lambda: self._close_file_host_links_dialog(dialog, links_input),
        ).pack(side="left")
        right_actions = ttk.Frame(actions)
        right_actions.pack(side="right")
        self.file_host_status_button = ttk.Button(
            right_actions,
            text="Host status",
            command=self._show_file_host_status,
        )
        self.file_host_status_button.pack(side="left")
        self.file_host_confirm_button = ttk.Button(
            right_actions,
            text="Add to queue",
            command=lambda: self._submit_file_host_links(dialog, links_input),
            state="normal" if self.hosts else "disabled",
        )
        self.file_host_confirm_button.pack(side="left", padx=(8, 0))
        self._update_file_host_dialog_controls()
        dialog.bind(
            "<Escape>",
            lambda _event: self._close_file_host_links_dialog(dialog, links_input),
        )
        links_input.focus_set()

    def _focus_file_host_links_input(
        self,
        links_input: tk.Text,
        placeholder: tk.Label,
    ) -> None:
        placeholder.place_forget()
        links_input.focus_set()

    def _file_host_links_modified(
        self,
        event: tk.Event,
        links_input: tk.Text,
        placeholder: tk.Label,
    ) -> None:
        if event.widget != links_input or not links_input.edit_modified():
            return
        links_input.edit_modified(False)
        if links_input.get("1.0", "end-1c"):
            placeholder.place_forget()
        else:
            placeholder.place(x=8, y=8)
        if self.file_host_links_save_after:
            self.root.after_cancel(self.file_host_links_save_after)
        self.file_host_links_save_after = self.root.after(
            300,
            lambda: self._persist_file_host_links_draft(links_input),
        )

    def _persist_file_host_links_draft(self, links_input: tk.Text | None = None) -> bool:
        save_after = getattr(self, "file_host_links_save_after", None)
        if save_after:
            try:
                self.root.after_cancel(save_after)
            except tk.TclError:
                pass
            self.file_host_links_save_after = None
        draft_input = links_input or getattr(self, "file_host_links_input", None)
        if draft_input is None:
            return True
        try:
            self.secure_store.set_encrypted_setting(
                FILE_HOST_LINKS_DRAFT_SETTING,
                draft_input.get("1.0", "end-1c"),
                FILE_HOST_LINKS_DRAFT_PURPOSE,
            )
        except (SecureStorageError, sqlite3.Error, OSError) as error:
            self.status_text.set("Could not save file-host links")
            self._log(f"Could not save the file-host link draft: {error}")
            return False
        return True

    def _close_file_host_links_dialog(
        self,
        dialog: tk.Misc,
        links_input: tk.Text,
    ) -> None:
        self._persist_file_host_links_draft(links_input)
        self._close_action_surface(dialog)

    def _submit_file_host_links(
        self,
        dialog: tk.Misc,
        links_input: tk.Text,
    ) -> None:
        self._persist_file_host_links_draft(links_input)
        self._add_link(links_input.get("1.0", "end").strip(), parent=dialog)

    def _show_file_host_status(self) -> None:
        self._refresh_hosts(show_popup=True)

    def _file_host_dialog_destroyed(self, event: tk.Event, dialog: tk.Misc) -> None:
        if event.widget != dialog or self.file_host_links_dialog is not dialog:
            return
        self.file_host_links_dialog = None
        self.file_host_links_input = None
        self.file_host_links_placeholder = None
        self.file_host_status_button = None
        self.file_host_confirm_button = None

    def _update_file_host_dialog_controls(self) -> None:
        confirm_button = getattr(self, "file_host_confirm_button", None)
        status_button = getattr(self, "file_host_status_button", None)
        if confirm_button is not None:
            confirm_button.configure(state="normal" if self.hosts else "disabled")
        if status_button is not None:
            status_button.configure(
                state="disabled" if getattr(self, "_hosts_refreshing", False) else "normal"
            )

    def _add_link(self, text: str | None = None, parent: tk.Misc | None = None) -> bool:
        if not self.hosts:
            messagebox.showerror(
                "Host list unavailable",
                "Refresh the supported-host list before adding links.",
                parent=parent or self.root,
            )
            return False
        if text is None:
            text = ""
        if not text:
            messagebox.showerror(
                "Links required",
                "Paste links or HTML containing links.",
                parent=parent or self.root,
            )
            return False
        links = extract_supported_links(text, self.hosts)
        if not links:
            messagebox.showinfo(
                "No supported links",
                "No links from supported Deepbrid hosts were found.",
                parent=parent or self.root,
            )
            return False
        added_count = sum(self.store.add(link, status, message) for link, status, message in links)
        duplicate_count = len(links) - added_count
        self.status_text.set(f"Added {added_count}; skipped {duplicate_count} duplicate(s)")
        self._log(f"Extracted {len(links)} supported link(s); added {added_count}, skipped {duplicate_count} duplicate(s).")
        if duplicate_count:
            messagebox.showwarning(
                "Duplicate links skipped",
                f"{duplicate_count} duplicate link(s) were already in the download queue and were skipped.",
                parent=parent or self.root,
            )
        self._refresh_rows()
        self._save_visible_queue_order()
        if parent is not None:
            self._close_action_surface(parent)
        return True

    def _show_add_nzb_dialog(self) -> None:
        container = self._create_action_tab_container("nzb")
        if self.nzb_upload_dialog is None:
            self.nzb_upload_dialog = NzbUploadDialog(self, container=container)
        else:
            self.nzb_upload_dialog.show()

    def _show_add_torrent_dialog(self) -> None:
        dialog = self._create_action_tab_container("torrent")
        if self.torrent_tab_built:
            return
        self.torrent_tab_built = True

        frame = ttk.Frame(dialog, padding=12)
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(1, weight=1)
        ttk.Label(
            frame,
            text="Choose or drop .torrent files to add them to the queue immediately.",
        ).grid(row=0, column=0, sticky="w")
        drop_zone = tk.Label(
            frame,
            text="Drop .torrent files or folders here",
            font=("Segoe UI", 12),
            relief="ridge",
            borderwidth=2,
            background=self.theme_colors["surface"],
            foreground=self.theme_colors["foreground"],
            padx=12,
            pady=18,
        )
        drop_zone.grid(row=1, column=0, sticky="nsew", pady=(8, 0))
        drop_zone.drop_target_register(DND_FILES)
        drop_zone.dnd_bind(
            "<<DropEnter>>",
            lambda _event: self._set_torrent_drop_highlight(drop_zone, True),
        )
        drop_zone.dnd_bind(
            "<<DropLeave>>",
            lambda _event: self._set_torrent_drop_highlight(drop_zone, False),
        )
        drop_zone.dnd_bind(
            "<<Drop>>",
            lambda event: self._handle_torrent_drop(event, dialog, drop_zone),
        )
        actions = ttk.Frame(frame)
        actions.grid(row=2, column=0, sticky="ew", pady=(12, 0))
        ttk.Button(
            actions,
            text="Cancel",
            command=lambda: self._close_action_surface(dialog),
        ).pack(side="left")
        right_actions = ttk.Frame(actions)
        right_actions.pack(side="right")
        ttk.Button(
            right_actions,
            text="Select torrents recursively from folder",
            command=lambda: self._choose_torrent_folder(dialog),
        ).pack(side="left")
        ttk.Button(
            right_actions,
            text="Select .torrent file(s)",
            command=lambda: self._choose_torrent_files(dialog),
        ).pack(side="left", padx=(8, 0))
        dialog.bind("<Escape>", lambda _event: self._close_action_surface(dialog))
        dialog.focus_set()

    def _set_torrent_drop_highlight(self, drop_zone: tk.Label, active: bool) -> str:
        drop_zone.configure(
            background=(
                self.theme_colors["accent"]
                if active
                else self.theme_colors["surface"]
            )
        )
        return COPY

    def _handle_torrent_drop(
        self,
        event: DnDEvent,
        dialog: tk.Misc,
        drop_zone: tk.Label,
    ) -> str:
        drop_zone.configure(background=self.theme_colors["surface"])
        try:
            dropped_paths = self.root.tk.splitlist(event.data)
            paths = self._torrent_paths_from_drop(dropped_paths)
        except (OSError, tk.TclError) as error:
            message = f"Could not read dropped torrent files: {error}"
            self.status_text.set("Could not read dropped torrent files")
            self._log(message)
            messagebox.showerror("Torrent drop failed", message, parent=dialog)
            return COPY
        if not paths:
            messagebox.showinfo(
                "No torrent files found",
                "Drop .torrent files or folders containing .torrent files.",
                parent=dialog,
            )
            return COPY
        self._close_action_surface(dialog)
        self._add_torrent_paths(paths)
        return COPY

    @staticmethod
    def _torrent_paths_from_drop(dropped_paths: tuple[str, ...]) -> list[Path]:
        torrent_paths: list[Path] = []
        for dropped_path in dropped_paths:
            path = Path(dropped_path)
            if path.is_dir():
                torrent_paths.extend(
                    candidate
                    for candidate in path.rglob("*")
                    if candidate.is_file() and candidate.suffix.casefold() == ".torrent"
                )
            elif path.is_file() and path.suffix.casefold() == ".torrent":
                torrent_paths.append(path)
        return sorted(
            torrent_paths,
            key=lambda path: (path.name.casefold(), str(path).casefold()),
        )

    def _choose_torrent_files(self, parent: tk.Misc) -> None:
        filenames = filedialog.askopenfilenames(
            parent=parent,
            title="Select .torrent files",
            filetypes=(("Torrent files", "*.torrent"),),
        )
        if filenames:
            self._close_action_surface(parent)
            self._add_torrent_paths([Path(filename) for filename in filenames])

    def _choose_torrent_folder(self, parent: tk.Misc) -> None:
        selected = filedialog.askdirectory(
            parent=parent,
            title="Select a folder containing .torrent files",
            mustexist=True,
        )
        if not selected:
            return
        self._close_action_surface(parent)
        self._add_torrent_folder(selected)

    def _add_torrent_folder(self, selected: str | None = None) -> None:
        if selected is None:
            selected = filedialog.askdirectory(
                parent=self.root,
                title="Select a folder containing .torrent files",
                mustexist=True,
            )
        if not selected:
            return
        try:
            paths = sorted(
                (
                    path
                    for path in Path(selected).rglob("*")
                    if path.is_file() and path.suffix.casefold() == ".torrent"
                ),
                key=lambda path: (path.name.casefold(), str(path).casefold()),
            )
        except OSError as error:
            message = f"Could not scan the selected torrent folder: {error}"
            self.status_text.set("Could not scan torrent folder")
            self._log(message)
            messagebox.showerror("Torrent folder unavailable", message, parent=self.root)
            return
        self._add_torrent_paths(paths)

    def _add_torrent_paths(self, paths: list[Path]) -> None:
        if not paths:
            messagebox.showinfo(
                "No torrent files found",
                "The selected folder does not contain any .torrent files.",
                parent=self.root,
            )
            return
        added_count = 0
        duplicate_count = 0
        invalid_count = 0
        file_errors: list[str] = []
        for path in paths:
            if path.suffix.casefold() != ".torrent":
                invalid_count += 1
                continue
            try:
                with path.open("rb") as torrent_file:
                    contents = torrent_file.read(5 * 1024 * 1024 + 1)
                if len(contents) > 5 * 1024 * 1024:
                    invalid_count += 1
                    file_errors.append(f"{path.name}: exceeds the 5 MiB upload limit")
                    continue
                if self.store.add_torrent_file(path.name, contents):
                    added_count += 1
                else:
                    duplicate_count += 1
            except (OSError, ValueError) as error:
                invalid_count += 1
                file_errors.append(f"{path.name}: {error}")
        if added_count:
            self._refresh_rows()
            self._save_visible_queue_order()
        message = (
            f"Added {added_count}; skipped {duplicate_count} duplicate(s) "
            f"and {invalid_count} invalid file(s)"
        )
        self.status_text.set(message)
        self._log(
            f"Added {added_count} torrent file(s) to the queue; skipped "
            f"{duplicate_count} duplicate(s) and {invalid_count} invalid file(s)."
        )
        if file_errors:
            messagebox.showwarning(
                "Some torrent files were not added",
                "\n".join(file_errors[:10]),
                parent=self.root,
            )

    def add_usenet_links(
        self,
        links: list[
            tuple[str, str]
            | tuple[str, str, int | None]
            | tuple[str, str, int | None, str, int]
        ],
        *,
        source_label: str = "Usenet Finder",
        source: QueueSource = QueueSource.USENET,
    ) -> tuple[int, int, int]:
        if source not in {QueueSource.USENET, QueueSource.NZB_UPLOAD}:
            raise ValueError(f"Unsupported Usenet link source: {source!r}")
        added_count = 0
        duplicate_count = 0
        invalid_count = 0
        for entry in links:
            link, filename = entry[:2]
            total = entry[2] if len(entry) >= 3 else None
            finder_result_token = entry[3] if len(entry) == 5 else None
            finder_file_index = entry[4] if len(entry) == 5 else None
            if not is_valid_finder_link(link):
                invalid_count += 1
                continue
            safe_name = safe_filename(filename, link, 0)
            if self.store.add(
                link,
                host_status="up",
                host_message=source_label,
                filename=safe_name,
                total=total,
                source=source,
                finder_result_token=finder_result_token,
                finder_file_index=finder_file_index,
            ):
                added_count += 1
            else:
                duplicate_count += 1
        if added_count:
            self._refresh_rows()
            self._save_visible_queue_order()
        item_description = (
            "Usenet Finder link(s)"
            if source_label == "Usenet Finder"
            else f"{source_label} file link(s)"
        )
        self._log(
            f"Added {added_count} {item_description} to the queue; skipped "
            f"{duplicate_count} duplicate(s) and {invalid_count} invalid link(s)."
        )
        if added_count and hasattr(self, "queue_view"):
            self._show_queue_tab()
        return added_count, duplicate_count, invalid_count

    def _refresh_usenet_download_link(self, item: QueueItem) -> str:
        if self.usenet_auto_open_browser_for_link_renewal:
            self.usenet_browser.open()
        token = item.finder_result_token
        file_index = item.finder_file_index
        if token is None or file_index is None:
            state = UsenetFinderState(self.secure_store)
            selected = state.load_last_selected_result()
            if selected is None:
                raise UsenetFinderError(
                    "No saved Finder result is available for this older queue item. "
                    "Open Usenet Finder, sign in, resolve the result again, and add the file."
                )
            token = selected[2]
            self._log(
                f"Queue item {item.id} has no saved Finder reference; checking the last "
                "resolved Finder result by file name."
            )

        package = UsenetFinderClient(self.usenet_browser).resolve(token)
        if file_index is None:
            matches = [
                index
                for index, file in enumerate(package.files)
                if safe_filename(file.name, file.link, item.id).casefold()
                == (item.filename or "").casefold()
            ]
            if len(matches) != 1:
                raise UsenetFinderError(
                    "Could not identify exactly one matching file in the saved Finder result. "
                    "Open Usenet Finder, resolve the correct result, and add the file again."
                )
            file_index = matches[0]
            self.store.update(
                item.id,
                finder_result_token=token,
                finder_file_index=file_index,
            )
        if file_index >= len(package.files):
            raise UsenetFinderError(
                "The resolved package no longer contains the queued file."
            )
        file = package.files[file_index]
        if not file.is_accessible:
            raise UsenetFinderError(
                f"The queued file is no longer accessible: {file.inaccessible or 'no link available'}."
            )
        return file.link

    def _refresh_hosts(self, show_popup: bool = False) -> None:
        if show_popup:
            self._show_hosts_popup(self.hosts, self.host_limits, None)
        if getattr(self, "_hosts_refreshing", False):
            return
        self._hosts_refreshing = True
        self._update_file_host_dialog_controls()
        self.status_text.set("Checking host availability...")
        api_key = self.api_key.get().strip()
        self.root.after_idle(
            lambda: threading.Thread(
                target=self._load_hosts,
                args=(api_key,),
                daemon=True,
            ).start()
        )

    def _load_hosts(self, api_key: str) -> None:
        try:
            hosts = DeepbridClient.fetch_hosts(api_key)
        except DeepbridError as error:
            self.events.put(HostsErrorEvent(str(error), error.status_code))
        else:
            limits = {}
            limits_error = None
            limits_error_status = None
            if api_key:
                try:
                    limits = DeepbridClient.fetch_host_limits(api_key)
                except DeepbridError as error:
                    limits_error = str(error)
                    limits_error_status = error.status_code
            self.events.put(HostsLoadedEvent(hosts, limits, limits_error, limits_error_status))

    def _show_hosts_popup(self, hosts: dict[str, str], limits: dict[str, str], limits_error: str | None) -> tk.Toplevel:
        if self.hosts_popup is not None:
            try:
                if self.hosts_popup.winfo_exists():
                    if self._hosts_popup_update is not None:
                        self._hosts_popup_update(hosts, limits, limits_error)
                    self.hosts_popup.deiconify()
                    self.hosts_popup.lift()
                    return self.hosts_popup
            except tk.TclError:
                pass
        popup = tk.Toplevel(self.root)
        popup.title("Deepbrid supported hosts")
        popup.geometry("620x500")
        popup.transient(self.root)
        frame = ttk.Frame(popup, padding=12)
        frame.pack(fill="both", expand=True)
        description = (
            "Host support and current status from Deepbrid. "
            "Daily remaining quota is shown when available."
        )
        ttk.Label(frame, text=description, wraplength=580).pack(anchor="w", pady=(0, 8))
        limits_message = ttk.Label(frame, wraplength=580)
        refresh_message = ttk.Label(frame, wraplength=580)
        if limits_error:
            limits_message.configure(text=f"Daily limits unavailable: {limits_error}")
            limits_message.pack(anchor="w", pady=(0, 8))
        search_row = ttk.Frame(frame)
        search_row.pack(fill="x", pady=(0, 8))
        ttk.Label(search_row, text="Search hosts").pack(side="left", padx=(0, 8))
        search_var = tk.StringVar(master=popup)
        search_entry = ttk.Entry(search_row, textvariable=search_var)
        search_entry.pack(side="left", fill="x", expand=True)
        table_frame = ttk.Frame(frame)
        table_frame.pack(fill="both", expand=True)
        table_frame.rowconfigure(0, weight=1)
        table_frame.columnconfigure(0, weight=1)
        table = ttk.Treeview(
            table_frame,
            columns=HOST_COLUMNS,
            show="headings",
        )
        host_rows: list[tuple[str, str, str]] = []
        sort_state = {"column": "host", "reverse": False}

        def render_rows() -> None:
            rows = _filter_and_sort_host_rows(
                host_rows,
                search_var.get(),
                sort_state["column"],
                sort_state["reverse"],
            )
            table.delete(*table.get_children())
            for row in rows:
                table.insert("", "end", values=row)

        def sort_by(column: str) -> None:
            if sort_state["column"] == column:
                sort_state["reverse"] = not sort_state["reverse"]
            else:
                sort_state["column"] = column
                sort_state["reverse"] = False
            render_rows()

        for column, label in HOST_COLUMN_LABELS.items():
            table.heading(column, text=label, command=lambda key=column: sort_by(key))
        column_widths = load_table_column_widths(self.secure_store, "hosts")
        for column, anchor in (
            ("host", "w"),
            ("availability", "w"),
            ("limit", "e"),
        ):
            table.column(
                column,
                width=column_widths[column],
                minwidth=HOST_COLUMN_MIN_WIDTHS[column],
                stretch=False,
                anchor=anchor,
            )
        _column_order, visible_columns = load_table_column_layout(
            self.secure_store,
            "hosts",
        )
        table.configure(displaycolumns=visible_columns)
        table.grid(row=0, column=0, sticky="nsew")
        scrollbar = ttk.Scrollbar(table_frame, orient="vertical", command=table.yview)
        scrollbar.grid(row=0, column=1, sticky="ns")
        horizontal_scrollbar = ttk.Scrollbar(
            table_frame,
            orient="horizontal",
            command=table.xview,
        )
        horizontal_scrollbar.grid(row=1, column=0, sticky="ew")
        table.configure(
            yscrollcommand=scrollbar.set,
            xscrollcommand=lambda first, last: self._update_table_scrollbar(
                horizontal_scrollbar,
                first,
                last,
                show_if_needed=True,
            ),
        )
        table.bind("<ButtonRelease-1>", self._save_host_column_widths, add="+")
        context_click = "<Button-2>" if sys.platform == "darwin" else "<Button-3>"

        def show_host_column_menu(event: tk.Event) -> str | None:
            order, visible = load_table_column_layout(self.secure_store, "hosts")
            return show_column_context_menu(
                table,
                event,
                order,
                visible,
                lambda new_order, new_visible: self._save_host_column_layout(
                    table,
                    new_order,
                    new_visible,
                ),
            )

        table.bind(context_click, show_host_column_menu, add="+")

        def update_hosts(
            updated_hosts: dict[str, str],
            updated_limits: dict[str, str],
            updated_limits_error: str | None,
            refresh_error: str | None = None,
            status_code: int | None = None,
        ) -> None:
            host_rows.clear()
            for domain, status in updated_hosts.items():
                normalized_status = status.strip().split("(", 1)[0].strip().lower()
                if normalized_status == "down":
                    availability = "Unavailable"
                elif normalized_status == "up":
                    availability = "Available"
                elif normalized_status == "supported":
                    availability = "Supported; live status unavailable"
                else:
                    availability = status.strip() or "Status unavailable"
                limit = updated_limits.get(domain.lower())
                if limit is None:
                    host_slug = domain.lower().split(".", 1)[0]
                    limit = next(
                        (
                            value
                            for key, value in updated_limits.items()
                            if key.lower().split(".", 1)[0] == host_slug
                        ),
                        "—",
                    )
                host_rows.append((domain, availability, limit))
            if updated_limits_error:
                limits_message.configure(text=f"Daily limits unavailable: {updated_limits_error}")
                if not limits_message.winfo_manager():
                    limits_message.pack(anchor="w", pady=(0, 8))
            else:
                limits_message.pack_forget()
            if refresh_error:
                refresh_message.configure(text=f"Host refresh failed: {refresh_error}")
                if not refresh_message.winfo_manager():
                    refresh_message.pack(anchor="w", pady=(0, 8))
            else:
                refresh_message.pack_forget()
            for message_label in (limits_message, refresh_message):
                message_label.unbind("<Button-1>")
                message_label.configure(
                    foreground=self.theme_colors["foreground"],
                    cursor="",
                )
            if status_code == 401:
                key_error_message = refresh_message if refresh_error else limits_message
                key_error_message.configure(
                    text=f"{key_error_message.cget('text')} Click here to update the API key in Settings.",
                    foreground=self.theme_colors["accent"],
                    cursor="hand2",
                )
                key_error_message.bind(
                    "<Button-1>",
                    lambda _event: self._show_settings(
                        "API key",
                        api_key_notice="Deepbrid rejected the configured API key (HTTP 401).",
                    ),
                )
            render_rows()

        search_var.trace_add("write", lambda *_args: render_rows())
        self.hosts_popup = popup
        self.hosts_popup_table = table
        self._hosts_popup_update = update_hosts
        popup.bind(
            "<Destroy>",
            lambda event, window=popup: self._hosts_popup_destroyed(event, window),
            add="+",
        )
        update_hosts(hosts, limits, limits_error)
        return popup

    def _hosts_popup_destroyed(self, event: tk.Event, popup: tk.Toplevel) -> None:
        if event.widget == popup and self.hosts_popup is popup:
            self.hosts_popup = None
            self.hosts_popup_table = None
            self._hosts_popup_update = None

    def _save_host_column_widths(self, event: tk.Event | None = None) -> None:
        table = self.hosts_popup_table
        if table is None:
            return
        if event is not None and table.identify_region(event.x, event.y) != "separator":
            return
        widths = {column: int(table.column(column, "width")) for column in HOST_COLUMNS}
        try:
            self.secure_store.set_setting(
                "host_status_column_widths",
                json.dumps(widths),
            )
        except (OSError, sqlite3.Error, SecureStorageError) as error:
            self._log(f"Could not save host status column widths: {error}")

    def _save_host_column_layout(
        self,
        table: ttk.Treeview,
        order: list[str],
        visible: list[str],
    ) -> None:
        try:
            save_table_column_layout(self.secure_store, "hosts", order, visible)
        except (OSError, sqlite3.Error, SecureStorageError) as error:
            self._log(f"Could not save host status column layout: {error}")
            messagebox.showerror(
                "Could not save columns",
                str(error),
                parent=table.winfo_toplevel(),
            )
            return
        table.configure(displaycolumns=visible)

    def _apply_host_statuses(self, hosts: dict[str, str]) -> None:
        for item in self.store.list_items():
            if item.source != QueueSource.PREMIUM_LINK:
                continue
            result = supported_link_status(item.url, hosts)
            if result is None:
                self.store.update(
                    item.id,
                    host_status="unsupported",
                    host_message="Host not listed by Deepbrid",
                )
            else:
                self.store.update(item.id, host_status=result[0], host_message=result[1])

    def _choose_output_folder(self) -> None:
        if self.worker and self.worker.is_alive():
            messagebox.showinfo("Download running", "Stop the queue before changing its output folder.")
            return
        selected = filedialog.askdirectory(initialdir=str(self.output_dir), mustexist=True)
        if not selected:
            return
        self.output_dir = Path(selected)
        self.output_dir_text.set(str(self.output_dir))
        self.secure_store.set_setting("output_directory", str(self.output_dir))
        self.status_text.set("Download folder set")
        self._log(f"Download folder set to {self.output_dir}")

    def _selected_items(self):
        selected = set(self.table.selection())
        if not selected:
            return []
        items_by_row = {str(item.id): item for item in self.store.list_items()}
        return [
            items_by_row[row_id]
            for row_id in self.table.get_children("")
            if row_id in selected and row_id in items_by_row
        ]

    def _set_window_icon(self) -> None:
        try:
            self.root.iconbitmap(str(ICON_ICO_PATH))
        except tk.TclError:
            pass
        try:
            self.window_icon = tk.PhotoImage(file=str(ICON_PATH))
            self.root.iconphoto(True, self.window_icon)
        except tk.TclError:
            self.window_icon = None
        if self.window_icon is None:
            self._log("Deepbrid icon asset could not be loaded.")

    @staticmethod
    def readme_text() -> str:
        try:
            return README_PATH.read_text(encoding="utf-8")
        except OSError:
            return "README.md is not available."

    @staticmethod
    def release_notes_text() -> str:
        try:
            return RELEASE_NOTES_PATH.read_text(encoding="utf-8")
        except OSError:
            return "Release notes are not available."

    @staticmethod
    def readme_image_paths() -> list[str]:
        try:
            contents = README_PATH.read_text(encoding="utf-8")
        except OSError:
            return []
        paths: list[str] = []
        for line in contents.splitlines():
            match = re.search(r"!\[[^\]]*\]\(([^)]+)\)", line)
            if match:
                paths.append(match.group(1))
        return paths

    @staticmethod
    def _open_readme_link(target: str) -> None:
        if target.startswith(("http://", "https://")):
            webbrowser.open(target)
            return
        local_path = (README_PATH.parent / target).resolve()
        if local_path.is_file():
            webbrowser.open(local_path.as_uri())

    def _show_readme(self) -> None:
        colors = self.theme_colors
        popup = tk.Toplevel(self.root)
        popup.title("Deepbrid Downloader README")
        popup.geometry("980x760")
        popup.minsize(700, 500)
        popup.resizable(True, True)
        popup.configure(background=colors["background"])
        popup.grab_set()

        container = ttk.Frame(popup, padding=12)
        container.pack(fill="both", expand=True)
        container.columnconfigure(0, weight=1)
        container.rowconfigure(0, weight=1)

        output = tk.Text(
            container,
            background=colors["background"],
            foreground=colors["foreground"],
            highlightthickness=0,
            borderwidth=0,
            relief="flat",
            wrap="word",
            padx=4,
            pady=4,
            insertwidth=0,
            takefocus=False,
        )
        output.grid(row=0, column=0, sticky="nsew")
        body_font = tkfont.nametofont("TkDefaultFont", root=popup).copy()
        body_font.configure(size=body_font.cget("size") + 2)
        output.configure(font=body_font)
        bold_font = body_font.copy()
        bold_font.configure(weight="bold")
        code_font = tkfont.nametofont("TkFixedFont", root=popup).copy()
        code_font.configure(size=code_font.cget("size") + 2)
        output.body_font = body_font
        output.bold_font = bold_font
        output.code_font = code_font
        output.tag_configure("strong", font=bold_font)
        output.tag_configure(
            "inline-code",
            font=code_font,
            background=colors["field"],
        )
        output.tag_configure(
            "code-block",
            font=code_font,
            foreground=colors["foreground"],
            background=colors["field"],
            lmargin1=12,
            lmargin2=12,
            rmargin=8,
            spacing1=3,
            spacing3=3,
        )
        def scroll_readme(*args: str) -> None:
            output.yview(*args)
            output.update_idletasks()

        yscrollbar = ttk.Scrollbar(container, orient="vertical", command=scroll_readme)
        yscrollbar.grid(row=0, column=1, sticky="ns")
        xscrollbar = ttk.Scrollbar(container, orient="horizontal", command=output.xview)
        xscrollbar.grid(row=1, column=0, sticky="ew")
        output.configure(yscrollcommand=yscrollbar.set, xscrollcommand=xscrollbar.set)

        def _on_mouse_wheel(event: tk.Event) -> None:
            if getattr(event, "delta", 0):
                delta = int(-event.delta / 48)
                if not delta:
                    delta = -1 if event.delta > 0 else 1
            else:
                delta = {4: -1, 5: 1}.get(getattr(event, "num", None), 0)
            scroll_readme("scroll", delta, "units")

        popup.bind("<MouseWheel>", _on_mouse_wheel, add="+")
        popup.bind("<Shift-MouseWheel>", _on_mouse_wheel, add="+")
        badge_row: ttk.Frame | None = None
        readme_images: list[tk.PhotoImage] = []
        in_code_block = False

        def insert_markdown_text(text: str) -> None:
            position = 0
            for match in re.finditer(r"\*\*(.+?)\*\*|`([^`]+)`", text):
                output.insert("end", text[position:match.start()])
                if match.group(1) is not None:
                    output.insert("end", match.group(1), "strong")
                else:
                    output.insert("end", match.group(2), "inline-code")
                position = match.end()
            output.insert("end", text[position:])

        def render_line(raw_line: str) -> None:
            nonlocal badge_row, in_code_block
            stripped = raw_line.strip()
            if stripped.startswith("```"):
                in_code_block = not in_code_block
                badge_row = None
                output.insert("end", "\n")
                return
            if in_code_block:
                start = output.index("end-1c")
                output.insert("end", f"{raw_line}\n")
                output.tag_add("code-block", start, "end-1c")
                return

            if not stripped:
                badge_row = None
                output.insert("end", "\n")
                return

            badge = _parse_linked_image_badge(stripped)
            if badge:
                if badge_row is None:
                    badge_row = ttk.Frame(output)
                    output.window_create("end", window=badge_row, padx=0, pady=2)
                label = ttk.Label(
                    badge_row,
                    text=badge[0],
                    cursor="hand2",
                    padding=(6, 3),
                    relief="solid",
                )
                label.pack(side="left", padx=(0, 6))
                label.bind(
                    "<Button-1>",
                    lambda _event, target=badge[1]: self._open_readme_link(target),
                )
                return
            if badge_row is not None:
                output.insert("end", "\n")
            badge_row = None

            image_match = re.match(r"!\[[^\]]*\]\(([^)]+)\)", stripped)
            if image_match:
                image_path = (README_PATH.parent / image_match.group(1)).resolve()
                if image_path.exists():
                    preview = tk.PhotoImage(file=str(image_path))
                    readme_images.append(preview)
                    output.image_create("end", image=preview, align="top", padx=0, pady=4)
                    output.insert("end", "\n")
                else:
                    output.insert("end", f"Missing image: {image_path.name}\n")
                return

            heading_match = re.match(r"^(#+)\s+(.*)$", stripped)
            if heading_match:
                level = len(heading_match.group(1))
                heading_text = heading_match.group(2)
                font_size = 17 - min(level - 1, 4)
                tag = f"heading-{level}"
                output.tag_configure(
                    tag,
                    font=("Segoe UI", font_size, "bold"),
                    foreground=colors["foreground"],
                    background=colors["background"],
                    lmargin1=6,
                    lmargin2=6,
                    rmargin=6,
                    spacing3=4,
                )
                start = output.index("end-1c")
                insert_markdown_text(heading_text)
                output.insert("end", "\n")
                output.tag_add(tag, start, "end-1c")
                return

            bullet_match = re.match(r"^(\s*)[-*]\s+(.*)$", raw_line)
            if bullet_match:
                indent = len(bullet_match.group(1))
                level = min(indent // 2, 4)
                tag = f"list-{level}"
                output.tag_configure(
                    tag,
                    lmargin1=14 + level * 18,
                    lmargin2=30 + level * 18,
                    rmargin=8,
                    spacing3=2,
                )
                start = output.index("end-1c")
                output.insert("end", "\u2022   ")
                insert_markdown_text(bullet_match.group(2))
                output.insert("end", "\n")
                output.tag_add(tag, start, "end-1c")
                return

            insert_markdown_text(stripped)
            output.insert("end", "\n")

        for line in self.readme_text().splitlines():
            render_line(line)

        output.image_references = readme_images
        output.configure(state="disabled")

        actions = ttk.Frame(container)
        actions.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        update_status = tk.StringVar(master=popup, value=f"Current version: {APP_VERSION}")
        ttk.Label(actions, textvariable=update_status).pack(side="left")
        update_progress = ttk.Progressbar(actions, length=150, mode="determinate", maximum=100)
        check_button = ttk.Button(
            actions,
            text="Check for updates",
            command=lambda: self._check_for_updates(
                popup,
                update_status,
                check_button,
                update_progress,
            ),
        )
        check_button.pack(side="left", padx=(8, 0))
        ttk.Button(
            actions,
            text="View Changelog",
            command=self._show_release_notes,
        ).pack(side="left", padx=(8, 0))
        ttk.Button(
            actions,
            text="GitHub repository",
            command=lambda: webbrowser.open(GITHUB_REPOSITORY_URL),
        ).pack(side="left", padx=(8, 0))
        ttk.Button(
            actions,
            text="Deepbrid dashboard",
            command=lambda: webbrowser.open(DEEPBRID_DASHBOARD_URL),
        ).pack(side="left", padx=(8, 0))
        ttk.Button(actions, text="Close", command=popup.destroy).pack(side="right")

    def _show_release_notes(self) -> None:
        colors = self.theme_colors
        popup = tk.Toplevel(self.root)
        popup.title("Deepbrid Downloader Release Notes")
        popup.geometry("760x600")
        popup.minsize(560, 400)
        popup.resizable(True, True)
        popup.configure(background=colors["background"])
        popup.grab_set()

        container = ttk.Frame(popup, padding=12)
        container.pack(fill="both", expand=True)
        container.columnconfigure(0, weight=1)
        container.rowconfigure(0, weight=1)

        output = tk.Text(
            container,
            background=colors["background"],
            foreground=colors["foreground"],
            highlightthickness=0,
            borderwidth=0,
            relief="flat",
            wrap="word",
            padx=4,
            pady=4,
            insertwidth=0,
            takefocus=False,
        )
        output.grid(row=0, column=0, sticky="nsew")
        body_font = tkfont.nametofont("TkDefaultFont", root=popup).copy()
        body_font.configure(size=body_font.cget("size") + 2)
        output.configure(font=body_font)
        for level in range(1, 7):
            output.tag_configure(
                f"heading-{level}",
                font=("Segoe UI", 17 - min(level - 1, 4), "bold"),
                foreground=colors["foreground"],
                spacing3=4,
            )

        for line in self.release_notes_text().splitlines():
            heading_match = re.match(r"^(#+)\s+(.*)$", line)
            if heading_match:
                level = min(len(heading_match.group(1)), 6)
                output.insert("end", f"{heading_match.group(2)}\n", f"heading-{level}")
            elif line.startswith("- "):
                output.insert("end", f"  {line}\n")
            else:
                output.insert("end", f"{line}\n")

        scrollbar = ttk.Scrollbar(container, orient="vertical", command=output.yview)
        scrollbar.grid(row=0, column=1, sticky="ns")
        output.configure(yscrollcommand=scrollbar.set, state="disabled")
        ttk.Button(container, text="Close", command=popup.destroy).grid(
            row=1,
            column=0,
            columnspan=2,
            sticky="e",
            pady=(8, 0),
        )

    def _check_for_updates(
        self,
        popup: tk.Toplevel,
        update_status: tk.StringVar,
        check_button: ttk.Button,
        update_progress: ttk.Progressbar,
    ) -> None:
        check_button.configure(state="disabled")
        update_status.set("Checking for updates...")
        update_progress.pack_forget()
        threading.Thread(
            target=self._load_update_status,
            args=(popup, update_status, check_button, update_progress),
            daemon=True,
        ).start()

    def _load_update_status(
        self,
        popup: tk.Toplevel,
        update_status: tk.StringVar,
        check_button: ttk.Button,
        update_progress: ttk.Progressbar,
    ) -> None:
        try:
            release = fetch_latest_release_details()
            asset = platform_release_asset(release)
            if is_newer_version(release.tag):
                message = f"Version {release.tag} is available."
            else:
                if is_newer_version(APP_VERSION, release.tag):
                    message = f"Current version {APP_VERSION} is newer than the latest published release ({release.tag})."
                else:
                    message = f"You are using the latest version ({APP_VERSION})."
                release = None
                asset = None
        except UpdateCheckError as error:
            message = f"Update check failed: {error}"
            release = None
            asset = None
        self.events.put(
            UpdateCheckEvent(
                popup,
                update_status,
                check_button,
                update_progress,
                message,
                release,
                asset,
            )
        )

    def _handle_update_check(self, event: UpdateCheckEvent) -> None:
        try:
            if not event.popup.winfo_exists():
                return
            event.check_button.configure(state="normal")
            event.update_status.set(event.message)
            event.update_progress.pack_forget()
            if event.release is not None:
                self._prompt_startup_update(event.release, event.asset)
        except tk.TclError:
            return

    def _persist_auto_check_updates(self) -> None:
        enabled = self.auto_check_updates.get()
        self.secure_store.set_setting("auto_check_updates_on_startup", "true" if enabled else "false")

    def _persist_auto_start_downloads(self) -> None:
        enabled = self.auto_start_downloads.get()
        self.secure_store.set_setting("auto_start_downloads_on_startup", "true" if enabled else "false")

    def _configure_startup(self, button: ttk.Button, status: tk.StringVar) -> None:
        try:
            message = self.startup_manager.configure()
        except StartupConfigurationError as error:
            self._log(f"Could not configure automatic startup: {error}")
            status.set(f"Could not configure startup: {error}")
            return
        self._log(message)
        status.set(message)
        if self.startup_manager.supports_toggle:
            button.configure(
                text=(
                    "Disable auto-start"
                    if self.startup_manager.is_enabled()
                    else "Enable auto-start"
                )
            )

    def _set_usenet_finder_cache_duration(self, hours: int) -> None:
        validated_hours = valid_cache_duration_hours(hours)
        self.secure_store.set_setting(CACHE_DURATION_SETTING, str(validated_hours))
        self.usenet_finder_cache_duration_hours = validated_hours

    def _set_usenet_finder_hide_auxiliary_files(self, enabled: bool) -> None:
        self.secure_store.set_setting(
            HIDE_AUXILIARY_FILES_SETTING,
            "true" if enabled else "false",
        )
        self.usenet_finder_hide_auxiliary_files = enabled
        dialog = self.usenet_finder_dialog
        if dialog is not None:
            try:
                if dialog.dialog.winfo_exists():
                    dialog._set_auxiliary_files_hidden(enabled)
            except tk.TclError:
                pass

    def _set_usenet_auto_open_browser_for_link_renewal(self, enabled: bool) -> None:
        self.secure_store.set_setting(
            USENET_AUTO_OPEN_BROWSER_SETTING,
            "true" if enabled else "false",
        )
        self.usenet_auto_open_browser_for_link_renewal = enabled

    def _reset_settings_to_defaults(self) -> str:
        if self.worker and self.worker.is_alive():
            raise RuntimeError("Stop the download queue before resetting settings.")

        startup_note = ""
        if self.startup_manager.supports_toggle and self.startup_manager.is_enabled():
            startup_note = self.startup_manager.configure()
        elif sys.platform == "darwin":
            startup_note = (
                " If Deepbrid Downloader was added to macOS Login Items, remove it there "
                "manually; macOS does not allow the app to change that setting."
            )

        finder = self.usenet_finder_dialog
        if finder is not None:
            try:
                if finder.dialog.winfo_exists():
                    finder.close()
            except tk.TclError:
                pass
            self.usenet_finder_dialog = None
        if self.hosts_popup is not None:
            try:
                if self.hosts_popup.winfo_exists():
                    self.hosts_popup.destroy()
            except tk.TclError:
                pass

        reset_application_settings(self.secure_store)

        self.auto_check_updates.set(True)
        self.auto_start_downloads.set(True)
        self.output_dir = default_download_directory()
        self.output_dir_text.set(str(self.output_dir))
        self.column_order = list(COLUMN_ORDER)
        self.visible_columns = list(DEFAULT_COLUMNS)
        self.column_widths = QUEUE_COLUMN_WIDTHS.copy()
        self.table.configure(displaycolumns=self.visible_columns)
        for column, width in self.column_widths.items():
            self.table.column(column, width=width)
        self.usenet_finder_cache_duration_hours = DEFAULT_CACHE_DURATION_HOURS
        self.usenet_finder_hide_auxiliary_files = True
        self.usenet_auto_open_browser_for_link_renewal = True
        self.append_output_log_enabled = False
        self.append_output_log_path.set(str(PROJECT_ROOT / "deepbrid-output.log"))
        self._output_log_error_reported = False
        self.dark_theme = False
        self._apply_theme()
        self.theme_button.configure(text="Dark mode")
        self._refresh_rows()

        return (
            "Settings were reset to their defaults. Your API key, queued downloads, "
            "Usenet search history, and cached results were kept."
            + startup_note
        )

    def _set_append_output_log(self, enabled: bool, path_text: str) -> None:
        path_text = path_text.strip()
        if enabled and not path_text:
            raise ValueError("Choose an output log file before enabling file logging.")
        path = Path(path_text).expanduser() if path_text else None
        if enabled and path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8"):
                pass
        self.secure_store.set_setting(OUTPUT_LOG_ENABLED_SETTING, "true" if enabled else "false")
        self.secure_store.set_setting(OUTPUT_LOG_PATH_SETTING, str(path) if path else "")
        self.append_output_log_enabled = enabled
        self.append_output_log_path.set(str(path) if path else "")
        self._output_log_error_reported = False
        self._log(
            f"Append-only output logging enabled at {path}."
            if enabled
            else "Append-only output logging disabled."
        )

    def _test_usenet_browser_connection(
        self,
        status: tk.StringVar,
        button: ttk.Button,
    ) -> None:
        status.set("Testing browser connection...")
        button.configure(state="disabled")

        def test() -> None:
            try:
                result = self.usenet_browser.test_connection()
            except UsenetFinderError as error:
                result = f"Connection test failed: {error}"

            def finish() -> None:
                try:
                    if button.winfo_exists():
                        button.configure(state="normal")
                        status.set(result)
                except tk.TclError:
                    return

            try:
                self.root.after(0, finish)
            except tk.TclError:
                return

        threading.Thread(target=test, daemon=True).start()

    def _clear_usenet_finder_cache(self) -> None:
        dialog = self.usenet_finder_dialog
        if dialog is not None:
            try:
                if dialog.dialog.winfo_exists():
                    dialog.state.clear_cache()
                    return
            except tk.TclError:
                pass
        UsenetFinderState(
            self.secure_store,
            cache_duration_hours=lambda: self.usenet_finder_cache_duration_hours,
        ).clear_cache()

    def _clear_usenet_finder_search_history(self) -> None:
        dialog = self.usenet_finder_dialog
        if dialog is not None:
            try:
                if dialog.dialog.winfo_exists():
                    dialog.state.clear_search_history()
                    dialog._update_search_history_options()
                    self._log("Cleared Usenet Finder search history.")
                    return
            except tk.TclError:
                pass
        UsenetFinderState(
            self.secure_store,
            cache_duration_hours=lambda: self.usenet_finder_cache_duration_hours,
        ).clear_search_history()
        self._log("Cleared Usenet Finder search history.")

    def _show_settings(
        self,
        initial_filter: str = "",
        api_key_notice: str | None = None,
    ) -> None:
        container = self._create_action_tab_container("settings")
        if self.settings_dialog is None:
            self.settings_dialog = SettingsDialog(
                self,
                container,
                initial_filter,
                api_key_notice,
            )
        else:
            self.settings_dialog.show(initial_filter, api_key_notice)

    def _show_usenet_column_settings(self, table_name: str, parent: tk.Misc) -> None:
        finder = self.usenet_finder_dialog
        table = None
        on_apply = None
        if finder is not None:
            try:
                if finder.dialog.winfo_exists():
                    table = finder.results if table_name == "search" else finder.files

                    def update_finder_layout(
                        order: list[str],
                        visible: list[str],
                    ) -> None:
                        if table_name == "search":
                            finder.search_column_order = order
                            finder.search_visible_columns = visible
                        else:
                            finder.file_column_order = order
                            finder.file_visible_columns = visible

                    on_apply = update_finder_layout
            except tk.TclError:
                pass
        UsenetFinderDialog.show_column_settings(
            self,
            parent,
            table_name,
            table=table,
            on_apply=on_apply,
        )

    def _show_host_column_settings(self, parent: tk.Misc) -> None:
        UsenetFinderDialog.show_column_settings(
            self,
            parent,
            "hosts",
            table=self.hosts_popup_table,
        )

    def _show_usenet_finder(self) -> None:
        if self.usenet_finder_dialog is not None:
            try:
                if self.usenet_finder_dialog.dialog.winfo_exists():
                    self._show_action_tab("usenet", self.usenet_finder_dialog.dialog)
                    return
            except tk.TclError:
                pass
            self.usenet_finder_dialog.close()
            self.usenet_finder_dialog = None
        container = self._create_action_tab_container("usenet")
        self.usenet_finder_dialog = UsenetFinderDialog(self, container=container)

    def _check_for_updates_on_startup(self) -> None:
        if not self.auto_check_updates.get():
            return
        threading.Thread(target=self._load_startup_update_status, daemon=True).start()

    def _load_startup_update_status(self) -> None:
        try:
            release = fetch_latest_release_details()
        except UpdateCheckError:
            return
        if is_newer_version(release.tag):
            self.events.put(StartupUpdateEvent(release, platform_release_asset(release)))

    def _prompt_startup_update(
        self,
        release: LatestRelease,
        asset: ReleaseAsset | None,
    ) -> None:
        if not getattr(sys, "frozen", False) or asset is None or not asset.sha256:
            if messagebox.askyesno(
                "Update available",
                f"Version {release.tag} is available. Open the release page?",
                parent=self.root,
            ):
                webbrowser.open(release.release_url)
            return

        message = f"Version {release.tag} is available. Download and install it now?"
        if self.worker and self.worker.is_alive():
            message += " Active downloads will be interrupted; partial files will be kept for resume."
        if not messagebox.askyesno("Update available", message, parent=self.root):
            return

        popup = tk.Toplevel(self.root)
        popup.title("Downloading update")
        popup.geometry("440x110")
        popup.resizable(False, False)
        popup.transient(self.root)
        colors = self.theme_colors
        popup.configure(background=colors["background"])
        frame = ttk.Frame(popup, padding=12)
        frame.pack(fill="both", expand=True)
        status = tk.StringVar(master=popup, value=f"Downloading {release.tag}: 0%")
        ttk.Label(frame, textvariable=status).pack(fill="x", pady=(0, 6))
        progress = ttk.Progressbar(
            frame,
            length=1,
            mode="determinate",
            maximum=max(asset.size, 1),
        )
        progress.pack(fill="x")
        threading.Thread(
            target=self._download_and_install_update,
            args=(popup, status, None, progress, release, asset),
            daemon=True,
        ).start()

    def _download_and_install_update(
        self,
        popup: tk.Toplevel,
        update_status: tk.StringVar,
        check_button: ttk.Button | None,
        update_progress: ttk.Progressbar,
        release: LatestRelease,
        asset: ReleaseAsset,
    ) -> None:
        staged_path = None
        try:
            if not getattr(sys, "frozen", False):
                raise UpdateInstallError("Automatic installation is available only in packaged builds.")
            target_path = Path(sys.executable).resolve()
            staged_path = download_update_asset(
                asset,
                target_path.parent,
                lambda received, total: self.events.put(
                    UpdateProgressEvent(
                        popup,
                        update_status,
                        update_progress,
                        release.tag,
                        received,
                        total,
                    )
                ),
            )
            self.events.put(
                UpdateDownloadedEvent(popup, release.tag, staged_path)
            )
        except Exception as error:
            if staged_path is not None:
                staged_path.unlink(missing_ok=True)
            self.events.put(
                UpdateDownloadFailedEvent(
                    popup,
                    update_status,
                    check_button,
                    update_progress,
                    str(error),
                )
            )

    def _show_columns_dialog(self) -> None:
        dialog = tk.Toplevel(self.root)
        dialog.title("Columns")
        dialog.resizable(True, True)
        dialog.geometry("620x560")
        dialog.minsize(580, 520)

        frame = ttk.Frame(dialog, padding=12)
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(0, weight=1)

        tree = ttk.Treeview(
            frame,
            columns=("name", "visibility", "width"),
            show="headings",
            selectmode="browse",
            height=len(COLUMN_ORDER),
        )
        tree.heading("name", text="Column")
        tree.heading("visibility", text="Visibility")
        tree.heading("width", text="Width")
        tree.column("name", width=250, minwidth=190, stretch=True)
        tree.column("visibility", width=110, minwidth=100, stretch=False, anchor="center")
        tree.column("width", width=75, minwidth=65, stretch=False, anchor="e")
        tree.grid(row=0, column=0, sticky="nsew")
        tree_scrollbar = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
        tree_scrollbar.grid(row=0, column=1, sticky="ns")
        tree.configure(yscrollcommand=tree_scrollbar.set)

        working_order = list(self.column_order)
        working_visible = set(self.visible_columns)
        visible_variable = tk.BooleanVar(master=dialog)
        width_variable = tk.StringVar(master=dialog)

        def selected_column() -> str | None:
            selected = tree.selection()
            return selected[0] if selected else None

        def update_controls() -> None:
            column = selected_column()
            if column is None:
                visible_variable.set(False)
                width_variable.set("")
                visibility_check.configure(state="disabled")
                width_spinbox.configure(state="disabled")
                set_width_button.configure(state="disabled")
                move_up_button.configure(state="disabled")
                move_down_button.configure(state="disabled")
                return
            visible_variable.set(column in working_visible)
            width_variable.set(str(working_widths[column]))
            visibility_check.configure(state="normal")
            width_spinbox.configure(state="normal")
            set_width_button.configure(state="normal")
            position = working_order.index(column)
            move_up_button.configure(state="normal" if position > 0 else "disabled")
            move_down_button.configure(
                state="normal" if position < len(working_order) - 1 else "disabled"
            )

        def render_order(selected: str | None = None) -> None:
            tree.delete(*tree.get_children())
            for column in working_order:
                tree.insert(
                    "",
                    "end",
                    iid=column,
                    values=(
                        self.column_labels[column],
                        "Visible" if column in working_visible else "Hidden",
                        working_widths[column],
                    ),
                )
            if selected in working_order:
                tree.selection_set(selected)
                tree.focus(selected)
            update_controls()

        def toggle_visibility() -> None:
            column = selected_column()
            if column is None:
                return
            if visible_variable.get():
                working_visible.add(column)
            else:
                working_visible.discard(column)
            render_order(column)

        def move_column(direction: int) -> None:
            column = selected_column()
            if column is None:
                return
            position = working_order.index(column)
            destination = position + direction
            if not 0 <= destination < len(working_order):
                return
            working_order[position], working_order[destination] = (
                working_order[destination],
                working_order[position],
            )
            render_order(column)

        def reset_defaults() -> None:
            working_order[:] = COLUMN_ORDER
            working_visible.clear()
            working_visible.update(DEFAULT_COLUMNS)
            working_widths.clear()
            working_widths.update(QUEUE_COLUMN_WIDTHS)
            render_order(DEFAULT_COLUMNS[0])

        working_widths = dict(self.column_widths)

        def apply_width() -> bool:
            column = selected_column()
            if column is None:
                return True
            try:
                width = int(width_variable.get())
            except ValueError:
                messagebox.showwarning(
                    "Invalid column width",
                    "Enter a whole number for the column width.",
                    parent=dialog,
                )
                return False
            if not QUEUE_COLUMN_MIN_WIDTHS[column] <= width <= 10000:
                messagebox.showwarning(
                    "Invalid column width",
                    f"Enter a width from {QUEUE_COLUMN_MIN_WIDTHS[column]} to 10000.",
                    parent=dialog,
                )
                return False
            working_widths[column] = width
            render_order(column)
            return True

        def apply_changes() -> None:
            if selected_column() is not None and not apply_width():
                return
            if not working_visible:
                messagebox.showwarning(
                    "Columns required",
                    "At least one column must remain visible.",
                    parent=dialog,
                )
                return
            ordered_visible = [
                column for column in working_order if column in working_visible
            ]
            try:
                self.secure_store.set_setting("column_order", json.dumps(working_order))
                self.secure_store.set_setting("visible_columns", json.dumps(ordered_visible))
                self.secure_store.set_setting("column_widths", json.dumps(working_widths))
            except (OSError, sqlite3.Error, SecureStorageError) as error:
                self._log(f"Could not save download queue column settings: {error}")
                messagebox.showerror("Could not save columns", str(error), parent=dialog)
                return
            self.column_order = list(working_order)
            self.visible_columns = ordered_visible
            self.column_widths = dict(working_widths)
            self.table.configure(displaycolumns=self.visible_columns)
            for column, width in self.column_widths.items():
                self.table.column(column, width=width)
            dialog.destroy()

        move_buttons = ttk.Frame(frame)
        move_buttons.grid(row=0, column=2, sticky="ns", padx=(8, 0))
        move_up_button = ttk.Button(move_buttons, text="Move up", command=lambda: move_column(-1))
        move_up_button.pack(fill="x")
        move_down_button = ttk.Button(
            move_buttons,
            text="Move down",
            command=lambda: move_column(1),
        )
        move_down_button.pack(fill="x", pady=(6, 0))

        visibility_check = ttk.Checkbutton(
            frame,
            text="Visible",
            variable=visible_variable,
            command=toggle_visibility,
            state="disabled",
        )
        visibility_check.grid(row=1, column=0, sticky="w", pady=(8, 0))
        width_controls = ttk.Frame(frame)
        width_controls.grid(row=2, column=0, sticky="w", pady=(8, 0))
        ttk.Label(width_controls, text="Selected column width (pixels)").pack(side="left")
        width_spinbox = ttk.Spinbox(
            width_controls,
            from_=30,
            to=10000,
            textvariable=width_variable,
            width=8,
            state="disabled",
        )
        width_spinbox.pack(side="left", padx=(8, 4))
        set_width_button = ttk.Button(
            width_controls,
            text="Set width",
            command=apply_width,
            state="disabled",
        )
        set_width_button.pack(side="left")
        actions = ttk.Frame(frame)
        actions.grid(row=3, column=0, columnspan=3, sticky="ew", pady=(12, 0))
        ttk.Button(actions, text="Reset to defaults", command=reset_defaults).pack(side="left")
        ttk.Button(actions, text="Apply", command=apply_changes).pack(side="right", padx=(0, 8))
        ttk.Button(actions, text="Cancel", command=dialog.destroy).pack(side="right")

        tree.bind("<<TreeviewSelect>>", lambda _event: update_controls())
        render_order(working_order[0] if working_order else None)
        dialog.bind("<Escape>", lambda _event: dialog.destroy())
        dialog.grab_set()

    def _sort_by(self, column: str) -> None:
        if self.sort_column == column:
            self.sort_reverse = not self.sort_reverse
        else:
            self.sort_column = column
            self.sort_reverse = False
        self._refresh_rows()
        self._save_visible_queue_order()

    def _save_visible_queue_order(self) -> None:
        item_ids = tuple(int(item_id) for item_id in self.table.get_children())
        if item_ids != self._last_saved_priority_order:
            self.store.set_priority_order(list(item_ids))
            self._last_saved_priority_order = item_ids

    def _sort_value(self, item, column: str):
        return sort_queue_item(
            item,
            column,
            self.item_speeds,
            self.item_status_messages,
            getattr(self, "average_transfer_speed", 0.0),
            getattr(self, "output_dir", None),
        )

    def _update_table_scrollbar(
        self,
        scrollbar: ttk.Scrollbar,
        first: str,
        last: str,
        *,
        show_if_needed: bool = False,
    ) -> None:
        scrollbar.set(first, last)
        if show_if_needed:
            if float(first) > 0 or float(last) < 1:
                scrollbar.grid()
            else:
                scrollbar.grid_remove()
        self._schedule_progress_indicator_layout()

    def _scroll_table(self, axis: str, *args: str) -> None:
        if axis == "x":
            self.table.xview(*args)
        else:
            self.table.yview(*args)
        self._schedule_progress_indicator_layout()

    def _schedule_progress_indicator_layout(self, _event: tk.Event | None = None) -> None:
        view = getattr(self, "queue_table_view", None)
        if view is not None:
            view.schedule_layout()
        elif getattr(self, "_progress_indicator_layout_pending", False):
            return
        else:
            self._progress_indicator_layout_pending = True
            self.root.after_idle(self._position_progress_indicators)

    def _forward_progress_cell_event(self, event: tk.Event, sequence: str) -> str:
        return self.queue_table_view.forward_cell_event(event, sequence)

    def _position_progress_indicators(self) -> None:
        view = getattr(self, "queue_table_view", None)
        if view is not None:
            view.position_indicators()
        else:
            self._progress_indicator_layout_pending = False

    def _force_redownload(self) -> None:
        items = self._selected_items()
        eligible = [item for item in items if item.status != QueueStatus.DOWNLOADING]
        if not eligible:
            if items:
                messagebox.showinfo("Download active", "Stop the selected downloads before forcing a re-download.")
            return
        count = len(eligible)
        prompt = (
            "Download these files again and replace the existing copies when the new transfers complete?"
            if count > 1
            else "Download this file again and replace the existing copy when the new transfer completes?"
        )
        if not messagebox.askyesno(
            "Force re-download",
            prompt,
        ):
            return
        for item in eligible:
            self.store.set_force_redownload(item.id)
            self.item_speeds.pop(item.id, None)
            if item.filename:
                partial_file = self.output_dir / f".{item.filename}.part"
                partial_file.unlink(missing_ok=True)
            self._log(f"Forced re-download queued for item {item.id}.")
        self._refresh_rows()

    def _select_table_row(self, event: tk.Event) -> str | None:
        if self.table.identify_region(event.x, event.y) not in {"cell", "tree", "nothing"}:
            return None
        row_id = self.table.identify_row(event.y)
        if not row_id:
            selected = self.table.selection()
            if selected:
                self.table.selection_remove(*selected)
            self._selection_anchor = None
            return "break"

        row_ids = list(self.table.get_children(""))
        if row_id not in row_ids:
            return "break"
        shift_pressed = bool(event.state & 0x0001)
        control_pressed = bool(event.state & 0x0004)
        if shift_pressed and self._selection_anchor in row_ids:
            anchor_index = row_ids.index(self._selection_anchor)
            row_index = row_ids.index(row_id)
            start, end = sorted((anchor_index, row_index))
            selection = row_ids[start : end + 1]
            if control_pressed:
                self.table.selection_add(*selection)
            else:
                self.table.selection_set(*selection)
        elif control_pressed:
            if row_id in self.table.selection():
                self.table.selection_remove(row_id)
            else:
                self.table.selection_add(row_id)
            self._selection_anchor = row_id
        else:
            self.table.selection_set(row_id)
            self._selection_anchor = row_id
        self.table.focus_set()
        self.table.focus(row_id)
        return "break"

    def _select_all_table_rows(self, _event: tk.Event | None = None) -> str:
        row_ids = list(self.table.get_children(""))
        if row_ids:
            self.table.selection_set(*row_ids)
            self._selection_anchor = row_ids[0]
            self.table.focus(row_ids[0])
        else:
            self._selection_anchor = None
        return "break"

    def _handle_remove_shortcut(self, _event: tk.Event) -> str:
        self._remove_link()
        return "break"

    def _show_link_menu(self, event: tk.Event) -> str:
        row_id = self.table.identify_row(event.y)
        if not row_id:
            return "break"
        if row_id not in self.table.selection():
            self.table.selection_set(row_id)
            self._selection_anchor = row_id
        elif self._selection_anchor is None:
            self._selection_anchor = row_id
        self.table.focus(row_id)
        items = self._selected_items()
        if not items:
            return "break"
        multiple = len(items) > 1
        self.link_menu.entryconfigure(
            1,
            state="normal" if any(item.deepbrid_link for item in items) else "disabled",
            label="Copy Deepbrid links" if multiple else "Copy Deepbrid link",
        )
        self.link_menu.entryconfigure(
            2,
            label="Copy filenames" if multiple else "Copy filename",
        )
        if all(item.enabled for item in items):
            toggle_label = "Disable links" if multiple else "Disable link"
        elif not any(item.enabled for item in items):
            toggle_label = "Enable links" if multiple else "Enable link"
        else:
            toggle_label = "Toggle enabled state"
        self.link_menu.entryconfigure(0, label="Copy original links" if multiple else "Copy original link")
        self.link_menu.entryconfigure(3, label=toggle_label)
        self.link_menu.entryconfigure(
            5,
            state="normal"
            if any(item.status in {QueueStatus.FAILED, QueueStatus.BLOCKED} for item in items)
            else "disabled",
            label="Retry links" if multiple else "Retry link",
        )
        self.link_menu.entryconfigure(
            6,
            state="normal"
            if any(item.status != QueueStatus.DOWNLOADING for item in items)
            else "disabled",
            label="Force re-download links" if multiple else "Force re-download",
        )
        self.link_menu.entryconfigure(
            8,
            state="normal"
            if any(item.status != QueueStatus.DOWNLOADING for item in items)
            else "disabled",
            label="Remove links" if multiple else "Remove link",
        )
        self.link_menu.tk_popup(event.x_root, event.y_root)
        return "break"

    def _remove_link(self) -> None:
        items = self._selected_items()
        eligible = [item for item in items if item.status != QueueStatus.DOWNLOADING]
        if not eligible:
            if items:
                messagebox.showinfo("Download active", "Stop the selected transfers before removing their links.")
            return
        count = len(eligible)
        prompt = (
            f"Remove these {count} links from the queue? Any completed files will stay in the download folder."
            if count > 1
            else "Remove this link from the queue? Any completed file will stay in the download folder."
        )
        if not messagebox.askyesno(
            "Remove link",
            prompt,
        ):
            return
        removed_any = False
        for item in eligible:
            if not self.store.remove_item(item.id):
                self.status_text.set("Could not remove the active queue item")
                continue
            if item.filename:
                partial = self.output_dir / f".{item.filename}.part"
                partial.unlink(missing_ok=True)
            self.item_speeds.pop(item.id, None)
            self._log(f"Removed queue item {item.id}.")
            removed_any = True
        if not removed_any:
            return
        self._refresh_rows()
        self._save_visible_queue_order()

    def _retry_item(self) -> None:
        eligible = [
            item
            for item in self._selected_items()
            if item.status in {QueueStatus.FAILED, QueueStatus.BLOCKED}
        ]
        for item in eligible:
            self.store.retry_item(item.id)
            self.item_speeds.pop(item.id, None)
            self._log(f"Retry requested for queue item {item.id}.")
        if eligible:
            self._refresh_rows()

    def _copy_original_link(self, _event: tk.Event | None = None) -> str:
        items = self._selected_items()
        if items:
            self.root.clipboard_clear()
            self.root.clipboard_append("\n".join(item.url for item in items))
            self.status_text.set("Original links copied" if len(items) > 1 else "Original link copied")
            self._log("Original link(s) copied to clipboard.")
        return "break"

    def _copy_deepbrid_link(self) -> None:
        links = [item.deepbrid_link for item in self._selected_items() if item.deepbrid_link]
        if links:
            self.root.clipboard_clear()
            self.root.clipboard_append("\n".join(links))
            self.status_text.set("Deepbrid links copied" if len(links) > 1 else "Deepbrid link copied")
            self._log("Deepbrid link(s) copied to clipboard.")

    def _copy_filename(self) -> None:
        filenames = [
            item.filename or Path(item.url.split("?", 1)[0]).name or item.url
            for item in self._selected_items()
        ]
        if filenames:
            self.root.clipboard_clear()
            self.root.clipboard_append("\n".join(filenames))
            self.status_text.set("Filenames copied" if len(filenames) > 1 else "Filename copied")
            self._log("Filename(s) copied to clipboard.")

    def _toggle_link_enabled(self) -> None:
        items = self._selected_items()
        for item in items:
            self.store.update(item.id, enabled=not item.enabled)
            if item.enabled and item.id in self.active_cancel_events:
                self.active_cancel_events[item.id].set()
            self._log(f"Queue item {item.id} {'enabled' if not item.enabled else 'disabled'}.")
        if items:
            self._refresh_rows()

    def _check_api_key(self, button: ttk.Button, status: tk.StringVar) -> None:
        api_key = self.api_key.get().strip()
        if not api_key:
            status.set("Enter an API key first.")
            return
        button.configure(state="disabled")
        status.set("Checking API key...")
        threading.Thread(
            target=self._validate_api_key_in_background,
            args=(api_key, button, status),
            daemon=True,
        ).start()

    def _validate_api_key_in_background(
        self,
        api_key: str,
        button: ttk.Button | None,
        status: tk.StringVar | None,
    ) -> None:
        try:
            DeepbridClient(api_key, log=self._log).validate_api_key()
        except DeepbridError as error:
            message = (
                "API key is invalid. Check it or get a new key."
                if error.status_code == 401
                else f"Could not check API key: {error}"
            )
        else:
            message = "API key is valid."
        self.events.put(ApiKeyCheckEvent(button, status, message))

    def _check_api_key_on_startup(self) -> None:
        api_key = self.api_key.get().strip()
        if not api_key:
            self.events.put(StartupApiKeyProblemEvent("No API key is configured."))
            return
        threading.Thread(
            target=self._validate_api_key_on_startup,
            args=(api_key,),
            daemon=True,
        ).start()

    def _validate_api_key_on_startup(self, api_key: str) -> None:
        try:
            DeepbridClient(api_key).validate_api_key()
        except DeepbridError as error:
            if error.status_code == 401:
                self.events.put(
                    StartupApiKeyProblemEvent(
                        "The configured API key is invalid (HTTP 401)."
                    )
                )

    def _open_api_key_settings_for_problem(self, message: str) -> None:
        if self.api_key_problem_shown:
            return
        self.api_key_problem_shown = True
        self.status_text.set(message)
        self._show_settings("API key", api_key_notice=message)

    def _show_api_key_dialog(self, title: str, message: str) -> None:
        dialog = tk.Toplevel(self.root)
        dialog.title(title)
        dialog.resizable(False, False)
        dialog.transient(self.root)
        dialog.grab_set()

        content = ttk.Frame(dialog, padding=16)
        content.pack(fill="both", expand=True)
        ttk.Label(content, text=message, wraplength=400, justify="left").pack(anchor="w")
        buttons = ttk.Frame(content)
        buttons.pack(fill="x", pady=(16, 0))
        ttk.Button(
            buttons,
            text="Open API key settings",
            command=lambda: (dialog.destroy(), self._show_settings("API key")),
        ).pack(side="left")
        ttk.Button(
            buttons,
            text="Open Deepbrid API key page",
            command=self._open_api_key_dashboard,
        ).pack(side="left", padx=(8, 0))
        ttk.Button(buttons, text="Close", command=dialog.destroy).pack(side="right")
        dialog.bind("<Return>", lambda _event: dialog.destroy())
        dialog.bind("<Escape>", lambda _event: dialog.destroy())
        dialog.update_idletasks()
        dialog.geometry(f"+{self.root.winfo_rootx() + 40}+{self.root.winfo_rooty() + 40}")
        dialog.wait_window()

    @staticmethod
    def _open_api_key_dashboard() -> None:
        webbrowser.open(API_KEY_DASHBOARD_URL)

    def _show_account_info(self) -> None:
        popup = tk.Toplevel(self.root)
        popup.title("Deepbrid account information")
        popup.geometry("480x390")
        popup.resizable(False, False)
        popup.transient(self.root)

        frame = ttk.Frame(popup, padding=16)
        frame.pack(fill="both", expand=True)
        ttk.Label(
            frame,
            text="Deepbrid account",
            font=("TkDefaultFont", 14, "bold"),
        ).pack(anchor="w", pady=(0, 4))
        ttk.Label(
            frame,
            text="Current membership and usage from your Deepbrid account.",
            wraplength=440,
        ).pack(anchor="w", pady=(0, 12))

        fields: dict[str, tk.StringVar] = {}
        rows = (
            ("Membership", "membership"),
            ("Expires", "expiration"),
            ("Days remaining", "days_remaining"),
            ("Total downloads", "total_downloads"),
            ("Bandwidth used", "bandwidth_used"),
            ("Active torrents", "active_torrents"),
            ("NZBs", "nzbs"),
        )
        details = ttk.Frame(frame)
        details.pack(fill="x", expand=True)
        details.columnconfigure(1, weight=1)
        for row, (label, key) in enumerate(rows):
            variable = tk.StringVar(master=popup, value="—")
            fields[key] = variable
            ttk.Label(details, text=label).grid(
                row=row,
                column=0,
                sticky="w",
                padx=(0, 24),
                pady=5,
            )
            ttk.Label(
                details,
                textvariable=variable,
                font=("TkDefaultFont", 10, "bold"),
            ).grid(row=row, column=1, sticky="e", pady=5)

        status = tk.StringVar(master=popup, value="Loading account information...")
        ttk.Label(
            frame,
            textvariable=status,
            wraplength=440,
            justify="left",
        ).pack(anchor="w", pady=(10, 8))
        buttons = ttk.Frame(frame)
        buttons.pack(fill="x")
        ttk.Button(
            buttons,
            text="Open Chrome / sign in",
            command=lambda: self._open_account_browser(status),
        ).pack(side="left")
        refresh_button = ttk.Button(
            buttons,
            text="Refresh",
            command=lambda: self._refresh_account_info(
                popup,
                status,
                refresh_button,
                fields,
            ),
        )
        refresh_button.pack(side="left", padx=(8, 0))
        ttk.Button(buttons, text="Close", command=popup.destroy).pack(side="right")
        popup.bind("<Escape>", lambda _event: popup.destroy())
        self._refresh_account_info(popup, status, refresh_button, fields)

    def _open_account_browser(self, status: tk.StringVar) -> None:
        try:
            self.usenet_browser.open()
        except UsenetFinderError as error:
            status.set(str(error))
            return
        status.set(
            "Sign in to Deepbrid in the dedicated Chrome / Edge window, then click Refresh."
        )

    def _refresh_account_info(
        self,
        popup: tk.Toplevel,
        status: tk.StringVar,
        refresh_button: ttk.Button,
        fields: dict[str, tk.StringVar],
    ) -> None:
        refresh_button.configure(state="disabled")
        status.set("Loading account information...")
        threading.Thread(
            target=self._load_account_info,
            args=(popup, status, refresh_button, fields),
            daemon=True,
        ).start()

    def _load_account_info(
        self,
        popup: tk.Toplevel,
        status: tk.StringVar,
        refresh_button: ttk.Button,
        fields: dict[str, tk.StringVar],
    ) -> None:
        try:
            membership = self.usenet_browser.request_account_membership()
            usage = self.usenet_browser.request_account_stats()
            account_info = parse_account_info(membership, usage)
        except (DeepbridError, UsenetFinderError, ValueError) as error:
            self.events.put(
                AccountInfoLoadedEvent(
                    popup,
                    status,
                    refresh_button,
                    fields,
                    None,
                    str(error),
                )
            )
        else:
            self.events.put(
                AccountInfoLoadedEvent(
                    popup,
                    status,
                    refresh_button,
                    fields,
                    account_info,
                    None,
                )
            )

    def _toggle_console(self) -> None:
        self.console_visible = not self.console_visible
        if self.console_visible:
            self.panes.add(self.console_frame, weight=1)
            self.console_button.configure(text="Hide console")
            self.root.after(200, self._position_console_pane)
        else:
            self.panes.forget(self.console_frame)
            self.console_button.configure(text="Show console")

    def _position_console_pane(self) -> None:
        if len(self.panes.panes()) != 2:
            return
        pane_height = self.panes.winfo_height()
        if pane_height > 180:
            top_height = min(pane_height - 125, max(90, int(pane_height * 0.62)))
            self.panes.sashpos(0, top_height)

    def _persist_theme(self) -> None:
        self.secure_store.set_setting("dark_theme", "true" if self.dark_theme else "false")

    def _toggle_theme(self) -> None:
        self.dark_theme = not self.dark_theme
        self._persist_theme()
        self._apply_theme()
        self.theme_button.configure(text="Light mode" if self.dark_theme else "Dark mode")

    def _fill_navigation_button_image(
        self,
        image: tk.PhotoImage,
        fill: str,
        border: str,
    ) -> None:
        image.blank()
        for y in range(11):
            for x in range(11):
                outer_x = min(max(x, 4), 6)
                outer_y = min(max(y, 4), 6)
                if (x - outer_x) ** 2 + (y - outer_y) ** 2 > 16:
                    continue
                inner_x = min(max(x - 1, 3), 5)
                inner_y = min(max(y - 1, 3), 5)
                color = (
                    fill
                    if (x - 1 - inner_x) ** 2 + (y - 1 - inner_y) ** 2 <= 9
                    else border
                )
                image.put(color, (x, y))

    def _apply_theme(self) -> None:
        style = ttk.Style(self.root)
        style.theme_use("clam")
        if self.dark_theme:
            colors = {
                "background": "#202522",
                "surface": "#2b332f",
                "foreground": "#e8eee9",
                "disabled_foreground": "#7f8983",
                "error": "#ff7070",
                "field": "#171c19",
                "accent": "#6d91ff",
                "navigation_active": "#5578d8",
                "progress_border": "#56615b",
                "heading_active": "#3b4841",
                "selection": "#2e426e",
                "scrollbar": "#56615b",
                "scrollbar_active": "#6a766f",
                "scrollbar_trough": "#2b332f",
            }
        else:
            colors = {
                "background": "#edf2ee",
                "surface": "#ffffff",
                "foreground": "#202b25",
                "disabled_foreground": "#89928c",
                "error": "#b00020",
                "field": "#ffffff",
                "accent": "#3569f6",
                "navigation_active": "#dbe6ff",
                "progress_border": "#aab5c2",
                "heading_active": "#dbe6ff",
                "selection": "#dbe6ff",
                "scrollbar": "#d7ded9",
                "scrollbar_active": "#c3cec8",
                "scrollbar_trough": "#f3f6f4",
            }
        self.theme_colors = colors
        self.root.configure(background=colors["background"])
        style.configure(".", background=colors["background"], foreground=colors["foreground"])
        style.configure("TFrame", background=colors["background"])
        if not hasattr(self, "_navigation_button_images"):
            self._navigation_button_images = {
                name: tk.PhotoImage(master=self.root, width=11, height=11)
                for name in (
                    "normal",
                    "hover",
                    "active",
                    "active_hover",
                )
            }
            button_layout = style.layout("TButton")
            button_content = [
                (name, {**options, "border": 4})
                for name, options in button_layout[0][1]["children"]
            ]
            style.element_create(
                "NavigationButton.border",
                "image",
                self._navigation_button_images["normal"],
                ("active", self._navigation_button_images["hover"]),
                ("pressed", self._navigation_button_images["hover"]),
                border=(4, 4, 4, 4),
                sticky="nswe",
            )
            style.element_create(
                "NavigationActiveButton.border",
                "image",
                self._navigation_button_images["active"],
                ("active", self._navigation_button_images["active_hover"]),
                ("pressed", self._navigation_button_images["active_hover"]),
                border=(4, 4, 4, 4),
                sticky="nswe",
            )
            style.layout(
                "Navigation.TButton",
                [
                    ("NavigationButton.border", {"sticky": "nswe"}),
                    *button_content,
                ],
            )
            style.layout(
                "NavigationActive.TButton",
                [
                    ("NavigationActiveButton.border", {"sticky": "nswe"}),
                    *button_content,
                ],
            )
        self._fill_navigation_button_image(
            self._navigation_button_images["normal"],
            colors["surface"],
            colors["progress_border"],
        )
        self._fill_navigation_button_image(
            self._navigation_button_images["hover"],
            colors["accent"],
            colors["progress_border"],
        )
        self._fill_navigation_button_image(
            self._navigation_button_images["active"],
            colors["navigation_active"],
            colors["progress_border"],
        )
        self._fill_navigation_button_image(
            self._navigation_button_images["active_hover"],
            colors["accent"],
            colors["progress_border"],
        )
        style.configure(
            "NavigationTabRule.TFrame",
            background=colors["progress_border"],
        )
        style.configure("TLabel", background=colors["background"], foreground=colors["foreground"])
        style.configure(
            "ApiKeyWarning.TLabel",
            background=colors["background"],
            foreground=colors["error"],
        )
        style.configure("TButton", background=colors["surface"], foreground=colors["foreground"], padding=(9, 5))
        style.configure(
            "Navigation.TButton",
            background=colors["surface"],
            foreground=colors["foreground"],
            padding=(9, 5),
        )
        style.configure(
            "NavigationActive.TButton",
            background=colors["navigation_active"],
            foreground=colors["foreground"],
            padding=(9, 5),
        )
        style.map(
            "Navigation.TButton",
            background=[
                ("active", colors["surface"]),
                ("pressed", colors["surface"]),
            ],
        )
        style.map(
            "NavigationActive.TButton",
            background=[
                ("active", colors["navigation_active"]),
                ("pressed", colors["navigation_active"]),
            ],
        )
        style.map(
            "TButton",
            background=[("disabled", colors["surface"]), ("active", colors["accent"])],
            foreground=[
                ("disabled", colors["disabled_foreground"]),
                ("active", colors["foreground"]),
            ],
        )
        style.configure(
            "TCheckbutton",
            background=colors["background"],
            foreground=colors["foreground"],
            indicatorcolor=colors["field"],
        )
        style.map(
            "TCheckbutton",
            background=[("active", colors["heading_active"])],
            foreground=[("active", colors["foreground"])],
            indicatorcolor=[("selected", colors["accent"]), ("!selected", colors["field"])],
        )
        style.configure(
            "TRadiobutton",
            background=colors["background"],
            foreground=colors["foreground"],
            indicatorcolor=colors["field"],
        )
        style.map(
            "TRadiobutton",
            background=[("active", colors["heading_active"])],
            foreground=[("active", colors["foreground"])],
            indicatorcolor=[
                ("selected", colors["accent"]),
                ("!selected", colors["field"]),
            ],
        )
        style.configure("TEntry", fieldbackground=colors["field"], foreground=colors["foreground"])
        style.configure(
            "FormHint.TLabel",
            background=colors["background"],
            foreground=colors["disabled_foreground"],
        )
        style.configure(
            "TCombobox",
            fieldbackground=colors["field"],
            foreground=colors["foreground"],
            background=colors["surface"],
            arrowcolor=colors["foreground"],
        )
        style.configure(
            "TSpinbox",
            fieldbackground=colors["field"],
            foreground=colors["foreground"],
            background=colors["surface"],
            arrowcolor=colors["foreground"],
        )
        style.map(
            "TCombobox",
            fieldbackground=[("disabled", colors["field"]), ("readonly", colors["field"])],
            foreground=[
                ("disabled", colors["disabled_foreground"]),
                ("readonly", colors["foreground"]),
            ],
        )
        style.map(
            "TSpinbox",
            fieldbackground=[("disabled", colors["field"])],
            foreground=[("disabled", colors["disabled_foreground"])],
        )
        style.configure("Treeview", background=colors["surface"], fieldbackground=colors["surface"], foreground=colors["foreground"], rowheight=25)
        style.configure("Treeview.Heading", background=colors["background"], foreground=colors["foreground"])
        style.map(
            "Treeview.Heading",
            background=[("active", colors["heading_active"])],
            foreground=[("active", colors["foreground"])],
        )
        style.map("Treeview", background=[("selected", colors["selection"])], foreground=[("selected", colors["foreground"])])
        style.configure("Horizontal.TProgressbar", troughcolor=colors["surface"], background=colors["accent"])
        style.configure(
            "TScrollbar",
            background=colors["scrollbar"],
            troughcolor=colors["scrollbar_trough"],
            bordercolor=colors["scrollbar_trough"],
            arrowcolor=colors["foreground"],
            darkcolor=colors["scrollbar"],
            lightcolor=colors["scrollbar"],
        )
        style.map(
            "TScrollbar",
            background=[("active", colors["scrollbar_active"]), ("pressed", colors["scrollbar_active"])],
        )
        if self.file_host_links_input is not None:
            try:
                self.file_host_links_input.configure(
                    background=colors["field"],
                    foreground=colors["foreground"],
                    insertbackground=colors["foreground"],
                    selectbackground=colors["selection"],
                    selectforeground=colors["foreground"],
                )
            except tk.TclError:
                pass
        self.console.configure(
            background=colors["field"],
            foreground=colors["foreground"],
            insertbackground=colors["foreground"],
            selectbackground=colors["selection"],
            selectforeground=colors["foreground"],
        )
        self._set_navigation_icon(self.active_tab)
        self._position_progress_indicators()
        self._log("Dark theme enabled." if self.dark_theme else "Light theme enabled.")

    def _log(self, message: str) -> None:
        self.events.put(LogEvent(time.strftime("%H:%M:%S"), message))

    def _install_console_capture(self) -> None:
        self._previous_stdout = sys.stdout
        self._previous_stderr = sys.stderr
        self._previous_excepthook = sys.excepthook
        self._previous_thread_excepthook = threading.excepthook
        self._previous_callback_exception = self.root.report_callback_exception
        self._stdout_capture = _ConsoleStream(self._log)
        self._stderr_capture = _ConsoleStream(self._log)
        self._exception_handler = self._report_exception
        self._thread_exception_handler = self._report_thread_exception
        sys.stdout = self._stdout_capture
        sys.stderr = self._stderr_capture
        sys.excepthook = self._exception_handler
        threading.excepthook = self._thread_exception_handler
        self.root.report_callback_exception = self._exception_handler

    def _report_exception(self, exc_type, exc_value, exc_traceback) -> None:
        details = "".join(traceback.format_exception(exc_type, exc_value, exc_traceback)).rstrip()
        self.events.put(LogEvent(time.strftime("%H:%M:%S"), details, is_exception=True))

    def _report_thread_exception(self, args) -> None:
        self._report_exception(args.exc_type, args.exc_value, args.exc_traceback)

    def _restore_console_capture(self) -> None:
        if sys.stdout is self._stdout_capture:
            sys.stdout = self._previous_stdout
        if sys.stderr is self._stderr_capture:
            sys.stderr = self._previous_stderr
        if sys.excepthook is self._exception_handler:
            sys.excepthook = self._previous_excepthook
        if threading.excepthook is self._thread_exception_handler:
            threading.excepthook = self._previous_thread_excepthook
        if self.root.report_callback_exception == self._exception_handler:
            self.root.report_callback_exception = self._previous_callback_exception

    def _maybe_start_downloads_on_startup(self) -> None:
        if not self.startup_download_check_pending:
            return
        self.startup_download_check_pending = False
        if self.api_key_problem_shown:
            return
        should_start = self.store.recovered_work or self.auto_start_downloads.get()
        if not should_start or not self.api_key.get().strip() or self.store.next_item() is None:
            return
        self.root.after(300, self._start)

    def _start(self) -> None:
        if self.worker and self.worker.is_alive():
            return
        api_key = self.api_key.get().strip()
        key_error = validate_api_key(api_key)
        if key_error:
            self._show_api_key_dialog("API key required", key_error)
            return
        folder_error = validate_output_folder(self.output_dir_text.get())
        if folder_error:
            messagebox.showerror("Download folder unavailable", folder_error)
            self.status_text.set("Choose a valid download folder")
            self._log(folder_error.replace("\n", " "))
            return
        if self.key_save_after:
            self.root.after_cancel(self.key_save_after)
            self.key_save_after = None
        if not self._persist_api_key():
            messagebox.showerror("Secure storage unavailable", "The API key could not be saved securely.")
            return
        if not self.store.next_item():
            remaining = self.store.list_items()
            if any(item.status == QueueStatus.QUEUED and item.enabled for item in remaining):
                self.status_text.set("No queued links have an available supported host")
            else:
                self.status_text.set("Queue is empty")
            return
        self.stop_event.clear()
        runner = QueueRunner(
            self.store,
            api_key,
            self.output_dir,
            self.events,
            self.stop_event,
            self.active_cancel_events,
            self._log,
            refresh_usenet_link=self._refresh_usenet_download_link,
        )
        self.worker = threading.Thread(target=runner.run, daemon=True)
        self.worker.start()
        self._queue_active = True
        self.start_button.configure(state="disabled")
        self._sync_pause_button_state()
        self.status_text.set("Running")
        self._log("Download queue started.")

    def _pause(self) -> None:
        self.stop_event.set()
        for cancel_event in self.active_cancel_events.values():
            cancel_event.set()
        self.status_text.set("Pausing after the current network read...")
        self._sync_pause_button_state()
        self._log("Pause requested; current partial download will be kept.")

    def _sync_pause_button_state(self) -> None:
        worker_running = self.worker is not None and self.worker.is_alive()
        can_pause = self._queue_active and worker_running and not self.stop_event.is_set()
        self.stop_button.configure(state="normal" if can_pause else "disabled")

    def _refresh_rows(self) -> None:
        self.queue_table_view.refresh()

    @staticmethod
    def _average_completed_size(items) -> float | None:
        completed_sizes = [
            item.total
            for item in items
            if item.status == QueueStatus.COMPLETED and item.total is not None and item.total > 0
        ]
        return sum(completed_sizes) / len(completed_sizes) if completed_sizes else None

    def _update_queue_progress(self, items) -> None:
        enabled_items = [item for item in items if item.enabled]
        total_count = len(enabled_items)
        if not total_count:
            self.progress_value.set(0)
            self.queue_progress_text.set("Queue: 0/0 files (0%)")
            return

        settled_statuses = QueueStatus.SETTLED
        settled_count = sum(item.status in settled_statuses for item in enabled_items)
        active_item = next(
            (item for item in enabled_items if item.status == QueueStatus.DOWNLOADING),
            None,
        )
        active_fraction = 0.0
        if active_item is not None:
            expected_size = active_item.total or self._average_completed_size(items)
            if expected_size is not None and expected_size > 0:
                active_fraction = min(
                    1.0,
                    max(0.0, active_item.downloaded / expected_size),
                )

        progress_percent = min(
            100.0,
            (settled_count + active_fraction) * 100 / total_count,
        )
        self.progress_value.set(progress_percent)
        self.queue_progress_text.set(
            f"Queue: {settled_count}/{total_count} files ({progress_percent:.0f}%)"
        )

    def _update_total_eta(self, items, speed: float) -> None:
        pending = [
            item for item in items
            if item.enabled and item.status in QueueStatus.ACTIVE
        ]
        if not pending:
            self.total_eta_text.set("Total remaining: 0s")
            return
        unknown_sizes = sum(item.total is None for item in pending)
        bytes_left = sum(
            max(0, item.total - item.downloaded)
            for item in pending
            if item.total is not None
        )
        average_completed_size = self._average_completed_size(items)
        if unknown_sizes and average_completed_size is not None:
            bytes_left += round(unknown_sizes * average_completed_size)

        if bytes_left == 0:
            if unknown_sizes:
                self.total_eta_text.set(f"Total remaining: calculating ({unknown_sizes} size(s) unknown)")
            else:
                self.total_eta_text.set("Total remaining: 0s")
        elif speed > 0:
            estimate = format_duration(bytes_left / speed)
            if unknown_sizes:
                if average_completed_size is not None:
                    average_size_text = format_bytes(round(average_completed_size))
                    self.total_eta_text.set(
                        f"Total remaining: ~{estimate} ({unknown_sizes} unknown @ avg {average_size_text})"
                    )
                else:
                    self.total_eta_text.set(f"Known remaining: {estimate}; {unknown_sizes} size(s) unknown")
            else:
                self.total_eta_text.set(f"Total remaining: {estimate}")
        else:
            if unknown_sizes:
                self.total_eta_text.set(f"Known remaining: calculating; {unknown_sizes} size(s) unknown")
            else:
                self.total_eta_text.set("Total remaining: calculating")

    def _process_events(self) -> None:
        while True:
            try:
                event = self.events.get_nowait()
            except queue.Empty:
                break
            if isinstance(event, ApiKeyCheckEvent):
                try:
                    if event.button is not None:
                        event.button.configure(state="normal")
                    if event.status is not None:
                        event.status.set(event.message)
                except tk.TclError:
                    continue
            elif isinstance(event, StartupApiKeyProblemEvent):
                self._open_api_key_settings_for_problem(event.message)
            elif isinstance(event, UpdateCheckEvent):
                self._handle_update_check(event)
            elif isinstance(event, UpdateProgressEvent):
                try:
                    if not event.popup.winfo_exists():
                        continue
                    maximum = max(event.total, 1)
                    percent = min(100, event.received * 100 / maximum)
                    event.update_progress.configure(maximum=maximum, value=event.received)
                    event.update_status.set(f"Downloading {event.version}: {percent:.0f}%")
                except tk.TclError:
                    continue
            elif isinstance(event, UpdateDownloadedEvent):
                try:
                    launch_update_helper(event.staged_path)
                except UpdateInstallError as error:
                    event.staged_path.unlink(missing_ok=True)
                    self.status_text.set(f"Update install failed: {error}")
                    self._log(f"Could not install update {event.version}: {error}")
                    try:
                        if event.popup.winfo_exists():
                            event.popup.destroy()
                    except tk.TclError:
                        pass
                    messagebox.showerror("Update failed", str(error), parent=self.root)
                else:
                    self.status_text.set(f"Installing {event.version}; restarting...")
                    self._log(f"Installing update {event.version}; restarting the application.")
                    try:
                        if event.popup.winfo_exists():
                            event.popup.destroy()
                    except tk.TclError:
                        pass
                    self._close()
                    return
            elif isinstance(event, UpdateDownloadFailedEvent):
                self.status_text.set(f"Update download failed: {event.message}")
                self._log(f"Update download failed: {event.message}")
                try:
                    if event.popup.winfo_exists():
                        event.update_status.set(f"Download failed: {event.message}")
                        if event.check_button is not None:
                            event.check_button.configure(state="normal")
                        event.update_progress.pack_forget()
                        messagebox.showerror(
                            "Update download failed",
                            event.message,
                            parent=event.popup,
                        )
                except tk.TclError:
                    pass
            elif isinstance(event, StartupUpdateEvent):
                self._prompt_startup_update(event.release, event.asset)
            elif isinstance(event, RefreshEvent):
                self._refresh_rows()
            elif isinstance(event, HostsLoadedEvent):
                self.hosts = event.hosts
                self.host_limits = event.limits
                self.secure_store.set_setting("hosts", json.dumps(self.hosts))
                self._apply_host_statuses(self.hosts)
                self._hosts_refreshing = False
                self._update_file_host_dialog_controls()
                self.status_text.set(f"Loaded {len(self.hosts)} supported hosts")
                self._log(f"Loaded availability for {len(self.hosts)} supported hosts.")
                self._refresh_rows()
                if self._hosts_popup_update is not None:
                    self._hosts_popup_update(
                        self.hosts,
                        self.host_limits,
                        event.limits_error,
                        status_code=event.limits_error_status,
                    )
                if event.limits_error_status == 401:
                    self._open_api_key_settings_for_problem(
                        "Deepbrid rejected the configured API key (HTTP 401)."
                    )
                self._maybe_start_downloads_on_startup()
            elif isinstance(event, HostsErrorEvent):
                self._hosts_refreshing = False
                self.status_text.set(f"Host refresh failed: {event.message[:90]}")
                self._log(event.message)
                self._update_file_host_dialog_controls()
                self._refresh_rows()
                if event.status_code == 401:
                    self._open_api_key_settings_for_problem(
                        "Deepbrid rejected the configured API key (HTTP 401)."
                    )
                if event.status_code != 401:
                    self._maybe_start_downloads_on_startup()
                if self._hosts_popup_update is not None:
                    self._hosts_popup_update(
                        self.hosts,
                        self.host_limits,
                        None,
                        refresh_error=event.message,
                        status_code=event.status_code,
                    )
            elif isinstance(event, AccountInfoLoadedEvent):
                try:
                    if not event.popup.winfo_exists():
                        continue
                    event.refresh_button.configure(state="normal")
                    if event.error:
                        event.status.set(event.error)
                        self._log(f"Could not load Deepbrid account information: {event.error}")
                        continue
                    if event.account_info is None:
                        event.status.set("Deepbrid returned no account information.")
                        continue
                    info = event.account_info
                    event.fields["membership"].set(info.membership)
                    event.fields["expiration"].set(info.expiration_date.isoformat())
                    event.fields["days_remaining"].set(
                        f"{info.days_remaining} days"
                        if info.days_remaining >= 0
                        else f"Expired {-info.days_remaining} days ago"
                    )
                    event.fields["total_downloads"].set(str(info.total_downloads))
                    event.fields["bandwidth_used"].set(info.bandwidth_used)
                    event.fields["active_torrents"].set(str(info.active_torrents))
                    event.fields["nzbs"].set(str(info.nzbs))
                    event.status.set("Account information updated.")
                except tk.TclError:
                    continue
            elif isinstance(event, UsenetUploadFinishedEvent):
                event.on_finished(event.upload, event.error)
            elif isinstance(event, LogEvent):
                if self.append_output_log_enabled:
                    try:
                        append_output_log_line(
                            Path(self.append_output_log_path.get()),
                            event.timestamp,
                            event.message,
                        )
                    except OSError as error:
                        self.append_output_log_enabled = False
                        try:
                            self.secure_store.set_setting(
                                OUTPUT_LOG_ENABLED_SETTING,
                                "false",
                            )
                        except (OSError, sqlite3.Error):
                            pass
                        if not self._output_log_error_reported:
                            self._output_log_error_reported = True
                            failure_message = (
                                f"Output file logging disabled after an append failure: {error}"
                            )
                            self.status_text.set(failure_message)
                            self.console.configure(state="normal")
                            self.console.insert(
                                "end",
                                f"[{event.timestamp}] {failure_message}\n",
                            )
                            self.console.see("end")
                            self.console.configure(state="disabled")
                if event.is_exception and not self.console_visible:
                    self._toggle_console()
                self.console.configure(state="normal")
                self.console.insert("end", f"[{event.timestamp}] {event.message}\n")
                self.console.see("end")
                self.console.configure(state="disabled")
            elif isinstance(event, StatusEvent):
                if event.message.startswith("Link retry "):
                    self.item_status_messages[event.item_id] = event.message
                else:
                    self.item_status_messages.pop(event.item_id, None)
                self.status_text.set(event.message)
                self._refresh_rows()
            elif isinstance(event, ApiKeyErrorEvent):
                title = (
                    "Invalid API key"
                    if event.status_code == 401
                    else "API key validation failed"
                )
                self.status_text.set(
                    "Invalid API key"
                    if event.status_code == 401
                    else "Could not validate API key"
                )
                self._log(event.message)
                if event.status_code == 401:
                    self._show_api_key_dialog(title, event.message)
                else:
                    messagebox.showerror(title, event.message)
            elif isinstance(event, ProgressEvent):
                if event.speed > 0:
                    self.item_speeds[event.item_id] = smooth_rate(
                        self.item_speeds.get(event.item_id, 0),
                        event.speed,
                        0.2,
                    )
                    self.average_transfer_speed = smooth_rate(
                        self.average_transfer_speed,
                        event.speed,
                    )
                self._refresh_rows()
            elif isinstance(event, WorkerDoneEvent):
                self._queue_active = False
                self.start_button.configure(state="normal")
                self._sync_pause_button_state()
                self.status_text.set("Paused" if self.stop_event.is_set() else "Queue complete")
                self._refresh_rows()
            else:
                raise TypeError(f"Unsupported background event: {event!r}")
        now = time.monotonic()
        if now - self.last_eta_refresh >= 1:
            if self.worker and self.worker.is_alive():
                self._refresh_rows()
            self.last_eta_refresh = now
        self._sync_pause_button_state()
        self.root.after(1000, self._process_events)

    @staticmethod
    def _format_progress(downloaded: int, total: int | None) -> str:
        if total:
            return f"{min(100, downloaded * 100 / total):.1f}%"
        if downloaded:
            return f"{downloaded / (1024 * 1024):.1f} MB"
        return ""

    def _close(self) -> None:
        if self.closing:
            return
        self.closing = True
        self._persist_file_host_links_draft()
        self._persist_theme()
        self.stop_event.set()
        for cancel_event in self.active_cancel_events.values():
            cancel_event.set()
        if self.worker and self.worker.is_alive():
            self.status_text.set("Stopping download before closing...")
            self._log("Application close requested; waiting for the active download to stop safely.")
            self.root.after(100, self._finish_close)
            return
        self._finish_close()

    def _finish_close(self) -> None:
        if self.worker and self.worker.is_alive():
            self.root.after(100, self._finish_close)
            return
        self._prune_deleted_tcl_commands()
        self._restore_console_capture()
        self.root.destroy()

    def _prune_deleted_tcl_commands(self) -> None:
        commands = getattr(self.root, "_tclCommands", None)
        if not commands:
            return
        registered_commands = set(
            self.root.tk.splitlist(self.root.tk.call("info", "commands"))
        )
        stale_commands = [
            command for command in commands if command not in registered_commands
        ]
        if stale_commands:
            commands[:] = [
                command for command in commands if command in registered_commands
            ]
            self._log(
                "Skipped cleanup of "
                f"{len(stale_commands)} Tcl callback(s) already removed during shutdown."
            )


def _show_startup_error(root: tk.Tk, details: str) -> None:
    for child in root.winfo_children():
        child.destroy()
    root.title("Deepbrid Downloader - startup error")
    root.geometry("900x500")
    frame = ttk.Frame(root, padding=12)
    frame.pack(fill="both", expand=True)
    frame.rowconfigure(0, weight=1)
    frame.columnconfigure(0, weight=1)
    output = tk.Text(frame, wrap="word")
    output.grid(row=0, column=0, sticky="nsew")
    scrollbar = ttk.Scrollbar(frame, orient="vertical", command=output.yview)
    scrollbar.grid(row=0, column=1, sticky="ns")
    output.configure(yscrollcommand=scrollbar.set)
    output.insert("end", f"Application startup failed:\n\n{details}")
    output.configure(state="disabled")
    ttk.Button(frame, text="Close", command=root.destroy).grid(row=1, column=0, sticky="e", pady=(8, 0))


def main() -> None:
    try:
        instance_lock = acquire_single_instance(APP_DATA_DIR)
    except Exception:
        root = tk.Tk()
        _show_startup_error(root, traceback.format_exc())
        root.mainloop()
        return
    if instance_lock is None:
        root = tk.Tk()
        root.withdraw()
        messagebox.showinfo(
            "Already running",
            "Deepbrid Downloader is already running. Switch to the open window instead.",
            parent=root,
        )
        root.destroy()
        return
    root = DndTk()
    try:
        DownloaderApp(root)
    except Exception:
        _show_startup_error(root, traceback.format_exc())
    root.mainloop()


if __name__ == "__main__":
    main()