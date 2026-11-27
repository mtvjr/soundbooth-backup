"""Native progress presentation and the narrowly gated checkbox renderer."""

from __future__ import annotations


from PySide6.QtCore import (
    Qt,
    QRect,
    QSize,
    qVersion,
)
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPixmap, QPainter, QPalette
from PySide6.QtWidgets import (
    QApplication,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QStyleOptionButton,
    QStyle,
)

from .service import BookProgress
from .stages import Kind, STAGES, ProgressStatus


# FIXME(QTBUG-150017): Remove this delegate and its installation after upgrading
# PySide6-Essentials to a release containing the Qt 6.12.1 fix and passing the
# native Cocoa rendering test in tests/test_gui.py. The current PyPI pin is 6.12.0.
# Upstream: https://qt-project.atlassian.net/browse/QTBUG-150017
class MacCheckboxDelegate(QStyledItemDelegate):
    """Paint missing macOS indicators while preserving native tree interaction.

    Qt 6.12.0 reserves the correct item checkbox rect but does not paint it on
    the affected macOS style. Direct Cocoa painting in a delegate also loses
    its origin. Render the native checkbox at a local origin, then composite
    it into the item rect. Model roles, hit testing, and editing stay intact.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self._checkbox_pixmaps = {}

    def paint(self, painter, option, index):
        super().paint(painter, option, index)
        view = QStyleOptionViewItem(option)
        self.initStyleOption(view, index)
        self._paint_checkbox(painter, view)

    def _paint_checkbox(self, painter, view):
        widget = view.widget
        style = widget.style() if widget is not None else QApplication.style()
        if (
            style.objectName() != "macos"
            or qVersion() != "6.12.0"
            or not view.features & QStyleOptionViewItem.ViewItemFeature.HasCheckIndicator
        ):
            return
        checkbox = QStyleOptionButton()
        checkbox.rect = style.subElementRect(QStyle.SubElement.SE_ItemViewItemCheckIndicator, view, widget)
        checkbox.palette = view.palette
        checkbox.direction = view.direction
        checkbox.state = view.state & ~(
            QStyle.StateFlag.State_On
            | QStyle.StateFlag.State_Off
            | QStyle.StateFlag.State_NoChange
            | QStyle.StateFlag.State_HasFocus
        )
        checkbox.state |= {
            Qt.CheckState.Unchecked: QStyle.StateFlag.State_Off,
            Qt.CheckState.Checked: QStyle.StateFlag.State_On,
            Qt.CheckState.PartiallyChecked: QStyle.StateFlag.State_NoChange,
        }[view.checkState]
        rect = checkbox.rect
        ratio = painter.device().devicePixelRatioF()
        key = (
            view.palette.cacheKey(),
            checkbox.state.value,
            view.direction.value,
            rect.width(),
            rect.height(),
            ratio,
        )
        image = self._checkbox_pixmaps.get(key)
        if image is None:
            image = QPixmap(round(rect.width() * ratio), round(rect.height() * ratio))
            image.setDevicePixelRatio(ratio)
            image.fill(Qt.GlobalColor.transparent)
            checkbox.rect = QRect(0, 0, rect.width(), rect.height())
            local = QPainter(image)
            try:
                style.drawPrimitive(QStyle.PrimitiveElement.PE_IndicatorCheckBox, checkbox, local, None)
            finally:
                local.end()
            if len(self._checkbox_pixmaps) >= 64:
                self._checkbox_pixmaps.clear()
            self._checkbox_pixmaps[key] = image
        painter.drawPixmap(rect.topLeft(), image)


EPISODE_ROLE = Qt.ItemDataRole.UserRole + 1
AUTHOR_ROLE = Qt.ItemDataRole.UserRole + 2


class TitleDelegate(MacCheckboxDelegate):
    """Display a title and combined episode/author line with native tree interaction."""

    @staticmethod
    def _fonts(font):
        primary = QFont(font)
        primary.setBold(True)
        secondary = QFont(font)
        secondary.setBold(False)
        if secondary.pointSizeF() > 0:
            secondary.setPointSizeF(max(9, secondary.pointSizeF() - 1))
        return primary, secondary

    def sizeHint(self, option, index):
        view = QStyleOptionViewItem(option)
        self.initStyleOption(view, index)
        size = super().sizeHint(option, index)
        primary, secondary = self._fonts(view.font)
        height = QFontMetrics(primary).height() + QFontMetrics(secondary).height() + 16
        return QSize(size.width(), max(size.height(), height))

    def paint(self, painter, option, index):
        view = QStyleOptionViewItem(option)
        self.initStyleOption(view, index)
        widget = view.widget
        style = widget.style() if widget is not None else QApplication.style()
        cover_gap = round(QFontMetrics(view.font).horizontalAdvance("M") / 2) if not view.icon.isNull() else 0
        rect = style.subElementRect(QStyle.SubElement.SE_ItemViewItemText, view, widget).adjusted(
            4 + cover_gap, 0, -8, 0
        )
        title = view.text
        view.text = ""
        painter.save()
        try:
            # Native decoration painting also needs the cell boundary when the
            # branch, checkbox, and cover cannot all fit in a narrow section.
            painter.setClipRect(option.rect, Qt.ClipOperation.IntersectClip)
            style.drawControl(QStyle.ControlElement.CE_ItemViewItem, view, painter, widget)
            self._paint_checkbox(painter, view)
            selected = bool(view.state & QStyle.StateFlag.State_Selected)
            foreground = view.palette.color(
                QPalette.ColorRole.HighlightedText if selected else QPalette.ColorRole.Text
            )
            base = view.palette.color(QPalette.ColorRole.Base)
            secondary = (
                foreground
                if selected
                else QColor(
                    *(
                        round(getattr(foreground, channel)() * 0.62 + getattr(base, channel)() * 0.38)
                        for channel in ("red", "green", "blue")
                    )
                )
            )
            primary_font, secondary_font = self._fonts(view.font)
            primary_height = QFontMetrics(primary_font).height()
            secondary_height = QFontMetrics(secondary_font).height()
            top = rect.y() + (rect.height() - primary_height - secondary_height) // 2
            details = " · ".join(filter(None, (index.data(EPISODE_ROLE), index.data(AUTHOR_ROLE))))
            for text, font, color, height in (
                (title, primary_font, foreground, primary_height),
                (details, secondary_font, secondary, secondary_height),
            ):
                painter.setFont(font)
                painter.setPen(color)
                painter.drawText(
                    QRect(rect.x(), top, rect.width(), height),
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                    painter.fontMetrics().elidedText(text, Qt.TextElideMode.ElideRight, max(0, rect.width())),
                )
                top += height
        finally:
            painter.restore()


def progress_indicator(row: BookProgress) -> tuple[QStyle.StandardPixmap, str]:
    """Show the most advanced active stage while the tooltip retains all work."""
    terminal = {
        "downloaded": (QStyle.StandardPixmap.SP_DialogApplyButton, "Backed up"),
        "unfinished": (QStyle.StandardPixmap.SP_MediaPause, "Unfinished"),
        "published": (QStyle.StandardPixmap.SP_DialogApplyButton, "Completed"),
        "reused": (QStyle.StandardPixmap.SP_MessageBoxInformation, "Reused"),
        "failed": (QStyle.StandardPixmap.SP_MessageBoxCritical, "Failed"),
        "cancelled": (QStyle.StandardPixmap.SP_DialogCancelButton, "Cancelled"),
    }
    if row.status in terminal:
        return terminal[row.status]
    icons = {
        "cleanup": QStyle.StandardPixmap.SP_TrashIcon,
        "save": QStyle.StandardPixmap.SP_DialogSaveButton,
        "check": QStyle.StandardPixmap.SP_DialogApplyButton,
        "audio": QStyle.StandardPixmap.SP_MediaVolume,
        "download": QStyle.StandardPixmap.SP_ArrowDown,
        "metadata": QStyle.StandardPixmap.SP_FileDialogInfoView,
    }
    active = [STAGES[kind] for kind in Kind if kind.value in row.active_steps]
    if active:
        stage = min(active, key=lambda item: item.display_priority)
        return icons[stage.icon], stage.label
    return QStyle.StandardPixmap.SP_MediaPause, "Queued"


def group_progress(rows: list[tuple[str, BookProgress]]) -> BookProgress | None:
    """Summarize all participating books, including collapsed/filtered children."""
    if not rows:
        return None
    values = [row for _, row in rows]
    status: ProgressStatus
    if any(row.status == "failed" for row in values):
        status = "failed"
    elif all(row.status in ("published", "reused", "downloaded") for row in values):
        status = (
            "downloaded"
            if all(row.status == "downloaded" for row in values)
            else "reused"
            if all(row.status == "reused" for row in values)
            else "published"
        )
    elif any(row.status == "running" for row in values):
        status = "running"
    elif any(row.status == "cancelled" for row in values):
        status = "cancelled"
    elif any(row.status == "unfinished" for row in values):
        status = "unfinished"
    else:
        status = "queued"
    total = (
        sum(row.total_steps or 0 for row in values)
        if all(row.total_steps is not None for row in values)
        else None
    )
    activity = "\n".join(
        f"{title}: {row.activity}" for title, row in sorted(rows, key=lambda item: item[1].status != "failed")
    )
    active = tuple(sorted({step for row in values if row.status == "running" for step in row.active_steps}))
    return BookProgress("season", sum(row.completed_steps for row in values), total, status, activity, active)
