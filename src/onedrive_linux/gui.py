"""
PySide6 Desktop GUI, System Tray, Dual-Account Manager, Custom Sync Directories Manager,
Auto-Discovery of SharePoint Shortcuts, and Single-Per-Org Entra App Provisioning Wizard
for OneDrive for Linux.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Dict, Optional, Tuple

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QIcon
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QRadioButton,
    QStatusBar,
    QSystemTrayIcon,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from . import CANONICAL_ENTRA_APP_NAME, __version__
from .auth import DEFAULT_SCOPES, EntraAuthManager
from .config import (
    DEFAULT_PERSONAL_CLIENT_ID,
    ConfigManager,
    CustomSyncDirConfig,
)
from .dbus_service import OneDriveDBusBridge
from .dolphin_installer import (
    are_dolphin_plugins_installed,
    ensure_logout_reboot_unmount_task_installed,
    get_dolphin_status_report,
    install_dolphin_plugins,
    open_folder_in_dolphin,
)
from .fuse_fs import OneDriveFuseFS, start_fuse_unmount_watchdog, unmount_all_onedrive_fuse
from .sync_engine import SyncEngine

ASSETS_ICONS_DIRS = [
    Path("/app/share/onedrive-linux/assets/icons"),
    Path(__file__).resolve().parent.parent.parent / "assets" / "icons",
    Path.home() / ".local/share/icons/hicolor/scalable/emblems",
    Path.home() / ".local/share/icons/hicolor/scalable/apps",
]
_ICON_CACHE: Dict[str, QIcon] = {}


def load_onedrive_icon(name: str = "org.onedrive.LinuxClient.svg") -> QIcon:
    if name in _ICON_CACHE:
        return _ICON_CACHE[name]
    for d in ASSETS_ICONS_DIRS:
        candidate = d / name
        if candidate.exists():
            icon = QIcon(str(candidate))
            _ICON_CACHE[name] = icon
            return icon
    icon = QIcon.fromTheme(name.replace(".svg", ""), QIcon.fromTheme("folder-cloud"))
    _ICON_CACHE[name] = icon
    return icon


class EntraAppPromptDialog(QDialog):
    """
    Prompts the user when signing into a Business account that requires an Entra ID Application.
    Enforces the fixed canonical application name ('OneDrive-Linux-Flatpak-Sync') so that
    only 1 Entra App per organization is ever created, and saves the App ID & metadata to config.json.
    """

    def __init__(self, tenant_domain: str, auth_manager: EntraAuthManager, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.tenant_domain = tenant_domain or "organizations"
        self.auth_manager = auth_manager
        self.setWindowTitle(f"Entra ID App Required — {CANONICAL_ENTRA_APP_NAME}")
        self.setMinimumWidth(620)
        self._build_ui()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)

        banner = QLabel(
            f"<b>Business Account Sign-In ({self.tenant_domain})</b><br>"
            f"An Entra ID App Registration is required for this organization. "
            f"To guarantee <b>only 1 app per organization</b> is used, the application name is locked to:<br>"
            f"<code><b>{CANONICAL_ENTRA_APP_NAME}</b></code><br><br>"
            f"<b>User-Based Delegated Permissions Only:</b> <code>{', '.join(DEFAULT_SCOPES)}</code> "
            f"(strictly limited to files the signed-in user already has permission to access)."
        )
        banner.setWordWrap(True)
        layout.addWidget(banner)

        form = QFormLayout()
        self.app_name_edit = QLineEdit(CANONICAL_ENTRA_APP_NAME)
        self.app_name_edit.setReadOnly(True)
        form.addRow("Canonical Entra App Name (Fixed):", self.app_name_edit)

        self.tenant_edit = QLineEdit(self.tenant_domain)
        form.addRow("Organization Tenant / Domain:", self.tenant_edit)
        layout.addLayout(form)

        mode_group = QGroupBox("Provisioning / Lookup Method")
        mode_layout = QVBoxLayout(mode_group)

        self.radio_auto = QRadioButton(
            f"Auto-check / Create '{CANONICAL_ENTRA_APP_NAME}' in Entra ID via Microsoft Graph (reuses existing org app if present)"
        )
        self.radio_auto.setChecked(True)
        mode_layout.addWidget(self.radio_auto)

        self.admin_token_edit = QLineEdit()
        self.admin_token_edit.setPlaceholderText(
            "Optional: Paste Graph Admin Bearer Token (or leave blank to sign in via Admin Bootstrap)"
        )
        mode_layout.addWidget(self.admin_token_edit)

        self.radio_manual = QRadioButton(
            f"Enter existing '{CANONICAL_ENTRA_APP_NAME}' Application (Client) ID for this organization"
        )
        mode_layout.addWidget(self.radio_manual)

        self.client_id_edit = QLineEdit()
        self.client_id_edit.setPlaceholderText("xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx")
        mode_layout.addWidget(self.client_id_edit)

        cli_label = QLabel("One-line Azure CLI command (checks for existing org app first, creates only if missing):")
        mode_layout.addWidget(cli_label)

        self.cli_box = QTextEdit()
        self.cli_box.setReadOnly(True)
        self.cli_box.setMaximumHeight(68)
        self.cli_box.setPlainText(EntraAuthManager.get_azure_cli_create_command(self.tenant_domain))
        mode_layout.addWidget(self.cli_box)

        layout.addWidget(mode_group)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def get_result(self) -> Tuple[bool, Optional[str], Optional[str], str]:
        """Returns (auto_create, manual_client_id, admin_token, tenant_domain)."""
        tenant = self.tenant_edit.text().strip() or self.tenant_domain
        if self.radio_manual.isChecked():
            return False, self.client_id_edit.text().strip(), None, tenant
        return True, None, self.admin_token_edit.text().strip() or None, tenant


class UiSignalBridge(QObject):
    status_updated = Signal(str, str)
    async_task_done = Signal(bool, str, str)  # (success, title, message)
    show_window_requested = Signal()
    quit_requested = Signal()


class OneDriveMainWindow(QMainWindow):
    """Main Desktop Window for OneDrive for Linux."""

    def __init__(
        self,
        config: ConfigManager,
        engine: SyncEngine,
        fuse_fs: OneDriveFuseFS,
        dbus_bridge: OneDriveDBusBridge,
    ):
        super().__init__()
        self.config = config
        self.engine = engine
        self.fuse_fs = fuse_fs
        self.dbus_bridge = dbus_bridge
        self.auth = self.engine.graph.auth
        self._updating_account_combo = False
        self._closing_for_quit = False
        self._cleaned_up = False
        self.tray: Optional[QSystemTrayIcon] = None

        self.setWindowTitle(f"OneDrive for Linux (Flatpak Edition v{__version__})")
        self.setWindowIcon(load_onedrive_icon())
        self.resize(1080, 720)

        self._refresh_timer = QTimer(self)
        self._refresh_timer.setSingleShot(True)
        self._refresh_timer.setInterval(180)
        self._refresh_timer.timeout.connect(self.refresh_all_views)

        self._signals = UiSignalBridge()
        self._signals.status_updated.connect(self._on_status_signal)
        self._signals.async_task_done.connect(self._on_async_task_done)
        self._signals.show_window_requested.connect(self.bring_to_front)
        self._signals.quit_requested.connect(self.quit_application)
        self.engine.add_status_listener(lambda p, s: self._signals.status_updated.emit(p, s))
        self.dbus_bridge.set_window_callbacks(
            show_cb=lambda: self._signals.show_window_requested.emit(),
            quit_cb=lambda: self._signals.quit_requested.emit(),
        )

        # Auto-install bundled Dolphin plugins and logout/reboot FUSE unmount tasks
        try:
            ensure_logout_reboot_unmount_task_installed()
            if not are_dolphin_plugins_installed():
                install_dolphin_plugins()
        except Exception:
            pass

        start_fuse_unmount_watchdog(self.config.config_path)

        self._build_ui()
        self._setup_tray()
        self.refresh_all_views()

        # Auto-sync root & auto-discover SharePoint shortcuts in background when signed in
        if self.config.get_active_account():
            def _startup_sync():
                for acct in self.config.list_accounts():
                    try:
                        if acct.account_type == "business":
                            self.engine.auto_discover_sharepoint_shortcuts(
                                index_children=True,
                                account_id=acct.account_id,
                            )
                        else:
                            self.engine.sync_folder_metadata("/", recursive=False, account_id=acct.account_id)
                    except Exception:
                        pass
                for cdir in self.config.list_custom_sync_dirs():
                    if cdir.enabled and cdir.sync_mode in ("on_demand", "on_demand_fuse", "online-only"):
                        try:
                            self.engine.sync_custom_directory(cdir)
                        except Exception:
                            pass

            self._run_in_background(
                "Syncing OneDrive root, SharePoint shortcuts & mounting On-Demand custom directories...",
                _startup_sync,
                show_popup_on_success=False,
            )

    def _run_in_background(
        self,
        status_msg: str,
        fn,
        success_title: str = "Completed",
        success_msg: str = "",
        show_popup_on_success: bool = False,
    ) -> None:
        self.status_bar.showMessage(status_msg)

        def worker():
            try:
                res = fn()
                msg = success_msg(res) if callable(success_msg) else (success_msg or status_msg)
                self._signals.async_task_done.emit(True, success_title if show_popup_on_success else "", msg)
            except Exception as exc:
                self._signals.async_task_done.emit(False, "Operation Error", str(exc))

        threading.Thread(target=worker, daemon=True).start()

    def _on_async_task_done(self, success: bool, title: str, message: str) -> None:
        self._refresh_timer.start()
        self.status_bar.showMessage(message, 6000)
        if not success:
            QMessageBox.warning(self, title or "Error", message)
        elif title:
            QMessageBox.information(self, title, message)

    def _build_ui(self) -> None:
        central = QWidget(self)
        self.setCentralWidget(central)
        main_layout = QVBoxLayout(central)

        header = QHBoxLayout()
        title_lbl = QLabel(
            "<h2>OneDrive for Linux</h2>"
            "<span>On-Demand FUSE • Dual Accounts (Personal & Business) • Auto SharePoint Shortcuts • Custom Sync Folders • Dolphin KF6 Plugin</span>"
        )
        header.addWidget(title_lbl, 1)

        header.addWidget(QLabel("<b>Active Account:</b>"))
        self.account_combo = QComboBox()
        self.account_combo.setMinimumWidth(260)
        self.account_combo.currentIndexChanged.connect(self._on_account_combo_changed)
        header.addWidget(self.account_combo)

        self.mount_btn = QPushButton("Mount ~/OneDrive (FUSE)")
        self.mount_btn.clicked.connect(self._toggle_fuse_mount)
        header.addWidget(self.mount_btn)

        btn_open_dolphin = QPushButton("Open in Dolphin")
        btn_open_dolphin.clicked.connect(lambda: self._open_path_in_dolphin(str(self.config.mount_path)))
        header.addWidget(btn_open_dolphin)

        main_layout.addLayout(header)

        self.tabs = QTabWidget()
        main_layout.addWidget(self.tabs, 1)

        self._build_files_tab()
        self._build_custom_dirs_tab()
        self._build_sharepoint_tab()
        self._build_accounts_tab()
        self._build_dolphin_tab()

        self.status_bar = QStatusBar()
        self.setStatusBar(self.status_bar)
        self._update_status_bar()

    def _build_files_tab(self) -> None:
        tab = QWidget()
        layout = QVBoxLayout(tab)

        toolbar = QHBoxLayout()
        btn_refresh = QPushButton("Sync / Refresh Remote Metadata")
        btn_refresh.clicked.connect(self._sync_metadata_clicked)
        toolbar.addWidget(btn_refresh)

        btn_autofind_sp = QPushButton("Auto-Find SharePoint Shortcuts")
        btn_autofind_sp.setIcon(load_onedrive_icon("onedrive-sharepoint-shortcut.svg"))
        btn_autofind_sp.clicked.connect(self._auto_discover_sharepoint_clicked)
        toolbar.addWidget(btn_autofind_sp)

        btn_pin = QPushButton("Always Keep on This Device (Full Sync)")
        btn_pin.setIcon(load_onedrive_icon("onedrive-status-pinned.svg"))
        btn_pin.clicked.connect(self._pin_selected_clicked)
        toolbar.addWidget(btn_pin)

        btn_dehydrate = QPushButton("Free Up Space (Online-Only)")
        btn_dehydrate.setIcon(load_onedrive_icon("onedrive-status-online-only.svg"))
        btn_dehydrate.clicked.connect(self._dehydrate_selected_clicked)
        toolbar.addWidget(btn_dehydrate)

        btn_map_custom = QPushButton("Sync Selected Folder to Custom Directory...")
        btn_map_custom.clicked.connect(self._map_selected_to_custom_dir_clicked)
        toolbar.addWidget(btn_map_custom)

        layout.addLayout(toolbar)

        self.files_table = QTableWidget(0, 5)
        self.files_table.setHorizontalHeaderLabels(
            ["Virtual Path", "Type", "Sync Status", "Size", "Origin (OneDrive / SharePoint)"]
        )
        self.files_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.files_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.files_table.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        self.files_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        layout.addWidget(self.files_table, 1)

        self.tabs.addTab(tab, "Files & Folders (On-Demand / Full Sync)")

    def _build_custom_dirs_tab(self) -> None:
        tab = QWidget()
        layout = QVBoxLayout(tab)

        add_group = QGroupBox("Sync OneDrive or SharePoint Folders to Multiple Custom Local Directories")
        form = QFormLayout(add_group)

        self.custom_remote_combo = QComboBox()
        self.custom_remote_combo.setEditable(True)
        self.custom_remote_combo.setPlaceholderText("/ or /Accounting SharePoint or /Projects SharePoint")
        form.addRow("Remote OneDrive / SharePoint Path:", self.custom_remote_combo)

        local_row = QHBoxLayout()
        self.custom_local_edit = QLineEdit()
        self.custom_local_edit.setPlaceholderText("/home/user/Documents/Accounting")
        local_row.addWidget(self.custom_local_edit, 1)
        btn_browse_local = QPushButton("Browse Local Folder...")
        btn_browse_local.clicked.connect(self._browse_custom_local_dir)
        local_row.addWidget(btn_browse_local)
        form.addRow("Target Local Directory:", local_row)

        self.custom_acct_combo = QComboBox()
        form.addRow("Account to Use:", self.custom_acct_combo)

        self.custom_mode_combo = QComboBox()
        self.custom_mode_combo.addItem(
            "on_demand — On-Demand (Virtual FUSE — Hydrate Only When Opened) [Default]",
            "on_demand",
        )
        self.custom_mode_combo.addItem(
            "full_sync — Full Sync (Always Keep All Files Downloaded Locally)",
            "full_sync",
        )
        form.addRow("Sync Mode:", self.custom_mode_combo)

        btn_row = QHBoxLayout()
        btn_add_custom = QPushButton("Add & Sync Custom Directory")
        btn_add_custom.setIcon(load_onedrive_icon("onedrive-status-online-only.svg"))
        btn_add_custom.clicked.connect(self._add_custom_sync_dir_clicked)
        btn_row.addWidget(btn_add_custom)

        btn_toggle_mode = QPushButton("Toggle Selected Mode (on_demand ↔ full_sync)")
        btn_toggle_mode.setIcon(load_onedrive_icon("onedrive-status-pinned.svg"))
        btn_toggle_mode.clicked.connect(self._toggle_selected_custom_dir_mode_clicked)
        btn_row.addWidget(btn_toggle_mode)

        btn_sync_all_custom = QPushButton("Sync All Custom Directories Now")
        btn_sync_all_custom.setIcon(load_onedrive_icon("onedrive-status-syncing.svg"))
        btn_sync_all_custom.clicked.connect(self._sync_all_custom_dirs_clicked)
        btn_row.addWidget(btn_sync_all_custom)

        btn_open_custom = QPushButton("Open Selected in Dolphin")
        btn_open_custom.clicked.connect(self._open_selected_custom_dir_in_dolphin)
        btn_row.addWidget(btn_open_custom)

        btn_remove_custom = QPushButton("Remove Selected Mapping")
        btn_remove_custom.clicked.connect(self._remove_selected_custom_dir_clicked)
        btn_row.addWidget(btn_remove_custom)

        form.addRow("", btn_row)
        layout.addWidget(add_group)

        self.custom_dirs_table = QTableWidget(0, 5)
        self.custom_dirs_table.setHorizontalHeaderLabels(
            ["Name", "Remote OneDrive / SharePoint Path", "Local Directory Path", "Account", "Sync Mode"]
        )
        self.custom_dirs_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.custom_dirs_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.custom_dirs_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        layout.addWidget(self.custom_dirs_table, 1)

        self.tabs.addTab(tab, "Custom Sync Directories")

    def _build_sharepoint_tab(self) -> None:
        tab = QWidget()
        layout = QVBoxLayout(tab)

        auto_group = QGroupBox("Automatic SharePoint Shortcut Discovery (OneDrive 'Add shortcut to My files' & .url Links)")
        auto_layout = QHBoxLayout(auto_group)
        auto_lbl = QLabel(
            "Automatically finds all SharePoint folders linked as shortcuts inside your OneDrive "
            "(via Microsoft Graph <code>Prefer: Include-Feature=AddToOneDrive</code>) and mounts them."
        )
        auto_lbl.setWordWrap(True)
        auto_layout.addWidget(auto_lbl, 1)

        btn_autofind = QPushButton("Auto-Find SharePoint Shortcuts in OneDrive Now")
        btn_autofind.setIcon(load_onedrive_icon("onedrive-sharepoint-shortcut.svg"))
        btn_autofind.clicked.connect(self._auto_discover_sharepoint_clicked)
        auto_layout.addWidget(btn_autofind)

        btn_sync_sp_custom = QPushButton("Sync Selected Shortcut to Custom Local Folder...")
        btn_sync_sp_custom.clicked.connect(self._map_selected_sp_to_custom_dir_clicked)
        auto_layout.addWidget(btn_sync_sp_custom)
        layout.addWidget(auto_group)

        add_group = QGroupBox("Manually Add SharePoint Site / Document Library Link")
        form = QFormLayout(add_group)

        self.sp_url_edit = QLineEdit()
        self.sp_url_edit.setPlaceholderText("https://contoso.sharepoint.com/sites/Engineering/Shared%20Documents/Specs")
        form.addRow("SharePoint Site / Folder URL:", self.sp_url_edit)

        self.sp_mount_edit = QLineEdit()
        self.sp_mount_edit.setPlaceholderText("/EngineeringSpecs (leave blank to use remote folder name)")
        form.addRow("Mount Path in OneDrive:", self.sp_mount_edit)

        self.sp_full_sync_chk = QCheckBox("Fully Sync Folder Offline ('Always Keep on This Device')")
        form.addRow("", self.sp_full_sync_chk)

        btn_add_sp = QPushButton("Resolve & Mount SharePoint Link")
        btn_add_sp.setIcon(load_onedrive_icon("onedrive-sharepoint-shortcut.svg"))
        btn_add_sp.clicked.connect(self._add_sharepoint_link_clicked)
        form.addRow("", btn_add_sp)

        layout.addWidget(add_group)

        self.sp_table = QTableWidget(0, 5)
        self.sp_table.setHorizontalHeaderLabels(
            ["OneDrive Path", "SharePoint Site ID", "Remote Drive ID", "Sync Mode", "Source / Web URL"]
        )
        self.sp_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.sp_table.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        self.sp_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        layout.addWidget(self.sp_table, 1)

        self.tabs.addTab(tab, "Embedded SharePoint Links")

    def _build_accounts_tab(self) -> None:
        tab = QWidget()
        layout = QVBoxLayout(tab)

        acct_group = QGroupBox("Dual Account Support — Sign In Personal & Business Accounts Simultaneously")
        acct_layout = QVBoxLayout(acct_group)

        row1 = QHBoxLayout()
        btn_personal = QPushButton("Add / Sign In Personal Account (Microsoft Consumer)")
        btn_personal.clicked.connect(self._sign_in_personal_clicked)
        row1.addWidget(btn_personal)

        btn_business = QPushButton(f"Add / Sign In Business Account (Entra App: {CANONICAL_ENTRA_APP_NAME})")
        btn_business.clicked.connect(self._sign_in_business_clicked)
        row1.addWidget(btn_business)
        acct_layout.addLayout(row1)

        form = QFormLayout()
        self.biz_email_edit = QLineEdit()
        self.biz_email_edit.setPlaceholderText("user@organization.com (used to look up or create single org Entra App)")
        acct = self.config.get_active_account()
        if acct and acct.email:
            self.biz_email_edit.setText(acct.email)
        form.addRow("Business Email / Domain:", self.biz_email_edit)
        acct_layout.addLayout(form)

        scope_lbl = QLabel(
            f"<b>Enforced User-Based Delegated Scopes:</b> <code>{', '.join(DEFAULT_SCOPES)}</code> "
            "(Users can only access their own OneDrive and files explicitly shared with them)."
        )
        scope_lbl.setWordWrap(True)
        acct_layout.addWidget(scope_lbl)

        self.accounts_table = QTableWidget(0, 6)
        self.accounts_table.setHorizontalHeaderLabels(
            ["Account ID", "Type", "Display Name", "Email", "Drive ID", "Status"]
        )
        self.accounts_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.accounts_table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.accounts_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.accounts_table.setMaximumHeight(150)
        acct_layout.addWidget(self.accounts_table)

        acct_btns = QHBoxLayout()
        btn_set_active = QPushButton("Set Selected Account as Active")
        btn_set_active.clicked.connect(self._set_selected_account_active_clicked)
        acct_btns.addWidget(btn_set_active)

        btn_remove_acct = QPushButton("Remove Selected Account")
        btn_remove_acct.clicked.connect(self._remove_selected_account_clicked)
        acct_btns.addWidget(btn_remove_acct)
        acct_layout.addLayout(acct_btns)

        layout.addWidget(acct_group)

        cfg_group = QGroupBox(f"Saved Configuration & Organization Entra Apps ({self.config.config_path})")
        cfg_layout = QVBoxLayout(cfg_group)
        self.config_preview = QTextEdit()
        self.config_preview.setReadOnly(True)
        cfg_layout.addWidget(self.config_preview)
        layout.addWidget(cfg_group, 1)

        self.tabs.addTab(tab, "Accounts & Entra ID Config")

    def _build_dolphin_tab(self) -> None:
        tab = QWidget()
        layout = QVBoxLayout(tab)

        info = QLabel(
            "<h3>KDE Dolphin Integration (KF6 Overlay & Context-Menu Plugins)</h3>"
            "<p>Provides real-time sync status badges on folders and files inside Dolphin "
            "(<code>KOverlayIconPlugin</code>) and a right-click <b>OneDrive</b> context menu "
            "(<code>KAbstractFileItemActionPlugin</code> + KDE ServiceMenu) to toggle "
            "<b>Always Keep on This Device (Full Sync)</b> and <b>Free Up Space (On-Demand)</b> "
            "both in <code>~/OneDrive</code> and in all <b>Custom Sync Directories</b>.</p>"
        )
        info.setWordWrap(True)
        layout.addWidget(info)

        btn_row = QHBoxLayout()
        btn_install_dolphin = QPushButton("Install / Repair Bundled Dolphin KF6 Plugins & Official Icons")
        btn_install_dolphin.setIcon(load_onedrive_icon("onedrive-status-synced.svg"))
        btn_install_dolphin.clicked.connect(self._install_dolphin_clicked)
        btn_row.addWidget(btn_install_dolphin)

        btn_restart_dolphin = QPushButton("Launch / Restart Dolphin with OneDrive Overlays")
        btn_restart_dolphin.clicked.connect(lambda: self._open_path_in_dolphin(str(self.config.mount_path)))
        btn_row.addWidget(btn_restart_dolphin)
        layout.addLayout(btn_row)

        self.dolphin_status_box = QTextEdit()
        self.dolphin_status_box.setReadOnly(True)
        layout.addWidget(self.dolphin_status_box, 1)

        self.tabs.addTab(tab, "Dolphin Plugin")

    def _setup_tray(self) -> None:
        if getattr(self, "tray", None) is not None or not QSystemTrayIcon.isSystemTrayAvailable():
            return
        self.tray = QSystemTrayIcon(load_onedrive_icon("onedrive-cloud-blue.svg"), self)
        self.tray.setToolTip("OneDrive for Linux — On-Demand Sync")
        menu = QMenu()
        act_show = QAction("Open OneDrive Manager", self)
        act_show.triggered.connect(self.bring_to_front)
        menu.addAction(act_show)

        act_sync = QAction("Sync Now", self)
        act_sync.triggered.connect(self._sync_metadata_clicked)
        menu.addAction(act_sync)

        act_sync_custom = QAction("Sync All Custom Directories", self)
        act_sync_custom.triggered.connect(self._sync_all_custom_dirs_clicked)
        menu.addAction(act_sync_custom)

        menu.addSeparator()
        act_quit = QAction("Quit", self)
        act_quit.triggered.connect(self.quit_application)
        menu.addAction(act_quit)

        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self._on_tray_activated)
        self.tray.show()

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self.bring_to_front()

    def bring_to_front(self) -> None:
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def cleanup_and_unmount(self) -> None:
        if self._cleaned_up:
            return
        self._cleaned_up = True
        tray = getattr(self, "tray", None)
        if tray is not None:
            try:
                tray.hide()
                tray.deleteLater()
            except Exception:
                pass
            self.tray = None
        try:
            self.fuse_fs.unmount()
        except Exception:
            pass
        try:
            self.engine.close()
        except Exception:
            pass
        try:
            unmount_all_onedrive_fuse(self.config)
        except Exception:
            pass

    def quit_application(self) -> None:
        self._closing_for_quit = True
        self.cleanup_and_unmount()
        app = QApplication.instance()
        if app is not None:
            app.quit()

    def closeEvent(self, event) -> None:
        if not self._closing_for_quit and getattr(self, "tray", None) is not None and self.tray.isVisible():
            event.ignore()
            self.hide()
            return
        self.cleanup_and_unmount()
        event.accept()

    def _on_status_signal(self, rel_path: str, status: str) -> None:
        self.status_bar.showMessage(f"Updated {rel_path} -> {status}", 3000)
        if not self._refresh_timer.isActive():
            self._refresh_timer.start()

    def _update_status_bar(self) -> None:
        acct = self.config.get_active_account()
        all_accts = self.config.list_accounts()
        acct_txt = (
            f"{acct.email} ({acct.account_type}) [{len(all_accts)} account(s) signed in]"
            if acct
            else "Not signed in"
        )
        self.status_bar.showMessage(
            f"Active Account: {acct_txt} | Mount: {self.config.mount_path} | Canonical Entra App: {CANONICAL_ENTRA_APP_NAME}"
        )

    def refresh_all_views(self) -> None:
        self.refresh_account_selectors()
        self.refresh_files_table()
        self.refresh_custom_dirs_table()
        self.refresh_sharepoint_table()
        self.refresh_config_preview()
        self.refresh_dolphin_status()
        self._update_status_bar()

    def refresh_account_selectors(self) -> None:
        accounts = self.config.list_accounts()
        active = self.config.get_active_account()
        active_id = active.account_id if active else ""

        self._updating_account_combo = True
        try:
            self.account_combo.clear()
            self.custom_acct_combo.clear()
            active_idx = 0
            for idx, acct in enumerate(accounts):
                label = f"[{acct.account_type.upper()}] {acct.display_name or acct.email} ({acct.email})"
                self.account_combo.addItem(label, acct.account_id)
                self.custom_acct_combo.addItem(label, acct.account_id)
                if acct.account_id == active_id:
                    active_idx = idx
            if accounts:
                self.account_combo.setCurrentIndex(active_idx)
                self.custom_acct_combo.setCurrentIndex(active_idx)
            else:
                self.account_combo.addItem("No account signed in", "")
                self.custom_acct_combo.addItem("Active Account (Default)", "")
        finally:
            self._updating_account_combo = False

        mnt_name = Path(str(self.config.mount_path)).name or "OneDrive"
        if getattr(self, "fuse_fs", None) and self.fuse_fs._mounted:
            self.mount_btn.setText(f"Unmount {mnt_name} (FUSE)")
        else:
            self.mount_btn.setText(f"Mount {mnt_name} (FUSE)")

        self.accounts_table.setRowCount(len(accounts))
        for idx, acct in enumerate(accounts):
            is_act = "ACTIVE" if acct.account_id == active_id else "Signed In (Ready)"
            self.accounts_table.setItem(idx, 0, QTableWidgetItem(acct.account_id))
            self.accounts_table.setItem(idx, 1, QTableWidgetItem(acct.account_type.capitalize()))
            self.accounts_table.setItem(idx, 2, QTableWidgetItem(acct.display_name))
            self.accounts_table.setItem(idx, 3, QTableWidgetItem(acct.email))
            self.accounts_table.setItem(idx, 4, QTableWidgetItem(acct.drive_id))
            self.accounts_table.setItem(idx, 5, QTableWidgetItem(is_act))

    def refresh_files_table(self) -> None:
        active = self.config.get_active_account()
        active_id = active.account_id if active else None
        acct_tag = f"[{active.account_type.upper()}: {active.email}] " if active else ""

        seen = {"/"}
        root_node = self.engine.get_node("/", account_id=active_id)
        nodes = [root_node] if root_node else []
        nodes.extend(self._collect_all_nodes("/", seen, account_id=active_id))
        self.files_table.setRowCount(len(nodes))

        current_remote_text = self.custom_remote_combo.currentText()
        self.custom_remote_combo.clear()
        folder_paths = ["/"]

        for row_idx, node in enumerate(nodes):
            if node.is_folder and node.rel_path not in folder_paths:
                folder_paths.append(node.rel_path)
            status = self.engine.get_status(node.rel_path, account_id=active_id)
            origin = (
                f"{acct_tag}SharePoint ({node.site_id or node.drive_id})"
                if node.is_sharepoint_link
                else f"{acct_tag}OneDrive ({node.drive_id})"
            )
            item_path = QTableWidgetItem(node.rel_path)
            item_path.setIcon(load_onedrive_icon(f"onedrive-status-{status}.svg"))
            self.files_table.setItem(row_idx, 0, item_path)
            self.files_table.setItem(row_idx, 1, QTableWidgetItem("Folder" if node.is_folder else "File"))
            self.files_table.setItem(row_idx, 2, QTableWidgetItem(status))
            self.files_table.setItem(row_idx, 3, QTableWidgetItem(f"{node.size:,} B"))
            self.files_table.setItem(row_idx, 4, QTableWidgetItem(origin))

        for sp in self.config.list_sharepoint_links(account_id=active_id):
            if sp.relative_path not in folder_paths:
                folder_paths.append(sp.relative_path)
        for fp in folder_paths:
            self.custom_remote_combo.addItem(fp)
        if current_remote_text and current_remote_text in folder_paths:
            self.custom_remote_combo.setCurrentText(current_remote_text)

    def _collect_all_nodes(self, parent_rel: str, seen: set[str], account_id: Optional[str] = None) -> list:
        result = []
        for child in self.engine.list_children(parent_rel, account_id=account_id):
            if child.rel_path in seen:
                continue
            seen.add(child.rel_path)
            result.append(child)
            if child.is_folder:
                result.extend(self._collect_all_nodes(child.rel_path, seen, account_id=account_id))
        return result

    def refresh_custom_dirs_table(self) -> None:
        dirs = self.config.list_custom_sync_dirs()
        self.custom_dirs_table.setRowCount(len(dirs))
        for idx, d in enumerate(dirs):
            acct_obj = self.config.get_account(d.account_id) if d.account_id else None
            acct_label = (
                f"[{acct_obj.account_type.upper()}] {acct_obj.email}"
                if acct_obj
                else (d.account_id or "Active Account")
            )
            self.custom_dirs_table.setItem(idx, 0, QTableWidgetItem(d.name))
            self.custom_dirs_table.setItem(idx, 1, QTableWidgetItem(d.remote_rel_path))
            self.custom_dirs_table.setItem(idx, 2, QTableWidgetItem(d.local_dir_path))
            self.custom_dirs_table.setItem(idx, 3, QTableWidgetItem(acct_label))
            self.custom_dirs_table.setItem(idx, 4, QTableWidgetItem(d.sync_mode))

    def refresh_sharepoint_table(self) -> None:
        active = self.config.get_active_account()
        active_id = active.account_id if active else None
        links = self.config.list_sharepoint_links(account_id=active_id)
        self.sp_table.setRowCount(len(links))
        for idx, link in enumerate(links):
            mode = (
                "Full Sync (Pinned)"
                if (link.full_sync or self.config.is_folder_pinned(link.relative_path))
                else "On-Demand (Shortcut)"
            )
            self.sp_table.setItem(idx, 0, QTableWidgetItem(link.relative_path))
            self.sp_table.setItem(idx, 1, QTableWidgetItem(link.site_id))
            self.sp_table.setItem(idx, 2, QTableWidgetItem(link.drive_id))
            self.sp_table.setItem(idx, 3, QTableWidgetItem(mode))
            self.sp_table.setItem(idx, 4, QTableWidgetItem(link.web_url or link.source_url))

    def refresh_config_preview(self) -> None:
        if self.config.config_path.exists():
            import copy
            import json

            preview_data = copy.deepcopy(self.config.data)
            for acct in preview_data.get("accounts", {}).values():
                if acct.get("access_token"):
                    acct["access_token"] = acct["access_token"][:18] + "...[REDACTED]"
                if acct.get("refresh_token"):
                    acct["refresh_token"] = acct["refresh_token"][:12] + "...[REDACTED]"
            self.config_preview.setPlainText(json.dumps(preview_data, indent=2, sort_keys=True))

    def refresh_dolphin_status(self) -> None:
        self.dolphin_status_box.setPlainText(get_dolphin_status_report())

    def _on_account_combo_changed(self, index: int) -> None:
        if self._updating_account_combo or index < 0:
            return
        account_id = self.account_combo.itemData(index)
        if not account_id:
            return
        curr = self.config.get_active_account()
        if curr and curr.account_id == account_id:
            return
        self._run_in_background(
            f"Switching active account to {account_id}...",
            lambda: self.engine.switch_active_account(account_id, sync_root=True),
            success_msg=f"Switched active account to {account_id}.",
        )

    def _set_selected_account_active_clicked(self) -> None:
        rows = {idx.row() for idx in self.accounts_table.selectedIndexes()}
        if not rows:
            QMessageBox.information(self, "Select Account", "Select an account in the table to activate.")
            return
        row = sorted(rows)[0]
        item = self.accounts_table.item(row, 0)
        if not item:
            return
        account_id = item.text()
        self._run_in_background(
            f"Switching active account to {account_id}...",
            lambda: self.engine.switch_active_account(account_id, sync_root=True),
            success_title="Active Account Switched",
            success_msg=f"Active account is now {account_id}.",
            show_popup_on_success=True,
        )

    def _remove_selected_account_clicked(self) -> None:
        rows = {idx.row() for idx in self.accounts_table.selectedIndexes()}
        if not rows:
            QMessageBox.information(self, "Select Account", "Select an account in the table to remove.")
            return
        row = sorted(rows)[0]
        item = self.accounts_table.item(row, 0)
        if not item:
            return
        account_id = item.text()
        self.config.remove_account(account_id)
        self.refresh_all_views()

    def _selected_rel_paths(self) -> list[str]:
        rows = {idx.row() for idx in self.files_table.selectedIndexes()}
        paths = []
        for r in sorted(rows):
            item = self.files_table.item(r, 0)
            if item:
                paths.append(item.text())
        return paths

    def _pin_selected_clicked(self) -> None:
        paths = self._selected_rel_paths()
        if not paths:
            QMessageBox.information(self, "Select Item", "Select a folder or file in the table to mark for Full Sync.")
            return

        def task():
            for p in paths:
                self.engine.set_folder_full_sync(p, enabled=True)

        self._run_in_background(
            f"Hydrating & pinning {', '.join(paths)} for Full Sync...",
            task,
            success_title="Full Sync Enabled",
            success_msg=f"Pinned {', '.join(paths)} ('Always Keep on This Device').",
            show_popup_on_success=True,
        )

    def _dehydrate_selected_clicked(self) -> None:
        paths = self._selected_rel_paths()
        if not paths:
            QMessageBox.information(self, "Select Item", "Select a folder or file to switch to On-Demand Online-Only.")
            return

        def task():
            for p in paths:
                self.engine.set_folder_full_sync(p, enabled=False)

        self._run_in_background(
            f"Dehydrating {', '.join(paths)} to Online-Only...",
            task,
            success_msg=f"Converted {', '.join(paths)} to On-Demand Online-Only.",
        )

    def _sync_metadata_clicked(self) -> None:
        selected = self._selected_rel_paths()
        target = selected[0] if selected else "/"
        node = self.engine.get_node(target)
        if node and not node.is_folder:
            target = node.parent_path or "/"
        self._run_in_background(
            f"Syncing metadata for {target}...",
            lambda: self.engine.sync_folder_metadata(target, recursive=False),
            success_msg=f"Synced metadata for {target}.",
        )

    def _auto_discover_sharepoint_clicked(self) -> None:
        self._run_in_background(
            "Auto-finding SharePoint shortcuts in OneDrive...",
            lambda: self.engine.auto_discover_sharepoint_shortcuts(index_children=True),
            success_title="SharePoint Shortcuts Discovered",
            success_msg=lambda links: (
                f"Auto-discovered {len(links)} SharePoint shortcut(s) in OneDrive:\n"
                + "\n".join(f"• {l.name} ({l.relative_path})" for l in links)
                if links
                else "No SharePoint shortcuts found in OneDrive root."
            ),
            show_popup_on_success=True,
        )

    def _map_selected_to_custom_dir_clicked(self) -> None:
        paths = self._selected_rel_paths()
        target = paths[0] if paths else "/"
        node = self.engine.get_node(target)
        if node and not node.is_folder:
            target = node.parent_path or "/"
        self.custom_remote_combo.setCurrentText(target)
        self.tabs.setCurrentIndex(1)
        self._browse_custom_local_dir()

    def _map_selected_sp_to_custom_dir_clicked(self) -> None:
        rows = {idx.row() for idx in self.sp_table.selectedIndexes()}
        target = "/"
        if rows:
            item = self.sp_table.item(sorted(rows)[0], 0)
            if item:
                target = item.text()
        self.custom_remote_combo.setCurrentText(target)
        self.tabs.setCurrentIndex(1)
        self._browse_custom_local_dir()

    def _browse_custom_local_dir(self) -> None:
        chosen = QFileDialog.getExistingDirectory(
            self,
            "Select Custom Local Directory to Sync With",
            str(Path.home()),
        )
        if chosen:
            self.custom_local_edit.setText(chosen)

    def _add_custom_sync_dir_clicked(self) -> None:
        remote_rel = self.custom_remote_combo.currentText().strip() or "/"
        local_dir = self.custom_local_edit.text().strip()
        if not local_dir:
            QMessageBox.warning(self, "Local Directory Required", "Please choose a local directory path to sync to.")
            return
        acct_id = self.custom_acct_combo.currentData() or (
            self.config.get_active_account().account_id if self.config.get_active_account() else ""
        )
        chosen_mode = self.custom_mode_combo.currentData() or "on_demand"
        node = self.engine.get_node(remote_rel, account_id=acct_id or None)
        name = Path(local_dir).name or Path(remote_rel).name or "CustomSync"
        sync_cfg = CustomSyncDirConfig(
            name=name,
            remote_rel_path=ConfigManager._norm_rel(remote_rel),
            local_dir_path=os.path.abspath(os.path.expanduser(local_dir)),
            account_id=acct_id,
            drive_id=node.drive_id if node else "",
            item_id=node.item_id if node else "root",
            sync_mode=chosen_mode,
            enabled=True,
        )
        self.config.add_custom_sync_dir(sync_cfg)
        self.refresh_custom_dirs_table()

        self._run_in_background(
            f"Syncing {sync_cfg.remote_rel_path} <-> {sync_cfg.local_dir_path} ({chosen_mode})...",
            lambda: self.engine.sync_custom_directory(sync_cfg),
            success_title="Custom Directory Configured",
            success_msg=lambda count: (
                f"Configured '{sync_cfg.remote_rel_path}' <-> '{sync_cfg.local_dir_path}' in '{chosen_mode}' mode "
                f"({count} item(s) indexed/synced)."
            ),
            show_popup_on_success=True,
        )

    def _toggle_selected_custom_dir_mode_clicked(self) -> None:
        rows = {idx.row() for idx in self.custom_dirs_table.selectedIndexes()}
        if not rows:
            QMessageBox.information(
                self,
                "Select Mapping",
                "Select a custom sync directory row to toggle between 'on_demand' and 'full_sync'.",
            )
            return
        row = sorted(rows)[0]
        local_item = self.custom_dirs_table.item(row, 2)
        mode_item = self.custom_dirs_table.item(row, 4)
        if not local_item or not mode_item:
            return
        local_path = local_item.text()
        curr_mode = mode_item.text().strip().lower()
        new_mode = "full_sync" if curr_mode in ("on_demand", "on_demand_fuse", "online-only") else "on_demand"
        updated_cfg = self.config.set_custom_sync_dir_mode(local_path, new_mode)
        self.refresh_custom_dirs_table()
        if updated_cfg:
            self._run_in_background(
                f"Switching {local_path} to {new_mode} mode...",
                lambda: self.engine.sync_custom_directory(updated_cfg),
                success_title="Sync Mode Updated",
                success_msg=lambda count: (
                    f"Switched '{local_path}' ({updated_cfg.remote_rel_path}) to '{new_mode}' mode ({count} item(s))."
                ),
                show_popup_on_success=True,
            )

    def _sync_all_custom_dirs_clicked(self) -> None:
        dirs = self.config.list_custom_sync_dirs()
        if not dirs:
            QMessageBox.information(
                self,
                "No Custom Sync Directories",
                "Add one or more custom sync directories first.",
            )
            return
        self._run_in_background(
            f"Syncing {len(dirs)} custom directory mapping(s)...",
            lambda: self.engine.sync_all_custom_directories(),
            success_title="Custom Directories Synced",
            success_msg=lambda res: (
                "Synchronized custom directories:\n"
                + "\n".join(f"• {path}: {cnt} item(s)" for path, cnt in res.items())
            ),
            show_popup_on_success=True,
        )

    def _remove_selected_custom_dir_clicked(self) -> None:
        rows = {idx.row() for idx in self.custom_dirs_table.selectedIndexes()}
        if not rows:
            QMessageBox.information(self, "Select Mapping", "Select a custom sync directory row to remove.")
            return
        for r in sorted(rows, reverse=True):
            item = self.custom_dirs_table.item(r, 2)
            if item:
                local_p = item.text()
                mnt = self.engine._custom_fuse_mounts.pop(local_p, None)
                if mnt:
                    mnt.unmount()
                self.config.remove_custom_sync_dir(local_p)
        self.refresh_custom_dirs_table()

    def _open_selected_custom_dir_in_dolphin(self) -> None:
        rows = {idx.row() for idx in self.custom_dirs_table.selectedIndexes()}
        if not rows:
            QMessageBox.information(self, "Select Mapping", "Select a custom sync directory row to open in Dolphin.")
            return
        item = self.custom_dirs_table.item(sorted(rows)[0], 2)
        if item:
            self._open_path_in_dolphin(item.text())

    def _open_path_in_dolphin(self, target_path: str) -> None:
        open_folder_in_dolphin(target_path)

    def _add_sharepoint_link_clicked(self) -> None:
        url = self.sp_url_edit.text().strip()
        if not url:
            QMessageBox.warning(self, "SharePoint URL Required", "Please enter a SharePoint link URL.")
            return
        mount_rel = self.sp_mount_edit.text().strip() or None
        full_sync = self.sp_full_sync_chk.isChecked()

        def task():
            sp_cfg = self.engine.sp_manager.register_sharepoint_url_link(
                sharepoint_url=url,
                mount_relative_path=mount_rel,
                full_sync=full_sync,
            )
            self.engine.sync_folder_metadata(sp_cfg.relative_path, recursive=full_sync)
            if full_sync:
                self.engine.set_folder_full_sync(sp_cfg.relative_path, enabled=True)
            return sp_cfg

        self._run_in_background(
            f"Resolving & mounting SharePoint link {url}...",
            task,
            success_title="SharePoint Link Mounted",
            success_msg=lambda cfg: f"Mounted SharePoint link '{cfg.name}' at {cfg.relative_path} (Drive: {cfg.drive_id}).",
            show_popup_on_success=True,
        )

    def _sign_in_personal_clicked(self) -> None:
        def task():
            acct = self.auth.interactive_browser_sign_in(
                account_type="personal",
                client_id=DEFAULT_PERSONAL_CLIENT_ID,
                tenant="consumers",
                tenant_domain="consumers",
            )
            self.engine.switch_active_account(acct.account_id, sync_root=True)
            return acct

        self._run_in_background(
            "Waiting for Personal Account browser sign-in...",
            task,
            success_title="Personal Account Signed In",
            success_msg=lambda acct: f"Signed in as {acct.display_name} ({acct.email}). Dual-account selector updated.",
            show_popup_on_success=True,
        )

    def _sign_in_business_clicked(self) -> None:
        email_or_domain = self.biz_email_edit.text().strip() or "organizations"
        login_hint = email_or_domain if "@" in email_or_domain else None
        tenant_id, tenant_domain = self.auth.discover_tenant_id(email_or_domain)
        self.auth.last_bootstrap_tokens = None

        org_app = self.config.get_org_entra_app(tenant_id) or self.config.get_org_entra_app(tenant_domain)
        auto_create = True
        manual_client_id = None
        admin_token = None
        chosen_tenant = tenant_domain

        if not org_app:
            dlg = EntraAppPromptDialog(tenant_domain=tenant_domain, auth_manager=self.auth, parent=self)
            if dlg.exec() != QDialog.DialogCode.Accepted:
                return
            auto_create, manual_client_id, admin_token, chosen_tenant = dlg.get_result()

        def task():
            nonlocal org_app
            if not org_app:
                org_app = self.auth.ensure_single_org_entra_app(
                    tenant_id=tenant_id if tenant_id != "organizations" else chosen_tenant,
                    tenant_domain=chosen_tenant,
                    admin_access_token=admin_token,
                    prompt_create_callback=lambda _td, _name: (auto_create, manual_client_id),
                    login_hint=login_hint,
                )
            acct = self.auth.interactive_browser_sign_in(
                account_type="business",
                client_id=org_app.app_id,
                tenant=org_app.tenant_id or "organizations",
                tenant_domain=org_app.tenant_domain,
                login_hint=login_hint,
            )
            self.engine.switch_active_account(acct.account_id, sync_root=False)
            self.engine.auto_discover_sharepoint_shortcuts(index_children=True)
            return (acct, org_app)

        self._run_in_background(
            f"Signing in to Business Account ({email_or_domain}) with user-scoped permissions...",
            task,
            success_title="Business Account Signed In",
            success_msg=lambda res: (
                f"Signed in as {res[0].display_name} ({res[0].email})\n"
                f"Entra App: {CANONICAL_ENTRA_APP_NAME} ({res[1].app_id})\n"
                f"Scopes (User-Based): {', '.join(DEFAULT_SCOPES)}\n"
                f"Saved to: {self.config.config_path}"
            ),
            show_popup_on_success=True,
        )

    def _toggle_fuse_mount(self) -> None:
        active = self.config.get_active_account()
        mnt_path = Path(active.mount_path) if (active and active.mount_path) else self.config.mount_path
        mnt_name = mnt_path.name or "OneDrive"
        if self.fuse_fs._mounted:
            self.fuse_fs.unmount()
            self.mount_btn.setText(f"Mount {mnt_name} (FUSE)")
        else:
            self.fuse_fs.mountpoint = mnt_path
            self.fuse_fs.account_id = active.account_id if active else None
            self.fuse_fs.start_in_background()
            self.mount_btn.setText(f"Unmount {mnt_name} (FUSE)")
        self._update_status_bar()

    def _install_dolphin_clicked(self) -> None:
        info = install_dolphin_plugins()
        report = get_dolphin_status_report()
        self.refresh_dolphin_status()
        if info.get("overlay_installed") and info.get("action_installed"):
            QMessageBox.information(self, "Dolphin KF6 Plugins Installed", report)
        else:
            QMessageBox.warning(self, "Dolphin Plugin Installation Warning", report)
