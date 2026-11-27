"""Native PySide6 desktop view for Soundbooth Backup."""

from __future__ import annotations

import threading
from pathlib import Path

from PySide6.QtCore import (
    Qt,
    QTimer,
    QCoreApplication,
    QEvent,
    QStandardPaths,
    QByteArray,
)
from PySide6.QtGui import QAction, QKeySequence
from PySide6.QtWidgets import (
    QApplication,
    QGridLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from . import APP_NAME, __version__
from .preferences import PreferencesStore, PreferencesSession, default_download_root
from .errors import BackupError
from .diagnostics import unexpected_failure


from .gui_library import LibraryPane, size_text
from .gui_windows import ActivityWindow, ConnectionSetupWindow
from .gui_notices import ThirdPartyNoticesWindow


class MainWindow(QMainWindow):
    """Coordinate focused panes, global status, preferences, and safe shutdown."""

    def __init__(self, controller, preferences=None, root_override=False):
        super().__init__()
        self.controller = controller
        self.preferences = preferences
        self._root_override = root_override
        self._settings_closed = False
        self._root_touched = False
        self._token_touched = False
        self._cover_touched = False
        self._pending_close = False
        self._local_root = None
        self._local_error = ""
        self._preference_error = ""
        self._credential_error = ""
        self.setWindowTitle(APP_NAME)
        self.resize(1280, 900)
        self._build()
        self.library.compact_changed.connect(self._arrange_footer)
        self.settings_timer = QTimer(self)
        self.settings_timer.setSingleShot(True)
        self.settings_timer.setInterval(600)
        self.settings_timer.timeout.connect(self._save_settings)
        self.local_timer = QTimer(self)
        self.local_timer.setSingleShot(True)
        self.local_timer.setInterval(600)
        self.local_timer.timeout.connect(self._load_local_library)
        self.library.settings_dialog.applied_changed.connect(self._settings_applied)
        self.library.group_expansion_changed.connect(lambda: self.settings_timer.start())
        self.library.table.header().sectionResized.connect(lambda: self.settings_timer.start())
        self.library.library_splitter.splitterMoved.connect(lambda: self.settings_timer.start())
        self.timer = QTimer(self)
        self.timer.setInterval(200)
        self.timer.timeout.connect(self._poll)
        self.timer.start()
        self._poll()

    def _build(self):
        root = QWidget(self)
        layout = QVBoxLayout(root)
        self.library = LibraryPane(self.controller, self._show_error, self._start_action)
        layout.addWidget(self.library, 1)
        self.activity_dialog = ActivityWindow(self)
        self.connection_dialog = ConnectionSetupWindow(self)
        self.connection_dialog.open_settings_requested.connect(self._open_connection_settings)
        self.library.settings_dialog.setup_requested.connect(self.connection_dialog.present)
        self.notices_dialog = ThirdPartyNoticesWindow(self)
        file_menu = self.menuBar().addMenu("&File")
        help_menu = self.menuBar().addMenu("&Help")
        self.notices_action = QAction("Third-party notices…", self)
        self.notices_action.setMenuRole(QAction.MenuRole.NoRole)
        self.notices_action.triggered.connect(self.notices_dialog.present)
        self.logs_action = QAction("View Logs", self)
        self.logs_action.setMenuRole(QAction.MenuRole.NoRole)
        self.logs_action.setToolTip("View recent logs.")
        self.logs_action.triggered.connect(self.activity_dialog.present)
        self.setup_action = QAction("Connection Setup…", self)
        self.setup_action.triggered.connect(self.connection_dialog.present)
        help_menu.addAction(self.setup_action)
        help_menu.addSeparator()
        help_menu.addAction(self.logs_action)
        help_menu.addAction(self.notices_action)
        self.refresh_action = QAction("Refresh Library", self)
        self.refresh_action.setShortcuts(
            QKeySequence.keyBindings(QKeySequence.StandardKey.Refresh) or [QKeySequence("Ctrl+R")]
        )
        self.refresh_action.triggered.connect(self.library.load_button.click)
        self.refresh_action.setEnabled(self.library.load_button.isEnabled())
        file_menu.addAction(self.refresh_action)
        file_menu.addAction(self.library.details_action)
        file_menu.addAction(self.library.compact_open_action)
        file_menu.addSeparator()
        file_menu.addAction(self.library.open_folder_action)
        file_menu.addAction(self.library.clear_cache_action)
        file_menu.addSeparator()
        self.settings_action = QAction("Backup Settings…", self)
        self.settings_action.setMenuRole(QAction.MenuRole.PreferencesRole)
        self.settings_action.setShortcuts(
            QKeySequence.keyBindings(QKeySequence.StandardKey.Preferences) or [QKeySequence("Ctrl+,")]
        )
        self.settings_action.setToolTip("Edit backup settings")
        self.settings_action.triggered.connect(self.library.settings_dialog.present)
        file_menu.addAction(self.settings_action)
        for window in self._utility_windows().values():
            window.geometry_changed.connect(lambda: self.settings_timer.start())
        self.footer = QGridLayout()
        self.status = QLabel("Ready")
        self.status.setAccessibleName("Task status")
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)

        self.progress = QProgressBar()
        self.progress.setRange(0, 1)
        self.progress.setValue(0)
        self.progress.setTextVisible(False)
        self.progress.setMaximumWidth(150)
        self.progress.setAccessibleName("Tasks completed")
        self.progress_label = QLabel("Ready")
        self.progress_label.setTextFormat(Qt.TextFormat.PlainText)
        self.progress_label.setWordWrap(True)
        self.rate_label = QLabel()
        self.rate_label.setAccessibleName("Download rate")
        self.rate_label.setToolTip("Recent transfer rate")
        self.rate_label.hide()

        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.clicked.connect(self.controller.cancel)
        layout.addLayout(self.footer)
        self._arrange_footer(False)
        self.error_label = QLabel()
        self.error_label.setTextFormat(Qt.TextFormat.PlainText)
        self.error_label.setStyleSheet("color:#a32626")
        self.error_label.setWordWrap(True)
        layout.addWidget(self.error_label)
        self.setCentralWidget(root)

    def _arrange_footer(self, compact):
        while self.footer.count():
            self.footer.takeAt(0)
        for column in range(5):
            self.footer.setColumnStretch(column, 0)
        if compact:
            self.footer.addWidget(self.status, 0, 0, 1, 3)
            self.footer.addWidget(self.progress_label, 1, 0, 1, 3)
            self.footer.addWidget(self.progress, 2, 0)
            self.footer.addWidget(self.rate_label, 2, 1)
            self.footer.addWidget(self.cancel_button, 2, 2)
            self.footer.setColumnStretch(0, 1)
            self.progress.setMaximumWidth(16777215)
        else:
            for column, widget in enumerate(
                (self.status, self.rate_label, self.progress_label, self.progress, self.cancel_button)
            ):
                self.footer.addWidget(widget, 0, column)
            self.footer.setColumnStretch(0, 1)
            self.progress.setMaximumWidth(150)

    def _open_connection_settings(self):
        self.library.settings_dialog.present()
        self.library.token.setFocus()

    def _start_action(self):
        self._local_error = ""

    def _show_failure(self, message: str) -> None:
        self.error_label.setText(message.splitlines()[0] if message else "")
        self.error_label.setToolTip(message)
        self.error_label.setVisible(bool(message))
        duplicate = bool(message) and self.status.text() in (message, message.splitlines()[0])
        self.status.setVisible(not duplicate)

    def _show_error(self, error):
        if isinstance(error, (BackupError, ValueError, KeyError, OSError)):
            self._local_error = str(error)
        else:
            self._local_error = unexpected_failure(error, "desktop action")
        self.status.setText(self._local_error)
        self._show_failure(self._local_error)
        return self._local_error

    def request_close(self, cancel=False):
        """Close now when idle, or wait for cancelled work to stop."""
        if self.controller.snapshot().busy:
            if not cancel:
                return
            self._pending_close = True
            self.controller.cancel()
            return
        self.close()

    def _poll(self):
        self._poll_settings()
        if self._local_root != self.controller.root:
            self._load_local_library()
        state = self.controller.snapshot()
        rate = state.download_rate
        self.rate_label.setVisible(rate > 0)
        self.rate_label.setText(f"{size_text(round(rate))}/s")
        if state.message or state.phase:
            status = state.message or state.phase
        else:
            status = "Working…" if state.busy else "Ready"
        if not state.busy and not state.error and not state.book_progress and state.preview_message:
            status = state.preview_message
        self.status.setText(status)
        self._show_failure(state.error or self._local_error)
        stopped = (
            {"failed": "Finished with failures", "cancelled": "Cancelled"}.get(state.phase, "")
            if not state.busy
            else ""
        )
        if state.book_progress:
            completed = sum(row.completed_steps for row in state.book_progress)
            if all(row.total_steps is not None for row in state.book_progress):
                total = sum(row.total_steps or 0 for row in state.book_progress)
                self.progress.setRange(0, total)
                self.progress.setValue(completed)
                label = f"{completed} of {total} tasks"
                if stopped:
                    label += f" · {stopped}"
                self.progress_label.setText(label)
                self.progress.setAccessibleDescription(label)
            else:
                self.progress.setRange(0, 1)
                self.progress.setValue(0)
                self.progress_label.setText(
                    f"{completed} tasks completed · {stopped or 'discovering totals'}"
                )
                self.progress.setAccessibleDescription(
                    stopped or "Total task count is unknown until metadata is loaded"
                )
        else:
            self.progress.setRange(0, 0) if state.busy else self.progress.setRange(0, 1)
            self.progress.setValue(0)
            self.progress_label.setText(state.phase if state.busy else "Ready")
        self.cancel_button.setEnabled(state.busy)
        show_progress = state.busy or bool(state.book_progress)
        self.progress.setVisible(show_progress)
        self.progress_label.setVisible(show_progress)
        self.cancel_button.setVisible(state.busy)
        self.library.update_state(state, allow_details=not self._pending_close)
        self.refresh_action.setEnabled(self.library.load_button.isEnabled())
        logs = state.logs + ((self._local_error,) if self._local_error else ())
        self.activity_dialog.set_entries(logs)
        if self._pending_close:
            if state.busy:
                return
            self.timer.stop()
            self._pending_close = False
            self.close()

    def closeEvent(self, event):
        if self._pending_close:
            event.ignore()
            return
        if self.controller.snapshot().busy:
            dialog = QMessageBox(self)
            dialog.setWindowTitle("Work is running")
            dialog.setText("Choose whether to cancel the current task before closing.")
            cancel_close = dialog.addButton("Cancel work and close", QMessageBox.ButtonRole.DestructiveRole)
            dialog.addButton("Keep working", QMessageBox.ButtonRole.RejectRole)
            dialog.exec()
            cancel_requested = dialog.clickedButton() == cancel_close
            dialog.deleteLater()
            if not cancel_requested:
                event.ignore()
                return
            if self.controller.snapshot().busy:
                self._pending_close = True
                self.controller.cancel()
                event.ignore()
                return
            # Work may have finished inside the dialog's nested event loop.
            # Complete this close event rather than issuing a nested close().
        self.timer.stop()
        self.local_timer.stop()
        if self.library._details_dialog is not None:
            self.library._details_dialog.close()
        for window in self._utility_windows().values():
            window.close()
        self._close_settings()
        self.library.token.clear()
        self.controller.close()
        self.library.thumbnails.close()
        event.accept()

    def _load_local_library(self):
        if self.preferences is not None and self.preferences.restore is not None:
            return
        if self.controller.snapshot().busy:
            self.local_timer.start()
            return
        try:
            root = self.controller.root
            if root != self._local_root:
                self.controller.refresh_local(root)
                self._local_root = root
        except (BackupError, ValueError, OSError) as error:
            self._show_error(error)

    def _save_settings(self):
        if self.preferences is None or self._settings_closed:
            return
        if self.preferences.restore is not None:
            if not self.preferences.restore.done():
                return
            self._poll_settings()
        token = self.library.session_token() if self._token_touched else None
        self.preferences.schedule(
            str(self.controller.root),
            self.library.saved_column_widths(),
            token,
            {name: window.saveGeometry() for name, window in self._utility_windows().items()},
            self.library.settings_dialog.applied.include_cover,
            self.library.saved_group_expansion(),
            self.library.saved_splitter_sizes(),
        )

    def _utility_windows(self):
        return {
            "settings": self.library.settings_dialog,
            "connection": self.connection_dialog,
            "activity": self.activity_dialog,
            "notices": self.notices_dialog,
        }

    def _settings_applied(self, previous, current):
        self._root_touched |= previous.root != current.root
        self._token_touched |= previous.token != current.token
        self._cover_touched |= previous.include_cover != current.include_cover
        if previous.root != current.root:
            self._local_root = None
            self._load_local_library()
        self.refresh_action.setEnabled(self.library.load_button.isEnabled())
        self.settings_timer.start()

    def _show_preference_warnings(self, warnings):
        if warnings.credentials is not None:
            self._credential_error = warnings.credentials
            self.library.settings_dialog.token_error.setText(warnings.credentials)
        message = " ".join(value for value in (warnings.settings, self._credential_error) if value)
        if self._local_error == self._preference_error:
            self._local_error = message
        elif message:
            self._local_error = message
        self._preference_error = message
        dialog = self.library.settings_dialog
        dialog.save_error.setText(warnings.settings)

    def _poll_settings(self):
        if self.preferences is None or self._settings_closed:
            return
        future = self.preferences.restore
        if future is not None and future.done():
            settings, token, warning = future.result()
            self.preferences.restore = None
            root = settings.get("download_root")
            if not self._root_override and not self._root_touched and isinstance(root, str) and root:
                self.controller.change_root(Path(root).expanduser().absolute())
            applied_token = self.library.session_token() if self._token_touched else token
            applied_cover = (
                self.library.settings_dialog.applied.include_cover
                if self._cover_touched
                else settings.get("include_cover_art", True)
            )
            self.library.settings_dialog.restore_preferences(
                self.controller.root, applied_token, applied_cover
            )
            self.library._sync_settings()
            self.refresh_action.setEnabled(self.library.load_button.isEnabled())
            if not settings and not token and not self._token_touched:
                QTimer.singleShot(0, self.connection_dialog.present)
            expansion = settings.get("group_expansion", [])
            if isinstance(expansion, list):
                self.library.restore_group_expansion(expansion)
            self.library.restore_splitter_sizes(settings.get("splitter_sizes"))
            widths = settings.get("column_widths")
            if isinstance(widths, list) and len(widths) == self.library.table.columnCount():
                self.library.restore_column_widths(widths)
            geometries = settings.get("window_geometry", {})
            if isinstance(geometries, dict):
                for name, window in self._utility_windows().items():
                    value = geometries.get(name)
                    if not window.opened and isinstance(value, QByteArray) and value.size() <= 16384:
                        window.restoreGeometry(value)
            self._show_preference_warnings(warning)
        warning = self.preferences.poll()
        if warning is not None:
            self._show_preference_warnings(warning)

    def _close_settings(self):
        if self.preferences is not None and not self._settings_closed:
            self.settings_timer.stop()
            if self.preferences.restore is not None:
                self.preferences.restore.result()
                self._poll_settings()
            self._save_settings()
            self.preferences.close()
            self._settings_closed = True


def create_preferences():
    directory = Path(QStandardPaths.writableLocation(QStandardPaths.StandardLocation.GenericDataLocation))
    return PreferencesSession(PreferencesStore(directory / APP_NAME))


def launch(
    root: Path | None,
    ffmpeg: str = "ffmpeg",
    ffprobe: str = "ffprobe",
    external_cancel: threading.Event | None = None,
) -> int:
    from .desktop import DesktopController

    QApplication.setApplicationName(APP_NAME)
    QApplication.setApplicationDisplayName(APP_NAME)
    QApplication.setApplicationVersion(__version__)
    existing = QApplication.instance()
    app = existing or QApplication([])
    controller = DesktopController(
        root
        or default_download_root(
            QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DownloadLocation)
        ),
        ffmpeg,
        ffprobe,
    )
    window = MainWindow(controller, create_preferences(), root_override=root is not None)
    window.show()
    if external_cancel is not None:
        poll = QTimer(window)
        poll.setInterval(100)
        poll.timeout.connect(lambda: window.request_close(cancel=True) if external_cancel.is_set() else None)
        poll.start()
    try:
        return app.exec()
    finally:
        # Native application Quit may bypass a window close event.
        controller.shutdown()
        window.library.thumbnails.close()
        window._close_settings()
        window.library.token.clear()
        window.timer.stop()
        window.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        if existing is None:
            app.shutdown()
