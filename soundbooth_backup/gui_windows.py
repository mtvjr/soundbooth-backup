"""Owned modeless utility windows for backup settings and activity."""

from dataclasses import dataclass, replace

from PySide6.QtCore import Signal
from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFormLayout,
    QPlainTextEdit,
    QVBoxLayout,
)


class UtilityWindow(QDialog):
    geometry_changed = Signal()

    def __init__(self, title, parent=None):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setModal(False)
        self.opened = False

    def present(self):
        self.opened = True
        self.show()
        self.raise_()
        self.activateWindow()

    def closeEvent(self, event):
        super().closeEvent(event)
        self.geometry_changed.emit()


@dataclass(frozen=True)
class BackupSettings:
    no_cover: bool = False
    interval: float = 2
    rate: float = 2


class BackupSettingsWindow(UtilityWindow):
    def __init__(self, parent=None):
        super().__init__("Backup settings", parent)
        self.applied = BackupSettings()
        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.no_cover = QCheckBox()
        self.no_cover.setAccessibleName("Skip cover art")
        self.no_cover.setToolTip("For the next backup only.")
        self.interval = QDoubleSpinBox()
        self.interval.setRange(0, 3600)
        self.interval.setDecimals(1)
        self.interval.setSuffix(" s")
        self.rate = QDoubleSpinBox()
        self.rate.setRange(0, 10000)
        self.rate.setDecimals(1)
        self.rate.setSuffix(" MiB/s")
        self.rate.setSpecialValueText("Unlimited")
        self.interval.setToolTip("Minimum time between requests. Zero means no additional delay.")
        form.addRow("Skip cover art", self.no_cover)
        form.addRow("Request interval", self.interval)
        form.addRow("Download limit", self.rate)
        layout.addLayout(form)
        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Apply | QDialogButtonBox.StandardButton.Cancel
        )
        self.buttons.button(QDialogButtonBox.StandardButton.Apply).clicked.connect(self.apply)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)
        self._restore_inputs()
        self.no_cover.toggled.connect(self._update_apply)
        self.interval.valueChanged.connect(self._update_apply)
        self.rate.valueChanged.connect(self._update_apply)
        self._editable = True
        self._update_apply()
        self.resize(390, 180)

    def _restore_inputs(self):
        self.no_cover.setChecked(self.applied.no_cover)
        self.interval.setValue(self.applied.interval)
        self.rate.setValue(self.applied.rate)

    def present(self):
        if not self.isVisible():
            self._restore_inputs()
        super().present()

    def apply(self):
        self.applied = BackupSettings(self.no_cover.isChecked(), self.interval.value(), self.rate.value())
        self._update_apply()

    def _update_apply(self):
        draft = BackupSettings(self.no_cover.isChecked(), self.interval.value(), self.rate.value())
        for button in (QDialogButtonBox.StandardButton.Apply, QDialogButtonBox.StandardButton.Cancel):
            self.buttons.button(button).setEnabled(self._editable and draft != self.applied)

    def reject(self):
        self._restore_inputs()
        super().reject()

    def set_editable(self, enabled):
        self._editable = enabled
        for widget in (self.no_cover, self.interval, self.rate):
            widget.setEnabled(enabled)
        self._update_apply()

    def consume_cover_choice(self):
        self.applied = replace(self.applied, no_cover=False)
        self.no_cover.setChecked(False)
        self._update_apply()


class ActivityWindow(UtilityWindow):
    def __init__(self, parent=None):
        super().__init__("Activity", parent)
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
