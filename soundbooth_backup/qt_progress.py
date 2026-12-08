"""Native title and progress presentation."""

from __future__ import annotations


from PySide6.QtCore import (
    Qt,
    QRect,
    QSize,
)
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPalette
from PySide6.QtWidgets import (
    QApplication,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QStyle,
)

from .service import BookProgress
from .stages import Kind, STAGES, ProgressStatus


EPISODE_ROLE = Qt.ItemDataRole.UserRole + 1
AUTHOR_ROLE = Qt.ItemDataRole.UserRole + 2


class TitleDelegate(QStyledItemDelegate):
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
