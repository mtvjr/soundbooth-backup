"""Native PySide6 desktop view for Soundbooth Backup."""

from __future__ import annotations

from pathlib import Path
from itertools import pairwise
from decimal import Decimal, InvalidOperation

from PySide6.QtCore import (
    Qt,
    QSize,
    QLocale,
    QSignalBlocker,
    Signal,
    QTimer,
    QUrl,
    QEvent,
)
from PySide6.QtGui import QAction, QDesktopServices, QKeySequence, QPainter, QPalette
from PySide6.QtWidgets import (
    QHBoxLayout,
    QGridLayout,
    QFormLayout,
    QSizePolicy,
    QApplication,
    QDialog,
    QDialogButtonBox,
    QHeaderView,
    QLabel,
    QLineEdit,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
    QSplitter,
    QStackedWidget,
    QToolButton,
    QMessageBox,
    QMenu,
    QTreeWidget,
    QTreeWidgetItem,
    QStyle,
)

from .gui_details import MetadataPanel
from .gui_windows import BackupSettingsWindow
from .gui_thumbnails import CoverThumbnails
from .network import NetworkSettings
from .service import BookProgress, Options
from .session import validate_session_token


from .desktop import DesktopState
from .qt_progress import EPISODE_ROLE, AUTHOR_ROLE, TitleDelegate, progress_indicator, group_progress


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


def episode_details(episodes: str, *, group: bool = False) -> str:
    return f"{'Episodes' if group else 'Episode'} {episodes}" if episodes.strip() else ""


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


_GROUP_KEY_ROLE = Qt.ItemDataRole.UserRole + 3


class LibraryPane(QWidget):
    """Library selection, progress cells, and metadata previews."""

    group_expansion_changed = Signal()
    compact_changed = Signal(bool)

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
        self._group_expansion: dict[tuple[str, str], bool] = {}
        self._selection_timer = QTimer(self)
        self._selection_timer.setSingleShot(True)
        self._selection_timer.timeout.connect(self._update_selection_count)
        self._last_entries = None
        self._detail_rendered = None
        self.compact = False
        self._compact_progress_width = None
        self.metrics_hidden = False
        self._wide_widths = [420, 180, 100, 100]
        self._wide_splitter = [880, 320]
        self._details_dialog = None
        self._dialog_book_id = None
        self._dialog_rendered = None
        self._layout_timer = QTimer(self)
        self._layout_timer.setSingleShot(True)
        self._layout_timer.timeout.connect(self._adapt_layout)
        self.thumbnails = CoverThumbnails()
        self._build()
        self._sync_settings()
        self.search.setFocus()

    def _build(self):
        box = QVBoxLayout(self)
        self.settings_dialog = BackupSettingsWindow(self.controller.root, self._commit_connection, self)
        self.token = self.settings_dialog.token
        self.root_edit = self.settings_dialog.root_edit
        self.token_status = self.settings_dialog.token_status
        self.pick_root = self.settings_dialog.pick_root
        self.settings_dialog.applied_changed.connect(self._sync_settings)
        self.open_folder_action = QAction("Open Downloads Folder", self)
        self.open_folder_action.triggered.connect(self._open_folder)
        self.clear_cache_action = QAction("Clear Cache", self)
        self.clear_cache_action.setToolTip(
            "Remove temporary files. Keep audiobooks, book details, covers, and unfinished work."
        )
        self.clear_cache_action.triggered.connect(self._clear_cache)
        self.load_button = QPushButton("Refresh Library")
        self.load_button.setToolTip("Refresh your library from Soundbooth Theater.")
        self.load_button.clicked.connect(self._load_library)

        self.toolbar = QFormLayout()
        self.toolbar.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        self.toolbar.setLabelAlignment(Qt.AlignmentFlag.AlignLeft)
        self.toolbar_fields = QWidget(self)
        self.toolbar_fields_layout = QHBoxLayout(self.toolbar_fields)
        self.toolbar_fields_layout.setContentsMargins(0, 0, 0, 0)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Filter title, series, season, or author")
        self.search.setAccessibleName("Filter library")
        self.search.textChanged.connect(self._render_library)
        self.select_visible = QPushButton("Select visible")
        self.select_visible.clicked.connect(lambda: self._check_visible(True))
        self.select_none = QPushButton("Select none")
        self.select_none.clicked.connect(self._clear_selection)
        box.addLayout(self.toolbar)

        self.table = QTreeWidget()
        self.table.setColumnCount(4)
        self.table.setHeaderLabels(["Title", "Backup Progress", "Duration", "File Size"])
        self.table.setAccessibleName("Library grouped by season")
        self.table.setSelectionBehavior(QTreeWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTreeWidget.SelectionMode.SingleSelection)
        self.table.setUniformRowHeights(True)
        self.table.setIconSize(QSize(36, 36))
        self.table.setItemDelegateForColumn(0, TitleDelegate(self.table))
        self.table.setAlternatingRowColors(True)
        self.table.setMinimumHeight(160)
        self.table.setEditTriggers(QTreeWidget.EditTrigger.NoEditTriggers)
        self.table.header().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self.table.header().setStretchLastSection(False)
        self.table.header().setMinimumSectionSize(24)
        self.table.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.table.setColumnWidth(0, 420)
        for col, width in ((1, 180), (2, 100), (3, 100)):
            self.table.setColumnWidth(col, width)
        self.table.header().sectionResized.connect(self._column_resized)
        self.table.itemExpanded.connect(lambda item: self._remember_expansion(item, True))
        self.table.itemCollapsed.connect(lambda item: self._remember_expansion(item, False))
        self.table.itemChanged.connect(self._selection_changed)
        self.table.itemDoubleClicked.connect(self._toggle_book_check)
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
        sidebar = self.sidebar = QWidget()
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
        self.library_splitter.splitterMoved.connect(self._remember_splitter)
        box.addWidget(self.library_splitter, 1)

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
        self.actions_layout = QGridLayout()
        self.selection_note = QLabel()
        self.selection_note.setWordWrap(True)
        self.selection_note.setTextFormat(Qt.TextFormat.PlainText)
        box.addWidget(self.selection_note)
        self.cover_notice = QLabel("Cover art off")
        self.cover_notice.setToolTip("New backups will omit cover art.")
        self.cover_notice.hide()
        self.verify_button = QPushButton("Verify")
        self.verify_button.setToolTip("Check selected backups for damage.")
        self.verify_button.clicked.connect(self._verify_checked)
        self.delete_button = QPushButton("Delete selected")
        self.delete_button.setToolTip("Delete selected backups")
        self.delete_button.clicked.connect(self._delete_selected)
        self.compact_actions = QFormLayout()
        self.compact_actions.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        self.compact_actions.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        self.selection_actions = QWidget(self)
        self.selection_actions_layout = QHBoxLayout(self.selection_actions)
        self.selection_actions_layout.setContentsMargins(0, 0, 0, 0)
        self.backup_actions = QWidget(self)
        self.backup_actions_layout = QHBoxLayout(self.backup_actions)
        self.backup_actions_layout.setContentsMargins(0, 0, 0, 0)
        self.backup_actions_layout.addStretch()
        self.compact_actions.addRow(self.selection_actions, self.backup_actions)
        self.details_action = QAction("Show details…", self)
        self.details_action.setShortcut("Ctrl+I")
        self.details_action.triggered.connect(self._show_details)
        self.details_controls = QWidget(self)
        self.details_controls.setAccessibleName("Book actions")
        self.details_controls.installEventFilter(self)
        self.details_controls.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        details_layout = QHBoxLayout(self.details_controls)
        details_layout.setContentsMargins(0, 0, 0, 0)
        self.compact_open_action = QAction("Open audiobook", self)
        self.compact_open_action.setShortcuts(QKeySequence.keyBindings(QKeySequence.StandardKey.Open))
        self.compact_open_action.setToolTip(self.open_book_button.toolTip())
        self.compact_open_action.triggered.connect(self._open_book)
        self.details_button = QToolButton()
        self.details_button.setDefaultAction(self.details_action)
        self.details_button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        self.compact_open_button = QToolButton()
        self.compact_open_button.setDefaultAction(self.compact_open_action)
        self.compact_open_button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        self.book_actions_menu = QMenu(self.details_button)
        self.book_actions_menu.addAction(self.compact_open_action)
        self._book_actions_split = False
        self._book_actions_primary_width = self.details_button.sizeHint().width()
        details_layout.addStretch()
        details_layout.addWidget(self.details_button)
        details_layout.addWidget(self.compact_open_button)
        for button in (self.details_button, self.compact_open_button):
            button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        box.addLayout(self.actions_layout)
        self._arrange_controls()

    def wide_requirement(self, include_metrics=True):
        """Budget in logical pixels, using current fonts and real control hints."""
        fm = self.fontMetrics()
        progress = max(fm.horizontalAdvance("Downloading"), fm.horizontalAdvance("12/120 · failed")) + 70
        widths = self.saved_column_widths()
        progress = max(progress, widths[1])
        tree = fm.averageCharWidth() * 30 + progress + 80
        if include_metrics:
            tree += sum(widths[2:])
        details = max(260, fm.averageCharWidth() * 24)
        toolbar = (
            sum(w.sizeHint().width() for w in (self.load_button, self.select_visible, self.select_none))
            + fm.averageCharWidth() * 25
            + 60
        )
        return max(tree + details + 50, toolbar)

    def _column_resized(self, column, _old_size, new_size):
        if column == 1 and self.compact:
            self._compact_progress_width = new_size
        if column:
            self._layout_timer.start(0)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._layout_timer.start(0)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange) and hasattr(
            self, "_layout_timer"
        ):
            # Refresh the stored menu-free width for a changed font/style.
            self._book_actions_primary_width = self.details_button.sizeHint().width()
            self._layout_timer.start(0)

    def _adapt_layout(self):
        # Keep room for a nested row's branch, checkbox, cover, and readable title.
        title_width = (
            2 * self.table.indentation()
            + self.table.iconSize().width()
            + self.table.style().pixelMetric(QStyle.PixelMetric.PM_IndicatorWidth)
            + self.fontMetrics().horizontalAdvance("Audiobook title")
            + 24
        )
        progress_width = max(150, self.fontMetrics().horizontalAdvance("12/120 · failed") + 49)
        band = self.fontMetrics().horizontalAdvance("MM")
        metrics_hidden = self.width() < self.wide_requirement() + (band if self.metrics_hidden else 0)
        compact = self.width() < self.wide_requirement(False) + (band if self.compact else 0)
        metrics_hidden = metrics_hidden or compact
        if metrics_hidden != self.metrics_hidden:
            if metrics_hidden:
                self._wide_widths = [self.table.columnWidth(i) for i in range(4)]
            self.metrics_hidden = metrics_hidden
            for column in (2, 3):
                self.table.setColumnHidden(column, metrics_hidden)
        if compact != self.compact:
            if compact:
                # Metrics may already be hidden; never save their zero widths.
                for column in (0, 1):
                    self._wide_widths[column] = self.table.columnWidth(column)
            self.compact = compact
            if not compact:
                self.table.setColumnWidth(1, self._wide_widths[1])
                self.library_splitter.setSizes(self._wide_splitter)
            self._arrange_controls()
            self.compact_changed.emit(compact)
        self._sync_sidebar()
        self.table.setMinimumWidth(
            title_width
            + progress_width
            + 2 * self.table.frameWidth()
            + self.table.verticalScrollBar().sizeHint().width()
            if self.compact
            else 0
        )
        if self.compact:
            # Reserve the counter, a short progress bar, and layout spacing;
            # let the stretching title column use the remaining room.
            width = self._compact_progress_width
            if width is None:
                width = progress_width
            width = min(
                width,
                max(self.table.header().minimumSectionSize(), self.table.viewport().width() - title_width),
            )
            if self.table.columnWidth(1) != width:
                with QSignalBlocker(self.table.header()):
                    self.table.setColumnWidth(1, width)
        self._sync_book_actions()

    def _sync_sidebar(self):
        focus = QApplication.focusWidget()
        focused = focus is self.sidebar or (focus is not None and self.sidebar.isAncestorOf(focus))
        was_hidden = self.sidebar.isHidden()
        self.sidebar.setVisible(not self.compact)
        if self.compact and focused:
            # Native styles may focus the scroll area automatically. Focus must
            # not pin the inspector open and squeeze the library to nothing.
            target = self.details_button if self.details_button.isEnabled() else self.table
            target.setFocus(Qt.FocusReason.OtherFocusReason)
        if was_hidden and not self.compact:
            self.library_splitter.setSizes(self._wide_splitter)

    def _arrange_controls(self):
        # Reuse the same controls; Qt wraps compact toolbar rows to fit.
        while self.toolbar.rowCount():
            self.toolbar.takeRow(0)
        while self.toolbar_fields_layout.count():
            self.toolbar_fields_layout.takeAt(0)
        while self.actions_layout.count():
            self.actions_layout.takeAt(0)
        for column in range(6):
            self.actions_layout.setColumnStretch(column, 0)
        if self.compact:
            self.toolbar.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
            self.toolbar.addRow(self.search)
            self.toolbar_fields_layout.addStretch()
            self.toolbar_fields_layout.addWidget(self.select_visible)
            self.toolbar_fields_layout.addWidget(self.select_none)
            self.toolbar.addRow(self.load_button, self.toolbar_fields)
            self.actions_layout.addWidget(self.selection_count, 0, 0)
            self.actions_layout.addWidget(self.cover_notice, 0, 1)
            self.actions_layout.addWidget(self.details_controls, 0, 3, 1, 2)
            self.selection_actions_layout.addWidget(self.verify_button)
            self.selection_actions_layout.addWidget(self.delete_button)
            self.backup_actions_layout.addWidget(self.backup_button)
            self.selection_actions.show()
            self.backup_actions.show()
            self.actions_layout.addLayout(self.compact_actions, 1, 0, 1, 5)
            self.actions_layout.setColumnStretch(3, 1)
        else:
            self.toolbar.setRowWrapPolicy(QFormLayout.RowWrapPolicy.DontWrapRows)
            self.toolbar_fields_layout.addWidget(self.search, 1)
            self.toolbar_fields_layout.addWidget(self.select_visible)
            self.toolbar_fields_layout.addWidget(self.select_none)
            self.toolbar.addRow(self.load_button, self.toolbar_fields)
            for column, widget in enumerate(
                (
                    self.selection_count,
                    self.cover_notice,
                    self.verify_button,
                    self.delete_button,
                    self.backup_button,
                )
            ):
                self.actions_layout.addWidget(widget, 0, column + (1 if column >= 2 else 0))
            self.selection_actions.hide()
            self.backup_actions.hide()
            self.actions_layout.setColumnStretch(2, 1)
        if not self.compact and (self.details_button.hasFocus() or self.compact_open_button.hasFocus()):
            self.table.setFocus()
        self.details_controls.setVisible(self.compact)
        order = [
            self.search,
            self.load_button,
            self.select_visible,
            self.select_none,
            self.table,
            self.details_button,
            self.compact_open_button,
            self.verify_button,
            self.delete_button,
            self.backup_button,
        ]
        for first, second in pairwise(order):
            QWidget.setTabOrder(first, second)

    def eventFilter(self, watched, event):
        if watched is getattr(self, "details_controls", None) and event.type() == QEvent.Type.Resize:
            # The grid can change this allocation without resizing the window.
            self._layout_timer.start(0)
        return super().eventFilter(watched, event)

    def _sync_book_actions(self):
        # Leave enough space for both complete buttons; otherwise use the same
        # native split-button pattern as Back up selected.
        layout = self.details_controls.layout()
        assert layout is not None
        margins = layout.contentsMargins()
        spacing = max(0, layout.spacing())
        # Use the widget's complete Qt size hint, including native padding.
        # Keep the separate-button width stable while its menu is attached.
        if not self._book_actions_split:
            self._book_actions_primary_width = self.details_button.sizeHint().width()
        primary_width = self._book_actions_primary_width
        required = (
            primary_width
            + self.compact_open_button.sizeHint().width()
            + spacing
            + margins.left()
            + margins.right()
        )
        split = self.details_controls.contentsRect().width() < required
        if split != self._book_actions_split:
            if split and self.compact_open_button.hasFocus():
                self.details_button.setFocus()
            self._book_actions_split = split
            # Qt accepts a null menu; PySide's annotation omits that case.
            self.details_button.setMenu(self.book_actions_menu if split else None)  # type: ignore[arg-type]
            self.details_button.setPopupMode(
                QToolButton.ToolButtonPopupMode.MenuButtonPopup
                if split
                else QToolButton.ToolButtonPopupMode.DelayedPopup
            )
        self.compact_open_button.setVisible(not split)

    def saved_column_widths(self):
        if self.compact:
            return list(self._wide_widths)
        return [
            self.table.columnWidth(i) if i < 2 or not self.metrics_hidden else self._wide_widths[i]
            for i in range(4)
        ]

    def _remember_splitter(self, *_):
        # splitterMoved is a user drag; automatic resize must not replace wide proportions.
        if not self.compact:
            self._wide_splitter = self.library_splitter.sizes()

    def saved_splitter_sizes(self):
        return list(self._wide_splitter) if self.compact else self.library_splitter.sizes()

    def restore_splitter_sizes(self, sizes):
        if (
            isinstance(sizes, list)
            and len(sizes) == 2
            and all(type(size) is int and 1 <= size <= 10000 for size in sizes)
        ):
            self._wide_splitter = list(sizes)
            if not self.compact:
                self.library_splitter.setSizes(sizes)

    def restore_column_widths(self, widths):
        for column, width in enumerate(widths):
            if type(width) is int and 24 <= width <= 3000:
                self._wide_widths[column] = width
                # Qt remembers resized hidden sections for their next show.
                # Only progress has a separate compact-mode width.
                if column and (not self.compact or column >= 2):
                    self.table.setColumnWidth(column, width)
        self._layout_timer.start(0)

    def _show_details(self):
        book_id = self._highlighted_id()
        if not book_id:
            return
        if self._details_dialog is None:
            dialog = self._details_dialog = QDialog(self)
            dialog.setModal(False)
            dialog.setAttribute(Qt.WidgetAttribute.WA_WindowPropagation)
            layout = QVBoxLayout(dialog)
            self.dialog_panel = MetadataPanel()
            layout.addWidget(self.dialog_panel)
            self.dialog_open = QPushButton("Open audiobook")
            self.dialog_open.clicked.connect(lambda: self._open_book_id(self._dialog_book_id))
            layout.addWidget(self.dialog_open)
            buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
            buttons.rejected.connect(dialog.reject)
            layout.addWidget(buttons)
            dialog.finished.connect(self._details_closed)
            dialog.resize(480, 560)
        self._dialog_book_id = book_id
        self._dialog_root = self.controller.root
        self._dialog_cached = None
        self._dialog_rendered = None
        self.controller.prioritize_details(book_id)
        self._render_dialog_details()
        available = self.screen().availableGeometry()
        self._details_dialog.resize(
            min(self._details_dialog.width(), max(1, available.width() - 40)),
            min(self._details_dialog.height(), max(1, available.height() - 60)),
        )
        self._details_dialog.show()
        self._details_dialog.raise_()
        self._details_dialog.activateWindow()

    def _details_closed(self, result):
        target = self.details_button if self.compact else self.table
        target.setFocus()

    def _render_dialog_details(self):
        if self._details_dialog is None or self._dialog_book_id is None:
            return
        if self._dialog_root != self.controller.root:
            self._details_dialog.reject()
            return
        state = self.controller.snapshot()
        entry = next((entry for entry in state.entries if entry.id == self._dialog_book_id), None)
        self._details_dialog.setWindowTitle(entry.title if entry else "Book details")
        self._render_details(self.dialog_panel, self._dialog_book_id)
        self.dialog_open.setEnabled(
            self.download_root() == self.controller.root
            and any(row.entry.id == self._dialog_book_id and row.audiobook for row in state.local_backups)
        )

    def download_root(self) -> Path:
        return self.settings_dialog.applied.root

    def session_token(self) -> str:
        return self.settings_dialog.applied.token

    def _commit_connection(self, settings):
        if self.controller.snapshot().busy:
            raise ValueError("Wait for the current operation to finish before applying settings.")
        if settings.root != self.controller.root:
            self.controller.change_root(settings.root)

    def _sync_settings(self, *_):
        try:
            validate_session_token(self.session_token())
            self._token_valid = True
        except ValueError:
            self._token_valid = False
        self.load_button.setEnabled(self._token_valid and not self.controller.snapshot().busy)
        self._update_file_actions()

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
        self._open_book_id(self._highlighted_id())

    def _open_book_id(self, book_id):
        row = next((row for row in self.controller.snapshot().local_backups if row.entry.id == book_id), None)
        if self.download_root() == self.controller.root and row and row.audiobook:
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
        self.compact_open_action.setEnabled(self.open_book_button.isEnabled())
        self._sync_book_actions()
        self.details_action.setEnabled(bool(self._highlighted_id()))
        self.details_button.setEnabled(self.details_action.isEnabled())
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

    def _load_library(self):
        self._start_action()
        try:
            self.controller.load_library(
                validate_session_token(self.session_token()),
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
                no_cover=not self.settings_dialog.applied.include_cover,
                replace_backups=replace_existing,
            )
            offline = {row.entry.id for row in self._checked_backups() if row.run_id and row.offline}
            self.controller.backup_selected(
                self.session_token()
                if not replace_existing and set(ids) <= offline
                else validate_session_token(self.session_token()),
                ids,
                self.download_root(),
                options,
                self.network_settings(),
            )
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
                    group = QTreeWidgetItem([label])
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
                    group.setData(0, _GROUP_KEY_ROLE, key)
                    self.table.addTopLevelItem(group)
                    group.setExpanded(self._group_expansion.get(key, True))
                    groups[key] = group
                    self._group_progress_widgets[key] = self._add_progress_cell(group, context)
                    self._group_members[key] = []
                item = QTreeWidgetItem([entry.title])
                item.setIcon(0, self.thumbnails.fallback)
                self._set_title_details(item, episode_details(entry.ordinal), entry.author)
                item.setFlags(
                    Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsUserCheckable
                )
                item.setData(0, Qt.ItemDataRole.UserRole, entry.id)
                item.setCheckState(
                    0, Qt.CheckState.Checked if entry.id in self._selected_ids else Qt.CheckState.Unchecked
                )
                groups[key].addChild(item)
                self._book_items[entry.id] = item
                self._group_members[key].append(entry.id)
                widgets, indicators = self._add_progress_cell(item, entry.title)
                self._step_widgets[entry.id] = widgets
                self._step_indicators[entry.id] = indicators
            for key, group in groups.items():
                label = ", ".join(sorted(filter(None, authors[key]), key=str.casefold))
                episode_label = episode_ranges(episodes[key])
                self._set_title_details(group, episode_details(episode_label, group=True), label)
                group.setToolTip(
                    0, group.toolTip(0) + "\nSelect all books in this season, including hidden books."
                )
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

    def _remember_expansion(self, item, expanded):
        if self._updating_table:
            return
        key = item.data(0, _GROUP_KEY_ROLE)
        if key is not None:
            self._group_expansion[tuple(key)] = expanded
            self.group_expansion_changed.emit()

    def saved_group_expansion(self):
        return [
            [series, season, expanded] for (series, season), expanded in sorted(self._group_expansion.items())
        ]

    def restore_group_expansion(self, records):
        saved = {}
        for record in records:
            if (
                isinstance(record, list)
                and len(record) == 3
                and isinstance(record[0], str)
                and isinstance(record[1], str)
                and isinstance(record[2], bool)
            ):
                saved[(record[0], record[1])] = record[2]
        # Preserve any groups the user toggled while preferences were loading.
        saved.update(self._group_expansion)
        self._group_expansion = saved
        with QSignalBlocker(self.table):
            for index in range(self.table.topLevelItemCount()):
                group = self.table.topLevelItem(index)
                if group is not None:
                    key = tuple(group.data(0, _GROUP_KEY_ROLE))
                    group.setExpanded(self._group_expansion.get(key, True))

    def _highlighted_id(self):
        item = self.table.currentItem()
        return item.data(0, Qt.ItemDataRole.UserRole) if item else None

    def _set_title_details(self, item, episodes, authors):
        item.setData(0, EPISODE_ROLE, episodes)
        item.setData(0, AUTHOR_ROLE, authors)
        lines = tuple(filter(None, (item.text(0), episodes, authors)))
        item.setData(0, Qt.ItemDataRole.AccessibleTextRole, ", ".join(lines))
        item.setToolTip(0, "\n".join(lines))

    def _render_covers(self, state):
        icons = self.thumbnails.update(self.download_root(), state.entries, state.cover_versions)
        for book_id, item in self._book_items.items():
            icon = icons.get(book_id, self.thumbnails.fallback)
            if item.icon(0).cacheKey() != icon.cacheKey():
                item.setIcon(0, icon)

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
        self.table.setItemWidget(item, 1, cell)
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

    def _render_details(self, panel=None, book_id=None):
        dialog = panel is not None
        panel = panel if dialog else self.details_panel
        state = self.controller.snapshot()
        book_id = book_id if dialog else self._highlighted_id()
        entry = next((e for e in state.entries if e.id == book_id), None)
        book = state.detail_book if state.detail_id == book_id else None
        cover = state.detail_cover if book else b""
        error = state.detail_error if state.detail_id == book_id else ""
        if dialog:
            cached = self.controller.cached_details(book_id)
            if cached is not None:
                self._dialog_cached = cached
            elif book is not None:
                self._dialog_cached = (book, cover, error)
            if self._dialog_cached is not None:
                book, cover, error = self._dialog_cached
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
        cache_key = "_dialog_rendered" if dialog else "_detail_rendered"
        if key == getattr(self, cache_key):
            return
        setattr(self, cache_key, key)
        if entry is None:
            panel.show_metadata(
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
                else "Set your session cookie in Backup Settings, then refresh the library to load details."
            )
        panel.show_metadata(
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

    def _toggle_book_check(self, item, column):
        if item.data(0, Qt.ItemDataRole.UserRole):
            item.setCheckState(
                0,
                Qt.CheckState.Unchecked
                if item.checkState(0) == Qt.CheckState.Checked
                else Qt.CheckState.Checked,
            )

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
            if self._token_valid
            else "Set your session cookie in Backup Settings, then choose Refresh Library."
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
        self.settings_dialog.set_authentication_status(
            state.authentication_failure, state.authentication_verified
        )
        self.cover_notice.setVisible(not self.settings_dialog.applied.include_cover)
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
            self.clear_cache_action,
        )
        self.settings_dialog.set_editable(not state.busy)
        for widget in mutable:
            widget.setEnabled(not state.busy)
        for widget in (self.table, self.search, self.select_visible, self.select_none):
            widget.setEnabled(True)
        self.selection_note.setText("Selection edits apply to the next action." if state.busy else "")
        self.selection_note.setVisible(state.busy)
        self.load_button.setEnabled(not state.busy and self._token_valid)
        if state.entries != self._last_entries:
            self._last_entries = state.entries
            self._selected_ids.intersection_update(entry.id for entry in state.entries)
            self._render_library()
        self._render_metrics(state)
        self._render_covers(state)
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
        if self._details_dialog is not None and self._details_dialog.isVisible():
            self._render_dialog_details()
        if allow_details:
            self._maybe_load_details()
            if not state.busy or state.phase in ("backing up", "resuming"):
                self.controller.prefetch_library(
                    self.session_token() if self._token_valid else "", self.network_settings()
                )
        self._update_file_actions()
