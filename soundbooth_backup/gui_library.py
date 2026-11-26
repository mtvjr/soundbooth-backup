"""Native PySide6 desktop view for Soundbooth Backup."""

from __future__ import annotations

from pathlib import Path
from decimal import Decimal, InvalidOperation
import hashlib

from PySide6.QtCore import (
    Qt,
    QSize,
    QLocale,
    QSignalBlocker,
    QTimer,
    QUrl,
)
from PySide6.QtGui import QAction, QColor, QDesktopServices, QPainter, QPalette
from PySide6.QtWidgets import (
    QFileDialog,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
    QSplitter,
    QStackedWidget,
    QSizePolicy,
    QToolButton,
    QMessageBox,
    QMenu,
    QTreeWidget,
    QTreeWidgetItem,
    QStyle,
)

from .gui_details import MetadataPanel
from .gui_windows import BackupSettingsWindow
from .network import NetworkSettings
from .service import BookProgress, Options
from .session import validate_session_token


from PySide6.QtCore import Signal
from .desktop import DesktopState
from .qt_progress import SUBTITLE_ROLE, TwoLineDelegate, progress_indicator, group_progress


def episode_sort_key(ordinal: str):
    """Sort numbered episodes first, then specials, then missing numbers."""
    value = ordinal.strip()
    try:
        number = Decimal(value)
        if number.is_finite():
            return (0, number, "")
    except InvalidOperation:
        pass
    return (1 if value else 2, Decimal(0), value.casefold())


def season_number(season: str) -> str:
    parts = season.strip().split(maxsplit=1)
    return parts[1] if len(parts) == 2 and parts[0].casefold() == "season" else season


def series_details(season: str, episodes: str, *, group: bool = False) -> str:
    season_label = f"Season {season_number(season)}" if season.strip() else ""
    episode_label = f"{'Episodes' if group else 'Episode'} {episodes}" if episodes.strip() else ""
    return ", ".join(filter(None, (season_label, episode_label)))


def duration_text(seconds: float) -> str:
    value = round(seconds)
    return f"{value // 3600}:{value % 3600 // 60:02}:{value % 60:02}"


def size_text(size: int) -> str:
    return QLocale().formattedDataSize(size, 1, QLocale.DataSizeFormat.DataSizeIecFormat)


def episode_ranges(ordinals):
    """Collapse consecutive episode numbers; retain nonnumeric episode labels."""
    values = {value.strip() for value in ordinals if value.strip()}
    numbers = sorted({int(value) for value in values if value.isascii() and value.isdecimal()})
    ranges: list[tuple[int, int]] = []
    for number in numbers:
        if ranges and number == ranges[-1][1] + 1:
            ranges[-1] = (ranges[-1][0], number)
        else:
            ranges.append((number, number))
    labels = [str(start) if start == end else f"{start}-{end}" for start, end in ranges]
    labels.extend(
        sorted((value for value in values if not (value.isascii() and value.isdecimal())), key=str.casefold)
    )
    return ", ".join(labels)


class LibraryPane(QWidget):
    """Library selection, progress cells, and metadata previews."""

    root_chosen = Signal()

    def __init__(self, controller, show_error, start_action, parent=None):
        super().__init__(parent)
        self.controller = controller
        self._show_error = show_error
        self._start_action = start_action
        self._updating_table = False
        self._tree_entries = None
        self._book_items = {}
        self._step_widgets = {}
        self._step_indicators = {}
        self._group_progress_widgets = {}
        self._group_members = {}
        self._selected_ids: set[str] = set()
        self._selection_timer = QTimer(self)
        self._selection_timer.setSingleShot(True)
        self._selection_timer.timeout.connect(self._update_selection_count)
        self._last_entries = None
        self._detail_rendered = None
        self._build()
        self.token.textChanged.connect(self._validate_token)
        self._validate_token()

    def _build(self):
        box = QVBoxLayout(self)
        form = QGridLayout()
        form.setColumnStretch(2, 1)
        self.token = QLineEdit()
        self.token.setEchoMode(QLineEdit.EchoMode.Password)
        self.token.setPlaceholderText("Session token (saved in OS credential store)")
        self.token.setAccessibleName("Session token")
        self.token.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.token.setToolTip(
            "Insert the value of __Secure-authjs.session-token from your browser’s cookies for soundbooth.app."
        )
        self.root_edit = QLineEdit(str(self.controller.root))
        self.root_edit.setToolTip("Choose a download folder. Press Enter to apply an edited path.")
        self.root_edit.setAccessibleName("Backup folder")
        self.root_edit.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.pick_root = QPushButton("Choose…")
        self.pick_root.clicked.connect(self._pick_root)
        self.open_folder_button = QPushButton("Open folder")
        self.open_folder_button.clicked.connect(self._open_folder)
        self.clear_cache_button = QPushButton("Clear cache")
        self.clear_cache_button.setToolTip(
            "Remove temporary files for all books. Keep audiobooks, book details, covers, and unfinished work."
        )
        self.clear_cache_button.clicked.connect(self._clear_cache)
        self.token_status = QLabel()
        self.token_status.setTextFormat(Qt.TextFormat.PlainText)
        self.token_status.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.token_status.setMinimumWidth(20)
        self.token_status.setCursor(Qt.CursorShape.WhatsThisCursor)
        self.load_button = QPushButton("Refresh Library")
        self.load_button.clicked.connect(self._load_library)
        label_alignment = Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        for row_number, (caption, field) in enumerate(
            (("Session cookie", self.token), ("Backup folder", self.root_edit))
        ):
            label = QLabel(caption)
            label.setBuddy(field)
            form.addWidget(label, row_number, 0, alignment=label_alignment)
            form.addWidget(field, row_number, 2)
        form.addWidget(self.token_status, 0, 1)
        form.addWidget(self.load_button, 0, 3, alignment=Qt.AlignmentFlag.AlignLeft)
        folder_actions = QHBoxLayout()
        folder_actions.setContentsMargins(0, 0, 0, 0)
        folder_actions.addWidget(self.pick_root)
        folder_actions.addWidget(self.open_folder_button)
        folder_actions.addWidget(self.clear_cache_button)
        form.addLayout(folder_actions, 1, 3)
        box.addLayout(form)

        row = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setPlaceholderText("Filter title, series, season, or author")
        self.search.setAccessibleName("Filter library")
        self.search.textChanged.connect(self._render_library)
        row.addWidget(self.search, 1)
        self.select_visible = QPushButton("Select visible")
        self.select_visible.clicked.connect(lambda: self._check_visible(True))
        self.select_none = QPushButton("Select none")
        self.select_none.clicked.connect(self._clear_selection)
        row.addWidget(self.select_visible)
        row.addWidget(self.select_none)
        box.addLayout(row)

        self.table = QTreeWidget()
        self.table.setColumnCount(5)
        self.table.setHeaderLabels(["Title", "Series", "Duration", "File Size", "Backup Progress"])
        self.table.setAccessibleName("Library grouped by season")
        self.table.setSelectionBehavior(QTreeWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTreeWidget.SelectionMode.SingleSelection)
        self.table.setUniformRowHeights(True)
        self.table.setItemDelegateForColumn(0, TwoLineDelegate(self.table))
        self.table.setItemDelegateForColumn(1, TwoLineDelegate(self.table, bold_primary=False))
        self.table.setAlternatingRowColors(True)
        self.table.setMinimumHeight(280)
        self.table.setEditTriggers(QTreeWidget.EditTrigger.NoEditTriggers)
        self.table.header().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self.table.header().setStretchLastSection(False)
        self.table.header().setMinimumSectionSize(24)
        self.table.header().moveSection(4, 1)
        self.table.setColumnWidth(0, 240)
        for col, width in ((1, 170), (2, 90), (3, 80), (4, 160)):
            self.table.setColumnWidth(col, width)
        self.table.itemChanged.connect(self._selection_changed)
        self.table.currentItemChanged.connect(self._highlight_changed)
        self.library_splitter = QSplitter(Qt.Orientation.Horizontal)
        self.library_splitter.setChildrenCollapsible(False)
        self.empty_message = QLabel()
        self.empty_message.setTextFormat(Qt.TextFormat.PlainText)
        self.empty_message.setWordWrap(True)
        self.empty_message.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.library_stack = QStackedWidget()
        self.library_stack.addWidget(self.table)
        self.library_stack.addWidget(self.empty_message)
        self.library_splitter.addWidget(self.library_stack)
        sidebar = QWidget()
        sidebar.setMinimumWidth(260)
        detail_layout = QVBoxLayout(sidebar)
        detail_layout.setContentsMargins(0, 0, 0, 0)
        self.details_panel = MetadataPanel()
        detail_layout.addWidget(self.details_panel, 1)
        self.open_book_button = QPushButton("Open audiobook")
        self.open_book_button.setToolTip("Open audiobook in default player")
        self.open_book_button.clicked.connect(self._open_book)
        detail_layout.addWidget(self.open_book_button, alignment=Qt.AlignmentFlag.AlignLeft)
        self.library_splitter.addWidget(sidebar)
        self.library_splitter.setStretchFactor(0, 3)
        self.library_splitter.setStretchFactor(1, 1)
        self.library_splitter.setSizes([880, 320])
        box.addWidget(self.library_splitter, 1)

        self.settings_dialog = BackupSettingsWindow(self)
        self.selection_count = QLabel("0 selected")
        self.backup_button = QToolButton()
        self.backup_action = QAction("Back up selected", self.backup_button)
        self.backup_action.setToolTip("Back up selected books.")
        self.backup_action.triggered.connect(self._backup)
        self.backup_button.setDefaultAction(self.backup_action)
        self.backup_button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        self.backup_button.setPopupMode(QToolButton.ToolButtonPopupMode.MenuButtonPopup)
        self.backup_button.setAccessibleDescription(
            "Back up checked books. The menu offers replacement of checked backups."
        )
        menu = QMenu(self.backup_button)
        self.replace_action = menu.addAction("Replace Backups 🗑️")
        self.replace_action.triggered.connect(self._replace_backups)
        self.backup_button.setMenu(menu)
        actions = QHBoxLayout()
        self.selection_note = QLabel()
        self.selection_note.setTextFormat(Qt.TextFormat.PlainText)
        actions.addWidget(self.selection_note)
        actions.addStretch()
        self.cover_notice = QLabel("Cover art off")
        self.cover_notice.setToolTip("The next new backup will omit cover art.")
        self.cover_notice.hide()
        actions.addWidget(self.cover_notice)
        actions.addSpacing(10)
        actions.addWidget(self.selection_count)
        self.verify_button = QPushButton("Verify")
        self.verify_button.setToolTip("Check selected backups for damage.")
        self.verify_button.clicked.connect(self._verify_checked)
        self.delete_button = QPushButton("Delete selected")
        self.delete_button.setToolTip("Delete selected backups")
        self.delete_button.clicked.connect(self._delete_selected)
        for button in (
            self.verify_button,
            self.delete_button,
        ):
            actions.addWidget(button)
        actions.addWidget(self.backup_button)
        box.addLayout(actions)

    def download_root(self) -> Path:
        value = self.root_edit.text().strip()
        if not value:
            raise ValueError("Choose a backup folder first.")
        return Path(value).expanduser().absolute()

    def network_settings(self) -> NetworkSettings:
        settings = self.settings_dialog.applied
        return NetworkSettings(interval=settings.interval, mib_per_second=settings.rate)

    def _checked_backups(self):
        local = {row.entry.id: row for row in self.controller.snapshot().local_backups}
        return [local[book_id] for book_id in self._checked_ids() if book_id in local]

    def _checked_ids(self, *, downloaded: bool | None = None):
        state = self.controller.snapshot()
        available = {row.entry.id for row in state.local_backups if row.audiobook}
        ordered = []
        for i in range(self.table.topLevelItemCount()):
            group = self.table.topLevelItem(i)
            if group is None:
                continue
            for j in range(group.childCount()):
                item = group.child(j)
                if item is None:
                    continue
                book_id = item.data(0, Qt.ItemDataRole.UserRole)
                if book_id in self._selected_ids and (
                    downloaded is None or (book_id in available) == downloaded
                ):
                    ordered.append(book_id)
        return ordered

    def _backup_ids(self):
        local = {row.entry.id: row for row in self.controller.snapshot().local_backups}
        return [
            book_id
            for book_id in self._checked_ids()
            if book_id not in local or not local[book_id].audiobook or local[book_id].run_id
        ]

    def _open_folder(self):
        try:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.download_root())))
        except Exception as error:
            self._show_error(error)

    def _open_book(self):
        book_id = self._highlighted_id()
        row = next((row for row in self.controller.snapshot().local_backups if row.entry.id == book_id), None)
        if row and row.audiobook:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(row.audiobook)))

    def _verify_checked(self):
        if any(row.manifest and row.audiobook for row in self._checked_backups()):
            self._start_action()
            try:
                self.controller.verify_selected(self._checked_ids(downloaded=True))
            except Exception as error:
                self._show_error(error)

    def _confirm_destructive(self, title, text, action):
        dialog = QMessageBox(QMessageBox.Icon.Warning, title, text, QMessageBox.StandardButton.Cancel, self)
        confirm = dialog.addButton(action, QMessageBox.ButtonRole.DestructiveRole)
        dialog.setDefaultButton(QMessageBox.StandardButton.Cancel)
        dialog.setEscapeButton(QMessageBox.StandardButton.Cancel)
        dialog.exec()
        confirmed = dialog.clickedButton() == confirm
        dialog.deleteLater()
        return confirmed

    def _delete_selected(self):
        downloaded = set(self._checked_ids(downloaded=True))
        selected = [entry for entry in self.controller.snapshot().entries if entry.id in downloaded]
        if not selected:
            return
        titles = "\n".join(entry.title for entry in selected[:10])
        if len(selected) > 10:
            titles += f"\n… and {len(selected) - 10} more"
        confirmed = self._confirm_destructive(
            "Delete selected backups?",
            f"Delete audiobooks, originals, and unfinished work for {len(selected)} book(s)?\n\n{titles}\n\nLibrary metadata and cover previews will be kept.",
            "Delete",
        )
        if confirmed:
            try:
                self._start_action()
                self.controller.delete_selected([entry.id for entry in selected], self.download_root())
            except Exception as error:
                self._show_error(error)

    def _clear_cache(self):
        try:
            self._start_action()
            self.controller.clear_cache(self.download_root())
        except Exception as error:
            self._show_error(error)

    def _update_file_actions(self):
        state = self.controller.snapshot()
        try:
            root_matches = self.download_root() == self.controller.root
        except ValueError:
            root_matches = False
        idle = not state.busy and root_matches
        rows = self._checked_backups()
        self.open_book_button.setEnabled(
            root_matches
            and any(row.entry.id == self._highlighted_id() and row.audiobook for row in state.local_backups)
        )
        self.verify_button.setEnabled(idle and any(row.manifest and row.audiobook for row in rows))
        ids = self._backup_ids()
        offline = {row.entry.id for row in rows if row.run_id and row.offline}
        self.backup_action.setEnabled(idle and bool(ids) and (self._token_valid or set(ids) <= offline))
        replace_enabled = idle and self._token_valid and bool(self._selected_ids)
        self.replace_action.setEnabled(replace_enabled)
        # Keep the native menu usable when only replacement is available.
        # QToolButton dispatches the main click through the disabled QAction.
        self.backup_button.setEnabled(self.backup_action.isEnabled() or replace_enabled)
        self.delete_button.setEnabled(idle and bool(self._checked_ids(downloaded=True)))

    def _pick_root(self):
        path = QFileDialog.getExistingDirectory(self, "Choose backup folder", self.root_edit.text())
        if path:
            self.root_edit.setText(path)
            self.root_chosen.emit()

    def _validate_token(self):
        try:
            validate_session_token(self.token.text())
            self._token_valid = True
            message = "Format looks valid. Refresh Library to check access."
        except ValueError as exc:
            self._token_valid = False
            message = str(exc)
        self._token_message = message
        self._render_token_status(self.controller.snapshot())
        self.load_button.setEnabled(self._token_valid and not self.controller.snapshot().busy)
        self._update_file_actions()

    def _render_token_status(self, state):
        rejected = (
            state.authentication_failure == hashlib.sha256(self.token.text().strip().encode()).hexdigest()
        )
        valid = self._token_valid and not rejected
        message = (
            "Soundbooth rejected this session. Copy a new session cookie, then refresh the library."
            if rejected
            else self._token_message
        )
        self.token_status.setText("✓" if valid else "✕")
        palette = self.token_status.palette()
        dark = palette.color(QPalette.ColorRole.Window).lightness() < 128
        color = ("#70d68c" if dark else "#237a3b") if valid else ("#ff8078" if dark else "#b42318")
        palette.setColor(QPalette.ColorRole.WindowText, QColor(color))
        self.token_status.setPalette(palette)
        self.token_status.setToolTip(message)
        self.token_status.setAccessibleName(
            "Session cookie rejected"
            if rejected
            else "Session cookie format valid"
            if valid
            else "Session cookie format invalid"
        )
        self.token_status.setAccessibleDescription(message)

    def _load_library(self):
        self._start_action()
        try:
            self.controller.load_library(
                validate_session_token(self.token.text()),
                self.network_settings(),
                self.download_root(),
            )
        except Exception as exc:
            self._show_error(exc)

    def _replace_backups(self):
        selected = [entry for entry in self.controller.snapshot().entries if entry.id in self._selected_ids]
        if not selected:
            return
        titles = "\n".join(entry.title for entry in selected[:10])
        if len(selected) > 10:
            titles += f"\n… and {len(selected) - 10} more"
        confirmed = self._confirm_destructive(
            "Replace selected backups?",
            f"Delete existing backups and cached audio for {len(selected)} checked book(s), then download them again?\n\n{titles}\n\nExisting files are removed before replacement succeeds. Library metadata and cover previews are kept.",
            "Replace",
        )
        if confirmed:
            self._backup(replace_existing=True)

    def _backup(self, *, replace_existing=False):
        self._start_action()
        try:
            ids = self._checked_ids()
            if not ids:
                raise ValueError("Select at least one book that is not already backed up.")
            options = Options(
                no_cover=self.settings_dialog.applied.no_cover,
                replace_backups=replace_existing,
            )
            offline = {row.entry.id for row in self._checked_backups() if row.run_id and row.offline}
            self.controller.backup_selected(
                self.token.text().strip()
                if not replace_existing and set(ids) <= offline
                else validate_session_token(self.token.text()),
                ids,
                self.download_root(),
                options,
                self.network_settings(),
            )
            self.settings_dialog.consume_cover_choice()
        except Exception as exc:
            self._show_error(exc)

    def _render_library(self):
        current = self._highlighted_id()
        state = self.controller.snapshot()
        query = self.search.text().casefold()
        self._updating_table = True
        if state.entries != self._tree_entries:
            self.table.clear()
            self._book_items = {}
            self._step_widgets = {}
            self._step_indicators = {}
            self._group_progress_widgets = {}
            self._group_members = {}
            groups = {}
            authors: dict[tuple[str, str], set[str]] = {}
            episodes: dict[tuple[str, str], list[str]] = {}
            for entry in sorted(
                state.entries,
                key=lambda entry: (
                    entry.series.casefold(),
                    entry.season.casefold(),
                    episode_sort_key(entry.ordinal),
                ),
            ):
                key = (entry.series, entry.season)
                authors.setdefault(key, set()).add(entry.author.strip())
                episodes.setdefault(key, []).append(entry.ordinal)
                if key not in groups:
                    label = " — ".join(filter(None, (entry.series, entry.season or "Unspecified season")))
                    context = label
                    group = QTreeWidgetItem([label, entry.series])
                    font = group.font(0)
                    font.setBold(True)
                    group.setFont(0, font)
                    group.setFlags(
                        Qt.ItemFlag.ItemIsEnabled
                        | Qt.ItemFlag.ItemIsSelectable
                        | Qt.ItemFlag.ItemIsUserCheckable
                        | Qt.ItemFlag.ItemIsAutoTristate
                    )
                    group.setCheckState(0, Qt.CheckState.Unchecked)
                    group.setToolTip(
                        0, f"{context}\nSelect all books in this season, including hidden books."
                    )
                    self.table.addTopLevelItem(group)
                    group.setExpanded(True)
                    groups[key] = group
                    self._group_progress_widgets[key] = self._add_progress_cell(group, context)
                    self._group_members[key] = []
                item = QTreeWidgetItem([entry.title, entry.series])
                item.setData(0, SUBTITLE_ROLE, entry.author)
                item.setData(
                    0, Qt.ItemDataRole.AccessibleTextRole, f"{entry.title}, {entry.author}".rstrip(", ")
                )
                item.setFlags(
                    Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsUserCheckable
                )
                item.setData(0, Qt.ItemDataRole.UserRole, entry.id)
                item.setCheckState(
                    0, Qt.CheckState.Checked if entry.id in self._selected_ids else Qt.CheckState.Unchecked
                )
                item.setToolTip(0, "\n".join(filter(None, (entry.title, entry.author))))
                self._set_series_details(item, series_details(entry.season, entry.ordinal))
                groups[key].addChild(item)
                self._book_items[entry.id] = item
                self._group_members[key].append(entry.id)
                widgets, indicators = self._add_progress_cell(item, entry.title)
                self._step_widgets[entry.id] = widgets
                self._step_indicators[entry.id] = indicators
            for key, group in groups.items():
                label = ", ".join(sorted(filter(None, authors[key]), key=str.casefold))
                group.setData(0, SUBTITLE_ROLE, label)
                group.setData(
                    0,
                    Qt.ItemDataRole.AccessibleTextRole,
                    ", ".join(filter(None, (key[0], key[1] or "Unspecified season", label))),
                )
                episode_label = episode_ranges(episodes[key])
                self._set_series_details(group, series_details(key[1], episode_label, group=True))
            self._tree_entries = state.entries
        for entry in state.entries:
            item = self._book_items[entry.id]
            matches = query in " ".join((entry.title, entry.series, entry.season, entry.author)).casefold()
            item.setHidden(not matches)
        for index in range(self.table.topLevelItemCount()):
            group_item = self.table.topLevelItem(index)
            if group_item is not None:
                children = [group_item.child(i) for i in range(group_item.childCount())]
                group_item.setHidden(all(child is None or child.isHidden() for child in children))
        selected_item = self.table.currentItem()
        if current in self._book_items and not self._book_items[current].isHidden():
            self.table.setCurrentItem(self._book_items[current])
        elif selected_item is not None and selected_item.isHidden():
            self.table.clearSelection()
            self.table.selectionModel().clearCurrentIndex()
        self._updating_table = False
        self._update_selection_count()
        self._update_empty_state(state)
        self._highlight_changed()

    def _highlighted_id(self):
        item = self.table.currentItem()
        return item.data(0, Qt.ItemDataRole.UserRole) if item else None

    def _set_series_details(self, item, subtitle):
        item.setData(1, SUBTITLE_ROLE, subtitle)
        item.setData(1, Qt.ItemDataRole.AccessibleTextRole, ", ".join(filter(None, (item.text(1), subtitle))))
        item.setToolTip(1, "\n".join(filter(None, (item.text(1), subtitle))))

    def _render_metrics(self, state):
        durations = dict(state.durations)
        sizes = {}
        for row in state.local_backups:
            if row.duration_seconds is not None:
                durations.setdefault(row.entry.id, row.duration_seconds)
            if row.size_bytes is not None:
                sizes[row.entry.id] = row.size_bytes
        if state.detail_book:
            durations[state.detail_book.id] = sum(c.duration_seconds for c in state.detail_book.chapters)
        for book_id, item in self._book_items.items():
            item.setText(2, duration_text(durations[book_id]) if book_id in durations else "—")
            item.setText(3, size_text(sizes[book_id]) if book_id in sizes else "—")
            item.setToolTip(2, item.text(2) if book_id in durations else "Duration not available yet.")
            item.setToolTip(
                3, f"{sizes[book_id]:,} bytes" if book_id in sizes else "No audiobook size available."
            )
        for index in range(self.table.topLevelItemCount()):
            group = self.table.topLevelItem(index)
            if group is None:
                continue
            members = [
                child.data(0, Qt.ItemDataRole.UserRole)
                for i in range(group.childCount())
                if (child := group.child(i)) is not None
            ]
            known = [durations[book_id] for book_id in members if book_id in durations]
            duration = duration_text(sum(known)) if known else "—"
            group.setText(2, ("≥ " if known and len(known) < len(members) else "") + duration)
            group.setToolTip(2, f"Duration available for {len(known)}/{len(members)} books.")
            known_sizes = [sizes[book_id] for book_id in members if book_id in sizes]
            group.setText(3, size_text(sum(known_sizes)) if known_sizes else "—")
            group.setToolTip(
                3, "Size of saved audiobooks." if known_sizes else "No audiobook sizes available."
            )

    def _add_progress_cell(self, item, title):
        cell = QWidget()
        layout = QVBoxLayout(cell)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(2)
        status_row = QHBoxLayout()
        status_row.setSpacing(4)
        progress_row = QHBoxLayout()
        progress_row.setSpacing(6)
        icon = QLabel()
        icon.setFixedWidth(18)
        stage = QLabel()
        stage.setTextFormat(Qt.TextFormat.PlainText)
        bar = QProgressBar()
        bar.setMinimumWidth(35)
        bar.setTextVisible(False)
        bar.setRange(0, 1)
        bar.setValue(0)
        bar.setMaximumHeight(16)
        bar.hide()
        bar.setAccessibleName(f"{title}: backup steps")
        counter = QLabel("—")
        counter.setTextFormat(Qt.TextFormat.PlainText)
        counter.hide()
        status_row.addWidget(icon)
        status_row.addWidget(stage, 1)
        progress_row.addWidget(counter)
        progress_row.addWidget(bar, 1)
        layout.addStretch()
        layout.addLayout(status_row)
        layout.addLayout(progress_row)
        layout.addStretch()
        self.table.setItemWidget(item, 4, cell)
        return (bar, counter), (icon, stage)

    def _render_progress_cell(self, widgets, indicators, row, *, running=False):
        bar, label = widgets
        icon_widget, stage_label = indicators
        visible = row is not None and (running or row.status == "failed")
        bar.setVisible(visible)
        label.setVisible(visible)
        if row is None:
            icon_widget.clear()
            icon_widget.setAccessibleName("")
            icon_widget.setToolTip("")
            stage_label.setText("Not backed up")
            stage_label.setToolTip("")
            bar.setRange(0, 1)
            bar.setValue(0)
            label.setText("—")
            bar.setToolTip("Not backed up.")
            bar.setAccessibleDescription("Not backed up.")
            label.setToolTip("")
            return
        icon, stage = progress_indicator(row)
        icon_widget.setPixmap(self._stage_icon(icon))
        icon_widget.setAccessibleName(stage)
        stage_label.setText(stage)
        icon_widget.setToolTip(row.activity)
        stage_label.setToolTip(row.activity)
        bar.setRange(0, row.total_steps or 1)
        bar.setValue(row.completed_steps if row.total_steps is not None else 0)
        text = f"{row.completed_steps}/{row.total_steps if row.total_steps is not None else '?'}"
        if row.status in ("failed", "cancelled"):
            text += f" · {row.status}"
        label.setText(text)
        bar.setToolTip(row.activity)
        label.setToolTip(row.activity)
        bar.setAccessibleDescription(f"Steps completed {text}. {row.activity}")

    def _highlight_changed(self, *_):
        if self._updating_table:
            return
        self._detail_rendered = None
        self._maybe_load_details()
        self._render_details()
        self._update_file_actions()

    def _render_details(self):
        state = self.controller.snapshot()
        book_id = self._highlighted_id()
        entry = next((e for e in state.entries if e.id == book_id), None)
        book = state.detail_book if state.detail_id == book_id else None
        cover = state.detail_cover if book else b""
        error = state.detail_error if state.detail_id == book_id else ""
        local = next((row for row in state.local_backups if row.entry.id == book_id), None)
        size = local.size_bytes if local else None
        duration = (
            sum(c.duration_seconds for c in book.chapters)
            if book
            else dict(state.durations).get(book_id, local.duration_seconds if local else None)
        )
        key = (
            entry,
            book,
            cover,
            error,
            duration,
            size,
            state.busy,
            state.preview_scanning,
            state.authentication_failure,
        )
        if key == self._detail_rendered:
            return
        self._detail_rendered = key
        if entry is None:
            self.details_panel.show_metadata(
                "Book details", [], "", [], [], b"", "Highlight a book to view its information."
            )
            return
        information = [
            ("Author", (book.author if book else entry.author) or "—"),
            ("Series", (book.series if book else entry.series) or "—"),
            ("Season", season_number(entry.season) or "—"),
            ("Episode", entry.ordinal or "—"),
            ("Duration", duration_text(duration) if duration is not None else "—"),
            ("File size", size_text(size) if size is not None else "—"),
        ]
        identifiers = [("Book ID", entry.id)]
        chapters = []
        description = ""
        notice = error
        if book:
            information += [
                ("Contributors", ", ".join(book.contributors) or "—"),
                ("Chapters", str(len(book.chapters))),
            ]
            description = book.description or "No description available."
            for n, chapter in enumerate(book.chapters, 1):
                chapters.append(
                    (f"Chapter {n}", f"{chapter.title}\n{duration_text(chapter.duration_seconds)}")
                )
                identifiers += [
                    (f"Chapter {n} ID", chapter.id),
                    (f"Chapter {n} revision", chapter.revision or "—"),
                    (f"Chapter {n} seconds", f"{chapter.duration_seconds:g}"),
                ]
        elif not error:
            notice = (
                "Metadata and cover art are loading in the background."
                if state.preview_scanning
                else "Details will load after the current task."
                if state.busy
                else "Refresh Library to load complete details."
                if self._token_valid
                else "Enter a valid session cookie and refresh the library to load details."
            )
        self.details_panel.show_metadata(
            book.title if book else entry.title,
            information,
            description,
            chapters,
            identifiers,
            cover,
            notice,
        )

    def _maybe_load_details(self):
        book_id = self._highlighted_id()
        if book_id:
            self.controller.prioritize_details(book_id)

    def _check_visible(self, checked):
        with QSignalBlocker(self.table):
            for book_id, item in self._book_items.items():
                if not item.isHidden():
                    item.setCheckState(0, Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked)
                    if checked:
                        self._selected_ids.add(book_id)
                    else:
                        self._selected_ids.discard(book_id)
        self._update_selection_count()

    def _clear_selection(self):
        self._selected_ids.clear()
        with QSignalBlocker(self.table):
            for item in self._book_items.values():
                item.setCheckState(0, Qt.CheckState.Unchecked)
        self._update_selection_count()

    def _selection_changed(self, item, column):
        if self._updating_table or column != 0:
            return
        entry_id = item.data(0, Qt.ItemDataRole.UserRole)
        if not entry_id:
            return  # Qt's native auto-tristate control propagates parent changes to children.
        if item.checkState(0) == Qt.CheckState.Checked:
            self._selected_ids.add(entry_id)
        else:
            self._selected_ids.discard(entry_id)
        self._selection_timer.start(0)

    def _update_selection_count(self):
        self._selection_timer.stop()
        hidden = sum(
            self._book_items[book_id].isHidden()
            for book_id in self._selected_ids
            if book_id in self._book_items
        )
        self.selection_count.setText(
            f"{len(self._selected_ids)} selected" + (f" · {hidden} hidden" if hidden else "")
        )
        self._update_file_actions()

    def _update_empty_state(self, state):
        visible = any(not item.isHidden() for item in self._book_items.values())
        message = (
            "No matching books."
            if state.entries
            else "Loading library…"
            if state.busy
            else "Refresh Library to load your purchases."
        )
        self.empty_message.setText(message)
        self.library_stack.setCurrentWidget(self.table if visible else self.empty_message)

    def _stage_icon(self, icon):
        image = self.style().standardIcon(icon).pixmap(QSize(16, 16), self.devicePixelRatioF())
        if icon in (
            QStyle.StandardPixmap.SP_ArrowDown,
            QStyle.StandardPixmap.SP_MediaPause,
            QStyle.StandardPixmap.SP_MediaVolume,
            QStyle.StandardPixmap.SP_FileDialogInfoView,
        ):
            # Some native standard glyphs stay black in dark mode. Preserve the
            # native shape, with the same palette text color as its adjacent label.
            painter = QPainter(image)
            painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceIn)
            painter.fillRect(image.rect(), self.palette().color(QPalette.ColorRole.Text))
            painter.end()
        return image

    def update_state(self, state: DesktopState, *, allow_details: bool = True) -> None:
        self._render_token_status(state)
        self.cover_notice.setVisible(self.settings_dialog.applied.no_cover)
        mutable = (
            self.load_button,
            self.search,
            self.table,
            self.select_visible,
            self.select_none,
            self.backup_button,
            self.token,
            self.root_edit,
            self.pick_root,
            self.delete_button,
            self.clear_cache_button,
        )
        self.settings_dialog.set_editable(not state.busy)
        for widget in mutable:
            widget.setEnabled(not state.busy)
        for widget in (self.table, self.search, self.select_visible, self.select_none):
            widget.setEnabled(True)
        self.selection_note.setText("Selection edits apply to the next action." if state.busy else "")
        self.load_button.setEnabled(not state.busy and self._token_valid)
        if state.entries != self._last_entries:
            self._last_entries = state.entries
            self._selected_ids.intersection_update(entry.id for entry in state.entries)
            self._render_library()
        self._render_metrics(state)
        self._update_empty_state(state)
        progress_by_id = {row.entry.id: row.progress for row in state.local_backups}
        progress_by_id.update({row.book_id: row for row in state.book_progress})
        active_ids = (
            {row.book_id for row in state.book_progress}
            if state.busy and state.phase in ("backing up", "resuming", "verifying backups")
            else set()
        )
        for book_id, widgets in self._step_widgets.items():
            self._render_progress_cell(
                widgets,
                self._step_indicators[book_id],
                progress_by_id.get(book_id),
                running=book_id in active_ids,
            )
        titles = {entry.id: entry.title for entry in state.entries}
        for key, (widgets, indicators) in self._group_progress_widgets.items():
            members = self._group_members[key]
            participating = [book_id for book_id in members if book_id in active_ids] or members
            rows = [
                (
                    titles[book_id],
                    progress_by_id.get(
                        book_id, BookProgress(book_id, status="unfinished", activity="Not backed up")
                    ),
                )
                for book_id in participating
            ]
            self._render_progress_cell(
                widgets, indicators, group_progress(rows), running=bool(active_ids.intersection(members))
            )
        self._render_details()
        if allow_details:
            self._maybe_load_details()
            if not state.busy or state.phase in ("backing up", "resuming"):
                self.controller.prefetch_library(
                    self.token.text() if self._token_valid else "", self.network_settings()
                )
        self._update_file_actions()
