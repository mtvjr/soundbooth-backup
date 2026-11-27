"""Owned modeless utility windows for settings, connection help, and logs."""

from dataclasses import dataclass, field, replace
from pathlib import Path
import os
import hashlib

from PySide6.QtCore import Signal, Qt, QUrl
from PySide6.QtGui import QTextCursor, QPalette, QColor, QDesktopServices
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFormLayout,
    QLineEdit,
    QFileDialog,
    QPushButton,
    QGroupBox,
    QLabel,
    QPlainTextEdit,
    QScrollArea,
    QSizePolicy,
    QWidget,
    QLayout,
    QVBoxLayout,
)


from .session import validate_session_token
from .errors import BackupError


class UtilityWindow(QDialog):
    geometry_changed = Signal()

    def __init__(self, title, parent=None):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setModal(False)
        self.setAttribute(Qt.WidgetAttribute.WA_WindowPropagation)
        self.opened = False

    def present(self):
        self.opened = True
        available = self.screen().availableGeometry()
        self.resize(
            min(self.width(), max(1, available.width() - 40)),
            min(self.height(), max(1, available.height() - 60)),
        )
        self.show()
        self.raise_()
        self.activateWindow()

    def closeEvent(self, event):
        super().closeEvent(event)
        self.geometry_changed.emit()


class ConnectionSetupWindow(UtilityWindow):
    open_settings_requested = Signal()

    def __init__(self, parent=None):
        super().__init__("Connection Setup", parent)
        layout = QVBoxLayout(self)
        self.scroll_area = QScrollArea()
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        content = QWidget()
        instructions_layout = QVBoxLayout(content)
        instructions_layout.setContentsMargins(20, 20, 20, 20)
        instructions_layout.setSpacing(16)
        instructions_layout.setSizeConstraint(QLayout.SizeConstraint.SetMinAndMaxSize)
        steps = (
            "1. Sign in to Soundbooth in your browser.",
            "2. Open your browser’s developer tools. Find Cookies under Application or Storage.",
            "3. Select https://soundbooth.app. Copy only the Value of the cookie named __Secure-authjs.session-token.",
            "4. Open Backup Settings. Paste the cookie into Session cookie, choose your backup folder, and click Apply.",
            "5. Close Settings and choose Refresh Library in the main window.",
            "This cookie grants access to your account. Keep it private. The app stores it in your OS credential store.",
        )
        self.instructions = []
        for index, text in enumerate(steps):
            label = QLabel(text)
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setWordWrap(True)
            label.setTextInteractionFlags(
                Qt.TextInteractionFlag.TextSelectableByMouse | Qt.TextInteractionFlag.TextSelectableByKeyboard
            )
            label.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
            instructions_layout.addWidget(label)
            self.instructions.append(label)
            if index == 0:
                self.website_button = QPushButton("Open Soundbooth in browser")
                self.website_button.clicked.connect(
                    lambda: QDesktopServices.openUrl(QUrl("https://soundbooth.app"))
                )
                instructions_layout.addWidget(self.website_button, alignment=Qt.AlignmentFlag.AlignLeft)
        instructions_layout.addStretch()
        self.scroll_area.setWidget(content)
        layout.addWidget(self.scroll_area, 1)
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        self.settings_button = self.buttons.addButton(
            "Open Backup Settings…", QDialogButtonBox.ButtonRole.ActionRole
        )
        self.settings_button.clicked.connect(self.open_settings_requested.emit)
        self.buttons.rejected.connect(self.close)
        layout.addWidget(self.buttons)
        self.resize(640, 500)


@dataclass(frozen=True)
class BackupSettings:
    root: Path
    token: str = field(default="", repr=False)
    include_cover: bool = True
    interval: float = 1
    rate: float = 2


class BackupSettingsWindow(UtilityWindow):
    applied_changed = Signal(object, object)
    setup_requested = Signal()

    def __init__(self, root: Path, commit, parent=None):
        super().__init__("Backup Settings", parent)
        self.applied = BackupSettings(root=root)
        self._commit = commit
        self._editable = True
        self._authentication_failure = None
        self._authentication_verified = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(16)
        self.scroll_area = QScrollArea()
        self.scroll_area.setWidgetResizable(True)
        body = QWidget()
        body_layout = QVBoxLayout(body)
        self.scroll_area.setWidget(body)
        layout.addWidget(self.scroll_area, 1)
        library = QGroupBox("Library")
        form = QFormLayout(library)
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        self.token = QLineEdit()
        self.token.setEchoMode(QLineEdit.EchoMode.Password)
        self.token.setPlaceholderText("Paste session cookie")
        self.token.setAccessibleName("Session cookie")
        self.token.setToolTip("Insert the value of __Secure-authjs.session-token from soundbooth.app.")
        self.token_status = QLabel()
        self.token_status.setTextFormat(Qt.TextFormat.PlainText)
        self.token_status.setWordWrap(True)
        self.token_error = self._error_label()
        self.root_edit = QLineEdit(str(root))
        self.root_edit.setAccessibleName("Backup folder")
        self.root_edit.setToolTip("Choose where completed audiobooks are saved.")
        self.pick_root = QPushButton("Choose…")
        self.pick_root.clicked.connect(self._pick_root)
        self.root_error = self._error_label()
        form.addRow("Session cookie", self.token)
        form.addRow("", self.token_status)
        form.addRow("", self.token_error)
        self.guide_button = QPushButton("How to connect…")
        self.guide_button.clicked.connect(self.setup_requested.emit)
        form.addRow(self.guide_button)
        form.addRow("Backup folder", self.root_edit)
        form.addRow(self.pick_root)
        form.addRow("", self.root_error)
        body_layout.addWidget(library)
        options = QGroupBox("Backup options")
        options_form = QFormLayout(options)
        options_form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        options_form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.FieldsStayAtSizeHint)
        self.include_cover = QCheckBox()
        self.include_cover.setAccessibleName("Include cover art")
        self.include_cover.setToolTip("Include cover art in new backups.")
        self.interval = QDoubleSpinBox()
        self.interval.setRange(0, 3600)
        self.interval.setDecimals(1)
        self.interval.setSuffix(" s")
        self.interval.setToolTip("Minimum time between requests. Zero means no additional delay.")
        self.rate = QDoubleSpinBox()
        self.rate.setRange(0, 10000)
        self.rate.setDecimals(1)
        self.rate.setSuffix(" MiB/s")
        self.rate.setSpecialValueText("Unlimited")
        width = max(self.interval.sizeHint().width(), self.rate.sizeHint().width())
        self.interval.setMinimumWidth(width)
        self.rate.setMinimumWidth(width)
        options_form.addRow("Include cover art", self.include_cover)
        options_form.addRow("Request interval", self.interval)
        options_form.addRow("Download limit", self.rate)
        body_layout.addWidget(options)
        body_layout.addStretch()
        self.save_error = self._error_label()
        layout.addWidget(self.save_error)
        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Apply | QDialogButtonBox.StandardButton.Cancel
        )
        self.buttons.button(QDialogButtonBox.StandardButton.Apply).clicked.connect(self.apply)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)
        self._restore_inputs()
        for control in (self.token, self.root_edit):
            control.textChanged.connect(self._update_apply)
        self.token.textChanged.connect(self._validate_token)
        self.root_edit.textChanged.connect(lambda: self.root_error.clear())
        self.include_cover.toggled.connect(self._update_apply)
        self.interval.valueChanged.connect(self._update_apply)
        self.rate.valueChanged.connect(self._update_apply)
        self._update_apply()
        self._validate_token()
        self.resize(600, 520)

    @staticmethod
    def _error_label():
        label = QLabel()
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setWordWrap(True)
        palette = label.palette()
        dark = palette.color(QPalette.ColorRole.Window).lightness() < 128
        palette.setColor(QPalette.ColorRole.WindowText, QColor("#ff8078" if dark else "#b42318"))
        label.setPalette(palette)
        return label

    def _pick_root(self):
        path = QFileDialog.getExistingDirectory(self, "Choose backup folder", self.root_edit.text())
        if path:
            self.root_edit.setText(path)

    def _restore_inputs(self):
        self.token.setText(self.applied.token)
        self.root_edit.setText(str(self.applied.root))
        self.include_cover.setChecked(self.applied.include_cover)
        self.interval.setValue(self.applied.interval)
        self.rate.setValue(self.applied.rate)

    def restore_preferences(self, root, token, include_cover):
        """Adopt restored values without overwriting a draft already being edited."""
        token_dirty = self.token.text() != self.applied.token
        root_dirty = self.root_edit.text() != str(self.applied.root)
        cover_dirty = self.include_cover.isChecked() != self.applied.include_cover
        self.applied = replace(self.applied, root=root, token=token, include_cover=include_cover)
        if not token_dirty:
            self.token.setText(token)
        if not root_dirty:
            self.root_edit.setText(str(root))
        if not cover_dirty:
            self.include_cover.setChecked(include_cover)
        self._update_apply()

    def apply(self):
        if not self._editable:
            return
        self.token_error.clear()
        self.root_error.clear()
        text = self.token.text().strip()
        try:
            token = validate_session_token(text) if text else ""
        except ValueError:
            self._validate_token()
            self.token.setFocus()
            return
        try:
            path = self.root_edit.text().strip()
            if not path:
                raise ValueError("Choose a backup folder.")
            root = Path(path).expanduser().absolute()
            ancestor = root
            while not ancestor.exists() and ancestor.parent != ancestor:
                ancestor = ancestor.parent
            if not ancestor.is_dir():
                raise ValueError("Choose a folder, not a file.")
            if not os.access(ancestor, os.W_OK | os.X_OK):
                raise ValueError("This folder is not writable. Choose another folder.")
            draft = BackupSettings(
                root, token, self.include_cover.isChecked(), self.interval.value(), self.rate.value()
            )
            self._commit(draft)
        except (BackupError, ValueError, OSError) as error:
            self.root_error.setText(str(error))
            return
        previous = self.applied
        self.applied = draft
        self._restore_inputs()
        self._update_apply()
        self.applied_changed.emit(previous, draft)

    def _update_apply(self):
        changed = (
            self.token.text() != self.applied.token
            or self.root_edit.text() != str(self.applied.root)
            or self.include_cover.isChecked() != self.applied.include_cover
            or self.interval.value() != self.applied.interval
            or self.rate.value() != self.applied.rate
        )
        for button in (QDialogButtonBox.StandardButton.Apply, QDialogButtonBox.StandardButton.Cancel):
            self.buttons.button(button).setEnabled(self._editable and changed)

    def _validate_token(self):
        try:
            validate_session_token(self.token.text())
            valid, message = True, "Apply, then Refresh Library to check access."
        except ValueError as error:
            valid, message = False, str(error)
        fingerprint = hashlib.sha256(self.token.text().strip().encode()).hexdigest()
        rejected = self._authentication_failure == fingerprint
        verified = valid and not rejected and self._authentication_verified == fingerprint
        if rejected:
            valid, message = False, "Session expired or rejected. Copy a new cookie."
        palette = self.palette()
        dark = palette.color(QPalette.ColorRole.Window).lightness() < 128
        if not self.token.text().strip():
            text = message = "Paste your session cookie to connect."
            color = palette.color(QPalette.ColorGroup.Disabled, QPalette.ColorRole.WindowText)
        elif verified:
            text = "Cookie verified."
            message = "Verified by a successful library refresh in this app session."
            color = QColor("#70d68c" if dark else "#237a3b")
        elif valid:
            text = "Cookie format looks valid."
            color = palette.color(QPalette.ColorGroup.Disabled, QPalette.ColorRole.WindowText)
        else:
            text = message if rejected else f"Invalid cookie: {message}"
            color = QColor("#ff8078" if dark else "#b42318")
        self.token_status.setText(text)
        palette.setColor(QPalette.ColorRole.WindowText, color)
        self.token_status.setPalette(palette)
        self.token_status.setToolTip(message)
        self.token_status.setAccessibleName(text)
        self.token_status.setAccessibleDescription(message)
        if self.token_error.text():
            self.token_error.clear()

    def set_authentication_status(self, failure, verified):
        if (failure, verified) != (self._authentication_failure, self._authentication_verified):
            self._authentication_failure = failure
            self._authentication_verified = verified
            self._validate_token()

    def reject(self):
        self._restore_inputs()
        self._update_apply()
        super().reject()

    def closeEvent(self, event):
        self._restore_inputs()
        self._update_apply()
        super().closeEvent(event)

    def set_editable(self, enabled):
        self._editable = enabled
        for widget in (
            self.token,
            self.root_edit,
            self.pick_root,
            self.include_cover,
            self.interval,
            self.rate,
        ):
            widget.setEnabled(enabled)
        self._update_apply()


class ActivityWindow(UtilityWindow):
    def __init__(self, parent=None):
        super().__init__("Logs", parent)
        layout = QVBoxLayout(self)
        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(500)
        self.log_view.setAccessibleName("Recent task log")
        layout.addWidget(self.log_view)
        self.resize(760, 420)
        self._entries = ()

    def set_entries(self, entries):
        entries = tuple(entries[-500:])
        if entries == self._entries:
            return
        bar = self.log_view.verticalScrollBar()
        position = bar.value()
        selection = self.log_view.textCursor()
        follow = position >= bar.maximum() - 1 and not selection.hasSelection()
        overlap = next(
            (
                n
                for n in range(min(len(entries), len(self._entries)), 0, -1)
                if self._entries[-n:] == entries[:n]
            ),
            0,
        )
        added = entries[overlap:]
        if overlap and len(entries) == min(500, len(self._entries) + len(added)):
            cursor = QTextCursor(self.log_view.document())
            cursor.movePosition(QTextCursor.MoveOperation.End)
            if added:
                cursor.insertText("\n" + "\n".join(added))
        else:
            self.log_view.setPlainText("\n".join(entries))
        self.log_view.setTextCursor(selection)
        bar.setValue(bar.maximum() if follow else position)
        self._entries = entries
