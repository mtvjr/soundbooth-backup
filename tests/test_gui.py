"""Optional offscreen Qt widget regressions; no desktop/account interaction."""

from dataclasses import replace
import importlib.util
import json
import os
from pathlib import Path
import unittest
import tempfile
import time
from unittest.mock import patch

from soundbooth_backup.desktop import DesktopState
from soundbooth_backup.inventory import LocalBackup
from soundbooth_backup.models import Book, Chapter, LibraryEntry
from soundbooth_backup.service import BookProgress
from soundbooth_backup.preferences import PreferenceWarnings
from tests.test_session import token_fixture

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
QT_AVAILABLE = importlib.util.find_spec("PySide6") is not None
if QT_AVAILABLE:
    from PySide6.QtCore import Qt, QCoreApplication, QEvent, QPoint
    from PySide6.QtWidgets import QApplication, QLineEdit
    from soundbooth_backup.gui import MainWindow


class FakeController:
    root = Path("/tmp/gui-fixture").absolute()

    def __init__(self):
        self.state = DesktopState(
            busy=False,
            phase="idle",
            message="Ready",
            entries=(
                LibraryEntry(
                    id="a", title="Alpha", author="Author", series="Series", season="Season 1", ordinal="1"
                ),
                LibraryEntry(
                    id="b", title="Beta", author="Author", series="Series", season="Season 1", ordinal="2"
                ),
            ),
            outputs=(),
            logs=(),
            error=None,
        )
        self.calls = []
        self.closed = False
        self.prioritized = ""
        self.prefetches = []

    def snapshot(self):
        return self.state

    def load_library(self, *args):
        self.calls.append(("library", args))

    def backup_selected(self, *args):
        self.calls.append(("backup", args))

    def load_details(self, *args):
        self.calls.append(("details", args))

    def show_cached_details(self, book_id):
        self.calls.append(("cached details", (book_id,)))
        return False

    def cached_details(self, book_id):
        if self.state.detail_id == book_id and self.state.detail_book is not None:
            return self.state.detail_book, self.state.detail_cover, self.state.detail_error
        return None

    def prioritize_details(self, book_id):
        if self.state.busy:
            self.calls.append(("cached details", (book_id,)))
        elif book_id != self.prioritized:
            self.calls.append(("details", ("", book_id)))
        self.prioritized = book_id

    def prefetch_library(self, *args):
        self.prefetches.append(args)

    def change_root(self, root):
        self.root = root

    def refresh_local(self, *args):
        self.calls.append(("local", args))

    def verify_selected(self, *args):
        self.calls.append(("verify", args))

    def clear_cache(self, *args):
        self.calls.append(("clear cache", args))

    def delete_selected(self, *args):
        self.calls.append(("delete", args))

    def cancel(self):
        self.calls.append(("cancel", ()))

    def close(self):
        self.closed = True

    def shutdown(self):
        self.closed = True


@unittest.skipUnless(QT_AVAILABLE, "Install the optional gui extra to run Qt tests")
class GuiTests(unittest.TestCase):
    def settle_layout(self):
        for _ in range(5):
            self.app.processEvents()

    def test_adaptive_layout_preserves_tree_checks_rows_and_wide_sizes(self):
        from PySide6.QtWidgets import QStyleOptionViewItem

        self.window.show()
        pane = self.window.library
        pane.table.setFocus()
        self.settle_layout()
        pane.table.setColumnWidth(1, 230)
        pane.library_splitter.setSizes([800, 330])
        pane.library_splitter.splitterMoved.emit(800, 1)
        wide_sizes = pane.library_splitter.sizes()
        item = pane._book_items["a"]
        pane.table.setCurrentItem(item)
        item.setCheckState(0, Qt.CheckState.Checked)
        pane.search.setText("Alpha")
        tree = pane.table
        self.controller.calls.clear()
        self.controller.state = replace(
            self.controller.state,
            busy=True,
            phase="backing up",
            book_progress=(BookProgress("a", 3, 8, "running", "Downloading", ("download",)),),
        )
        self.window._poll()
        self.window.resize(640, 520)
        self.settle_layout()
        self.assertTrue(pane.compact)
        self.assertFalse(pane.sidebar.isVisible())
        self.assertTrue(pane.details_button.isVisible())
        self.assertTrue(tree.isColumnHidden(2))
        self.assertTrue(tree.isColumnHidden(3))
        self.assertIs(tree.currentItem(), item)
        self.assertEqual(item.checkState(0), Qt.CheckState.Checked)
        self.assertEqual(pane.search.text(), "Alpha")
        self.assertEqual(pane.saved_column_widths()[1], 230)
        self.assertEqual(pane.saved_splitter_sizes(), wide_sizes)
        row_height = tree.visualItemRect(item).height()
        cell = tree.itemWidget(item, 1)
        self.assertGreaterEqual(row_height, cell.minimumSizeHint().height())
        self.assertTrue(pane._step_widgets["a"][0].isVisible())
        option = QStyleOptionViewItem()
        option.initFrom(tree)
        index = tree.indexFromItem(item)
        self.assertGreaterEqual(row_height, tree.itemDelegateForColumn(0).sizeHint(option, index).height())
        self.assertTrue(self.window.cancel_button.isVisible())
        self.assertLessEqual(
            self.window.cancel_button.mapTo(self.window, self.window.cancel_button.rect().bottomRight()).y(),
            self.window.height(),
        )
        self.window.resize(1400, 760)
        self.settle_layout()
        self.assertFalse(pane.compact)
        self.assertIs(pane.table, tree)
        self.assertEqual(tree.columnWidth(1), 230)
        self.assertFalse(tree.isColumnHidden(2))
        self.assertTrue(pane.sidebar.isVisible())
        self.assertIs(tree.currentItem(), item)
        self.assertFalse(any(call[0] == "library" for call in self.controller.calls))

    def test_metrics_hide_before_inline_details_and_restore_without_losing_widths(self):
        pane = self.window.library
        self.window.show()
        pane.search.setFocus()
        self.settle_layout()
        pane.table.setColumnWidth(2, 115)
        pane.table.setColumnWidth(3, 125)
        # Intermediate width fits the inspector once the secondary columns are removed.
        margin = self.window.width() - pane.width()
        full = pane.wide_requirement()
        reduced = pane.wide_requirement(False)
        self.window.resize((full + reduced) // 2 + margin, 740)
        self.settle_layout()
        self.assertTrue(pane.metrics_hidden)
        self.assertFalse(pane.compact)
        self.assertTrue(pane.sidebar.isVisible())
        self.assertTrue(pane.table.isColumnHidden(2))
        self.assertTrue(pane.table.isColumnHidden(3))
        self.assertEqual(pane.saved_column_widths()[2:], [115, 125])
        self.window.resize(reduced - 50 + margin, 640)
        self.settle_layout()
        self.assertTrue(pane.compact)
        self.assertFalse(pane.sidebar.isVisible())
        self.assertEqual(pane.saved_column_widths()[2:], [115, 125])
        self.window.resize(full + 100 + margin, 740)
        self.settle_layout()
        self.assertFalse(pane.metrics_hidden)
        self.assertFalse(pane.compact)
        self.assertTrue(pane.sidebar.isVisible())
        self.assertEqual([pane.table.columnWidth(i) for i in (2, 3)], [115, 125])

    def test_resizing_columns_recalculates_layout_without_window_resize(self):
        pane = self.window.library
        self.window.show()
        self.settle_layout()
        original_width = self.window.width()
        pane.table.setColumnWidth(2, 600)
        pane.table.setColumnWidth(3, 600)
        self.settle_layout()
        self.assertEqual(self.window.width(), original_width)
        self.assertTrue(pane.metrics_hidden)
        self.assertFalse(pane.compact)
        self.assertEqual(pane.saved_column_widths()[2:], [600, 600])
        pane.table.setColumnWidth(1, 1000)
        self.settle_layout()
        self.assertTrue(pane.compact)
        self.assertEqual(pane.saved_column_widths()[1], 1000)
        pane.restore_column_widths([420, 180, 100, 100])
        self.settle_layout()
        self.assertFalse(pane.compact)
        self.assertFalse(pane.metrics_hidden)

    def test_compact_progress_width_keeps_user_adjustment_across_modes(self):
        pane = self.window.library
        self.window.show()
        self.settle_layout()
        wide_width = pane.table.columnWidth(1)
        self.window.resize(640, 640)
        self.settle_layout()
        pane.table.setColumnWidth(1, 125)
        self.settle_layout()
        self.assertEqual(pane.table.columnWidth(1), 125)
        self.window.resize(700, 640)
        self.settle_layout()
        self.assertEqual(pane.table.columnWidth(1), 125)
        self.window.resize(1400, 760)
        self.settle_layout()
        self.assertEqual(pane.table.columnWidth(1), wide_width)
        self.window.resize(640, 640)
        self.settle_layout()
        self.assertEqual(pane.table.columnWidth(1), 125)

    def test_large_text_wraps_compact_toolbar_and_backup_actions(self):
        from PySide6.QtGui import QFont

        pane = self.window.library
        self.window.show()
        self.window.resize(640, 640)
        self.settle_layout()
        font = QFont(self.window.font())
        font.setPointSize(16)
        self.window.setFont(font)
        pane.load_button.setText("Refresh library purchases")
        pane.verify_button.setText("Verify backups")
        self.window.resize(440, 640)
        self.settle_layout()
        self.assertEqual(self.window.width(), self.window.minimumSizeHint().width())
        for first, second in (
            (pane.load_button, pane.select_visible),
            (pane.delete_button, pane.backup_button),
        ):
            first_bottom = first.mapTo(pane, first.rect().bottomLeft()).y()
            second_top = second.mapTo(pane, second.rect().topLeft()).y()
            self.assertGreater(second_top, first_bottom)

    def test_idle_progress_hides_but_active_and_finished_summaries_remain(self):
        self.window.show()
        self.window._poll()
        self.assertFalse(self.window.progress.isVisible())
        self.assertFalse(self.window.progress_label.isVisible())
        self.assertFalse(self.window.cancel_button.isVisible())
        self.controller.state = replace(self.controller.state, busy=True, phase="loading library")
        self.window._poll()
        self.assertTrue(self.window.progress.isVisible())
        self.assertTrue(self.window.progress_label.isVisible())
        self.assertTrue(self.window.cancel_button.isVisible())
        self.controller.state = replace(
            self.controller.state,
            busy=False,
            phase="cancelled",
            book_progress=(BookProgress("a", 3, 8, "cancelled", "Cancelled", ("download",)),),
        )
        self.window._poll()
        self.assertTrue(self.window.progress_label.isVisible())
        self.assertIn("Cancelled", self.window.progress_label.text())
        self.assertFalse(self.window.cancel_button.isVisible())

    def test_compact_minimum_width_reserves_title_space_even_when_progress_grows(self):
        pane = self.window.library
        self.window.show()
        self.window.resize(300, 700)
        self.settle_layout()
        self.assertGreater(self.window.width(), 300)
        title_width = pane.table.columnWidth(0)
        self.assertGreater(title_width, 180)
        pane.table.setColumnWidth(1, 1000)
        self.settle_layout()
        self.assertGreater(pane.table.columnWidth(0), 180)
        self.assertLess(pane.table.columnWidth(1), 1000)

    def test_title_delegate_clips_native_decorations_to_cell(self):
        from PySide6.QtCore import QRect
        from PySide6.QtGui import QIcon, QImage, QPainter, QPixmap
        from PySide6.QtWidgets import QStyleOptionViewItem

        pane = self.window.library
        item = pane._book_items["a"]
        cover = QPixmap(36, 36)
        cover.fill(Qt.GlobalColor.red)
        item.setIcon(0, QIcon(cover))
        option = QStyleOptionViewItem()
        option.initFrom(pane.table)
        option.widget = pane.table
        option.rect = QRect(0, 0, 20, 80)
        canvas = QImage(120, 80, QImage.Format.Format_ARGB32)
        canvas.fill(Qt.GlobalColor.transparent)
        painter = QPainter(canvas)
        try:
            pane.table.itemDelegateForColumn(0).paint(painter, option, pane.table.indexFromItem(item))
        finally:
            painter.end()
        self.assertTrue(
            all(
                canvas.pixelColor(x, y).alpha() == 0
                for x in range(20, canvas.width())
                for y in range(canvas.height())
            )
        )

    def test_compact_book_actions_split_only_when_both_buttons_cannot_fit(self):
        from PySide6.QtCore import QUrl
        from PySide6.QtWidgets import QToolButton

        pane = self.window.library
        self.controller.state = replace(
            self.controller.state,
            local_backups=(
                LocalBackup(self.controller.state.entries[0], audiobook=Path("/synthetic/alpha.m4b")),
            ),
        )
        self.window._poll()
        pane.table.setCurrentItem(pane._book_items["a"])
        self.window.show()
        pane.search.setFocus()
        self.window.resize(640, 640)
        self.settle_layout()
        self.assertTrue(pane.compact_open_button.isVisible())
        self.assertTrue(pane.compact_open_button.isEnabled())
        for button in (pane.compact_open_button, pane.details_button):
            self.assertGreaterEqual(button.width(), button.sizeHint().width())
            self.assertLessEqual(button.geometry().right(), pane.details_controls.width())
        self.assertEqual(pane.compact_open_button.y(), pane.details_button.y())
        self.assertLess(pane.details_button.x(), pane.compact_open_button.x())
        with patch("soundbooth_backup.gui_library.QDesktopServices.openUrl") as opened:
            pane.compact_open_button.click()
            opened.assert_called_once_with(QUrl.fromLocalFile("/synthetic/alpha.m4b"))
        pane.table.setCurrentItem(pane._book_items["b"])
        self.assertFalse(pane.compact_open_button.isEnabled())
        self.window.resize(320, 640)
        self.settle_layout()
        self.assertEqual(self.window.width(), self.window.minimumSizeHint().width())
        pane.selection_count.setMinimumWidth(240)
        self.settle_layout()
        self.assertFalse(pane.compact_open_button.isVisible())
        self.assertTrue(pane.details_button.isVisible())
        self.assertEqual(pane.details_button.popupMode(), QToolButton.ToolButtonPopupMode.MenuButtonPopup)
        self.assertEqual(pane.details_button.menu().actions(), [pane.compact_open_action])
        self.assertFalse(pane.compact_open_action.isEnabled())
        pane.details_button.click()
        self.assertTrue(pane._details_dialog.isVisible())
        pane._details_dialog.reject()
        pane.table.setCurrentItem(pane._book_items["a"])
        with patch("soundbooth_backup.gui_library.QDesktopServices.openUrl") as opened:
            pane.details_button.menu().actions()[0].trigger()
            opened.assert_called_once_with(QUrl.fromLocalFile("/synthetic/alpha.m4b"))
        pane.selection_count.setMinimumWidth(0)
        self.window.resize(640, 640)
        self.settle_layout()
        self.assertTrue(pane.compact_open_button.isVisible())
        self.assertIsNone(pane.details_button.menu())
        self.window.resize(1400, 760)
        self.settle_layout()
        self.assertFalse(pane.compact_open_button.isVisible())
        self.assertTrue(pane.open_book_button.isVisible())

    def test_book_action_labels_keep_qt_size_hint_across_widths_and_fonts(self):
        from PySide6.QtGui import QFont

        pane = self.window.library
        self.window.show()
        pane.search.setFocus()
        for points in (13, 16):
            font = QFont(self.window.font())
            font.setPointSize(points)
            self.window.setFont(font)
            for width in range(420, 841, 20):
                self.window.resize(width, 720)
                self.settle_layout()
                for button in (pane.details_button, pane.compact_open_button):
                    if button.isVisible():
                        self.assertGreaterEqual(
                            button.width(), button.sizeHint().width(), (points, width, button.text())
                        )
                        self.assertGreaterEqual(button.x(), 0)
                        self.assertLessEqual(
                            button.geometry().right(),
                            pane.details_controls.width(),
                            (points, width, button.text()),
                        )

    def test_book_actions_collapse_when_grid_allocation_changes_without_window_resize(self):
        from PySide6.QtWidgets import QToolButton

        pane = self.window.library
        self.window.show()
        pane.search.setFocus()
        self.window.resize(640, 640)
        self.settle_layout()
        self.assertTrue(pane.compact_open_button.isVisible())
        original_width = self.window.width()
        # Simulate native style metrics or another control taking more grid space.
        pane.selection_count.setMinimumWidth(450)
        self.settle_layout()
        self.assertEqual(self.window.width(), original_width)
        self.assertFalse(pane.compact_open_button.isVisible())
        self.assertEqual(pane.details_button.popupMode(), QToolButton.ToolButtonPopupMode.MenuButtonPopup)
        self.assertLessEqual(pane.details_button.geometry().right(), pane.details_controls.width())
        pane.selection_count.setMinimumWidth(0)
        self.settle_layout()
        self.assertTrue(pane.compact_open_button.isVisible())

    def test_compact_details_remain_pinned_and_open_the_displayed_book(self):
        from PySide6.QtCore import QUrl
        from PySide6.QtTest import QTest

        pane = self.window.library
        book = Book(
            id="a",
            title="Synthetic Alpha",
            chapters=(Chapter(id="synthetic-chapter", title="Start", duration_seconds=60),),
        )
        self.controller.state = replace(
            self.controller.state,
            detail_id="a",
            detail_book=book,
            local_backups=(
                LocalBackup(self.controller.state.entries[0], audiobook=Path("/synthetic/alpha.m4b")),
            ),
        )
        pane.table.setCurrentItem(pane._book_items["a"])
        self.window.show()
        pane.table.setFocus()
        self.window.resize(760, 640)
        self.settle_layout()
        pane.details_button.click()
        self.settle_layout()
        dialog = pane._details_dialog
        self.assertTrue(dialog.isVisible())
        self.assertFalse(dialog.isModal())
        self.assertEqual(pane.dialog_panel.heading.text(), "Synthetic Alpha")
        pane.table.setCurrentItem(pane._book_items["b"])
        self.controller.state = replace(self.controller.state, detail_id="b", detail_book=None)
        self.window._poll()
        self.assertEqual(pane.dialog_panel.heading.text(), "Synthetic Alpha")
        with patch("soundbooth_backup.gui_library.QDesktopServices.openUrl") as opened:
            pane.dialog_open.click()
            opened.assert_called_once_with(QUrl.fromLocalFile("/synthetic/alpha.m4b"))
        self.window.resize(1400, 760)
        self.settle_layout()
        self.assertTrue(dialog.isVisible())
        QTest.keyClick(dialog, Qt.Key.Key_Escape)
        self.settle_layout()
        self.assertFalse(dialog.isVisible())
        self.assertFalse(any(name == "cancel" for name, _ in self.controller.calls))

    def test_focused_inline_details_collapse_and_return_focus_to_library(self):
        pane = self.window.library
        self.window.show()
        self.settle_layout()
        pane.details_panel.heading.setFocus()
        self.window.resize(760, 640)
        self.settle_layout()
        self.assertTrue(pane.compact)
        self.assertFalse(pane.sidebar.isVisible())
        self.assertIs(self.app.focusWidget(), pane.table)
        self.assertGreater(pane.table.width(), pane.width() - 40)

    def test_compact_inspector_focus_moves_to_explicit_details_control(self):
        pane = self.window.library
        self.window.show()
        self.settle_layout()
        pane.table.setCurrentItem(pane._book_items["a"])
        pane.details_panel.heading.setFocus()
        self.window.resize(640, 520)
        self.settle_layout()
        self.assertTrue(pane.compact)
        self.assertFalse(pane.sidebar.isVisible())
        self.assertIs(self.window.focusWidget(), pane.details_button)
        self.assertIsNone(pane._details_dialog)

    def test_large_font_chooses_compact_and_mode_boundary_has_hysteresis(self):
        from PySide6.QtGui import QFont

        pane = self.window.library
        self.window.show()
        pane.search.setFocus()
        self.settle_layout()
        font = QFont(pane.font())
        font.setPointSize(16)
        self.window.setFont(font)
        self.window.resize(960, 720)
        self.settle_layout()
        self.assertTrue(pane.compact)
        threshold = pane.wide_requirement(False)
        # Evaluate with a known pane content width, independent of window margins.
        with patch.object(type(pane), "width", return_value=threshold + 1):
            pane._adapt_layout()
        self.assertTrue(pane.compact)
        with patch.object(
            type(pane), "width", return_value=threshold + pane.fontMetrics().horizontalAdvance("MMM")
        ):
            pane._adapt_layout()
        self.assertFalse(pane.compact)

    def test_compact_roundtrip_keeps_scroll_and_restored_wide_preferences(self):
        pane = self.window.library
        self.controller.state = replace(
            self.controller.state,
            entries=tuple(
                LibraryEntry(
                    id=f"synthetic-{i}",
                    title=f"Synthetic book {i}",
                    author="Example",
                    series="Synthetic series",
                    season="Season 1",
                    ordinal=str(i),
                )
                for i in range(40)
            ),
        )
        self.window._poll()
        self.window.show()
        pane.search.setFocus()
        self.settle_layout()
        pane.table.setCurrentItem(pane._book_items["synthetic-25"])
        pane.table.scrollToItem(pane._book_items["synthetic-25"])
        self.settle_layout()
        position = pane.table.verticalScrollBar().value()
        self.window.resize(760, 640)
        self.settle_layout()
        self.assertEqual(pane.table.verticalScrollBar().value(), position)
        pane.restore_column_widths([420, 250, 110, 120])
        pane.restore_splitter_sizes([780, 320])
        self.assertEqual(pane.saved_column_widths(), [420, 250, 110, 120])
        self.assertEqual(pane.saved_splitter_sizes(), [780, 320])
        self.window.resize(1500, 900)
        self.settle_layout()
        self.assertFalse(pane.compact)
        self.assertEqual([pane.table.columnWidth(i) for i in (1, 2, 3)], [250, 110, 120])
        sizes = pane.library_splitter.sizes()
        self.assertAlmostEqual(sizes[0] / sizes[1], 780 / 320, delta=0.05)

    def test_small_settings_scroll_and_keep_apply_controls_outside(self):
        from PySide6.QtWidgets import QDialogButtonBox

        dialog = self.window.library.settings_dialog
        dialog.present()
        dialog.resize(480, 360)
        self.settle_layout()
        self.assertEqual(dialog.width(), 480)
        self.assertGreater(dialog.scroll_area.verticalScrollBar().maximum(), 0)
        self.assertFalse(dialog.scroll_area.isAncestorOf(dialog.buttons))
        apply_button = dialog.buttons.button(QDialogButtonBox.StandardButton.Apply)
        self.assertTrue(apply_button.isVisible())
        self.assertLess(apply_button.mapTo(dialog, apply_button.rect().bottomRight()).y(), dialog.height())
        dialog.interval.setValue(7)
        dialog.reject()
        self.assertEqual(dialog.applied.interval, 1)

    def test_notices_menu_opens_searchable_offline_native_window(self):
        from PySide6.QtWidgets import QTableView, QPlainTextEdit

        dialog = self.window.notices_dialog
        self.assertIsNone(dialog.library)
        self.window.notices_action.trigger()
        self.assertTrue(dialog.isVisible())
        self.assertFalse(dialog.isModal())
        self.assertIsInstance(dialog.components, QTableView)
        self.assertEqual(dialog.model.horizontalHeaderItem(0).text(), "Component")
        self.assertEqual(dialog.model.horizontalHeaderItem(1).text(), "Version")
        self.assertTrue(dialog.components.alternatingRowColors())
        self.assertFalse(dialog.components.showGrid())
        self.assertIsInstance(dialog.text, QPlainTextEdit)
        self.assertTrue(dialog.text.isReadOnly())
        dialog.search.setText("httpx")
        self.assertEqual(dialog.proxy.rowCount(), 1)
        self.assertIn("httpx", dialog.summary.text().lower())
        dialog.components.setCurrentIndex(dialog.proxy.index(0, 1))
        self.assertIn("httpx", dialog.summary.text().lower())
        self.assertIn("Redistribution", dialog.text.toPlainText())
        dialog.search.setText("no-such-component-fixture")
        self.assertEqual(dialog.proxy.rowCount(), 0)
        self.assertEqual(dialog.summary.text(), "No matching components.")
        self.assertEqual(dialog.text.toPlainText(), "")
        dialog.close()
        self.window.notices_action.trigger()
        self.assertTrue(dialog.isVisible())

    def test_notices_display_upstream_text_as_plain_text_and_use_explicit_links(self):
        from soundbooth_backup.gui_notices import ThirdPartyNoticesWindow
        from tests.test_attributions import fixture_library
        from PySide6.QtCore import QUrl

        with tempfile.TemporaryDirectory() as temporary:
            dialog = ThirdPartyNoticesWindow(self.window, library=fixture_library(Path(temporary)))
            dialog.present()
            self.assertEqual(dialog.summary.textFormat(), Qt.TextFormat.PlainText)
            self.assertIn("<Component>", dialog.summary.text())
            self.assertIn("<plain text>", dialog.text.toPlainText())
            with patch("soundbooth_backup.gui_notices.QDesktopServices.openUrl") as opened:
                dialog.project.click()
                opened.assert_called_once_with(QUrl("https://example.org/project"))

    def test_draft_folder_does_not_change_active_file_actions_until_applied(self):
        pane = self.window.library
        pane.token.setText(token_fixture())
        pane.settings_dialog.apply()
        pane._check_visible(True)
        self.assertTrue(pane.backup_action.isEnabled())
        pane.root_edit.setText("/tmp/synthetic-new-folder")
        pane.root_edit.textEdited.emit(pane.root_edit.text())
        self.assertTrue(pane.backup_action.isEnabled())
        self.assertFalse(pane.verify_button.isEnabled())
        self.assertFalse(pane.delete_button.isEnabled())
        from PySide6.QtTest import QTest

        original = self.controller.root
        QTest.qWait(650)
        self.assertEqual(self.controller.root, original)
        pane.settings_dialog.apply()
        self.assertEqual(self.controller.root, Path("/tmp/synthetic-new-folder").absolute())

    def test_bulk_and_native_group_selection_update_actions_once(self):
        from unittest.mock import patch

        pane = self.window.library
        with patch.object(pane, "_update_file_actions") as actions:
            pane._check_visible(True)
            self.app.processEvents()
            self.assertEqual(actions.call_count, 1)
        pane._clear_selection()
        with patch.object(pane, "_update_file_actions") as actions:
            pane.table.topLevelItem(0).setCheckState(0, Qt.CheckState.Checked)
            self.app.processEvents()
            self.assertEqual(actions.call_count, 1)

    def test_metadata_status_update_preserves_field_widgets_and_focus(self):
        from soundbooth_backup.gui_details import MetadataPanel

        panel = MetadataPanel()
        self.addCleanup(panel.close)
        args = (
            "Synthetic title",
            [("Author", "Synthetic author")],
            "Description",
            [],
            [("Book ID", "synthetic")],
            b"",
        )
        panel.show_metadata(*args, notice="Loading")
        field = panel.fields["Book ID"]
        panel.show()
        field.setFocus()
        self.app.processEvents()
        panel.show_metadata(*args, notice="Refresh Library to retry")
        self.assertIs(panel.fields["Book ID"], field)
        self.assertTrue(field.hasFocus())
        self.assertEqual(panel.fields["Status"].text(), "Refresh Library to retry")

    def test_close_accepts_when_work_finishes_inside_confirmation(self):
        from PySide6.QtCore import QTimer

        self.controller.state = replace(self.controller.state, busy=True)

        def finish_and_confirm():
            dialog = self.app.activeModalWidget()
            self.controller.state = replace(self.controller.state, busy=False)
            button = next(button for button in dialog.buttons() if button.text() == "Cancel work and close")
            button.click()

        QTimer.singleShot(0, finish_and_confirm)
        self.assertTrue(self.window.close())

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    @classmethod
    def tearDownClass(cls):
        cls.app.shutdown()

    def setUp(self):
        self.controller = FakeController()
        self.window = MainWindow(self.controller)
        self.window.timer.stop()
        self.controller.calls.clear()

    def tearDown(self):
        self.controller.state = replace(self.controller.state, busy=False)
        self.window._pending_close = False
        self.window.close()
        self.window.deleteLater()
        self.app.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def test_file_sizes_and_transfer_rate_follow_locale(self):
        from PySide6.QtCore import QLocale
        from soundbooth_backup.gui_library import size_text

        previous = QLocale()
        try:
            QLocale.setDefault(QLocale("de_DE"))
            self.assertEqual(size_text(1536), "1,5 KiB")
            self.controller.state = replace(self.controller.state, download_rate=1536)
            self.window._poll()
            self.assertEqual(self.window.rate_label.text(), "1,5 KiB/s")
        finally:
            QLocale.setDefault(previous)

    def test_cli_clipboard_uses_existing_qt_application(self):
        from soundbooth_backup.cli import _token

        clipboard = QApplication.clipboard()
        previous = clipboard.text()
        try:
            clipboard.setText("synthetic-session-value")
            self.assertEqual(_token(True), "synthetic-session-value")
            clipboard.setText("invalid;cookie")
            with self.assertRaises(ValueError):
                _token(True)
        finally:
            clipboard.setText(previous)

    def test_startup_loads_local_library_without_token(self):
        self.window._local_root = None
        self.window._poll()
        self.assertEqual(self.controller.calls[-1], ("local", (self.controller.root,)))
        count = len(self.controller.calls)
        self.window._poll()
        self.assertEqual(len(self.controller.calls), count)

    def test_startup_shows_saved_seasons_with_no_backups_or_cookie(self):
        from soundbooth_backup.desktop import DesktopController

        entries = (
            LibraryEntry(id="a", title="First purchase", series="Series", season="Season 1"),
            LibraryEntry(id="b", title="Second purchase", series="Series", season="Season 2"),
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".soundbooth").mkdir()
            (root / ".soundbooth/library.json").write_text(
                json.dumps(
                    {"entries": [e.model_dump(mode="json") for e in entries], "session_fingerprint": "a" * 64}
                )
            )
            controller = DesktopController(root)
            with patch("soundbooth_backup.desktop.NetworkClient", side_effect=AssertionError("No network")):
                window = MainWindow(controller)
                window.timer.stop()
                try:
                    deadline = time.monotonic() + 3
                    while controller.snapshot().busy and time.monotonic() < deadline:
                        time.sleep(0.005)
                    self.assertFalse(controller.snapshot().busy)
                    window._poll()
                    self.assertIsNone(controller.snapshot().error)
                    self.assertEqual(controller.snapshot().local_backups, ())
                    self.assertEqual(
                        set(window.library._group_members), {("Series", "Season 1"), ("Series", "Season 2")}
                    )
                    self.assertEqual(set(window.library._book_items), {"a", "b"})
                finally:
                    window.close()
                    window.deleteLater()
                    controller.shutdown()

    def test_progress_bars_hide_after_run_but_failures_remain_visible(self):
        pane = self.window.library
        group_key = ("Series", "Season 1")

        def hidden(widgets, expected):
            for widget in widgets:
                self.assertEqual(widget.isHidden(), expected)

        self.window._poll()
        hidden(pane._step_widgets["a"], True)
        hidden(pane._group_progress_widgets[group_key][0], True)
        self.controller.state = replace(
            self.controller.state,
            busy=True,
            phase="backing up",
            book_progress=(BookProgress("a", 8, 8, "published"), BookProgress("b", 8, 8, "reused")),
        )
        self.window._poll()
        hidden(pane._step_widgets["a"], False)
        hidden(pane._step_widgets["b"], False)
        hidden(pane._group_progress_widgets[group_key][0], False)
        self.controller.state = replace(self.controller.state, busy=False, phase="complete")
        self.window._poll()
        hidden(pane._step_widgets["a"], True)
        hidden(pane._step_widgets["b"], True)
        hidden(pane._group_progress_widgets[group_key][0], True)
        self.controller.state = replace(self.controller.state, busy=True, phase="loading book details")
        self.window._poll()
        hidden(pane._step_widgets["a"], True)
        hidden(pane._group_progress_widgets[group_key][0], True)
        self.controller.state = replace(
            self.controller.state,
            busy=False,
            phase="failed",
            book_progress=(BookProgress("a", 8, 8, "published"), BookProgress("b", 3, 8, "failed")),
        )
        self.window._poll()
        hidden(pane._step_widgets["a"], True)
        hidden(pane._step_widgets["b"], False)
        hidden(pane._group_progress_widgets[group_key][0], False)

    def test_settings_window_applies_explicitly_and_cancel_discards_drafts(self):
        from PySide6.QtWidgets import QDialogButtonBox

        pane = self.window.library
        dialog = pane.settings_dialog
        self.window.settings_action.trigger()
        self.assertTrue(dialog.isVisible())
        self.assertFalse(dialog.isModal())
        apply_button = dialog.buttons.button(QDialogButtonBox.StandardButton.Apply)
        self.assertFalse(apply_button.isEnabled())
        dialog.interval.setValue(4)
        self.assertTrue(apply_button.isEnabled())
        self.assertEqual(pane.network_settings().interval, 1)
        dialog.buttons.button(QDialogButtonBox.StandardButton.Apply).click()
        self.assertEqual(pane.network_settings().interval, 4)
        self.assertFalse(apply_button.isEnabled())
        dialog.interval.setValue(9)
        dialog.buttons.button(QDialogButtonBox.StandardButton.Cancel).click()
        self.assertFalse(dialog.isVisible())
        self.assertEqual(pane.network_settings().interval, 4)
        self.window.settings_action.trigger()
        self.assertEqual(dialog.interval.value(), 4)
        self.assertIs(pane.settings_dialog, dialog)
        dialog.close()
        self.assertEqual(self.controller.calls, [])

    def test_settings_cancel_discards_connection_and_options_without_saving_drafts(self):
        from unittest.mock import Mock

        pane = self.window.library
        dialog = pane.settings_dialog
        preferences = Mock(restore=None)
        preferences.poll.return_value = None
        self.window.preferences = preferences
        dialog.present()
        dialog.token.setText(token_fixture())
        dialog.root_edit.setText("/tmp/synthetic-draft")
        dialog.interval.setValue(7)
        self.window._save_settings()
        self.assertEqual(preferences.schedule.call_args.args[0], str(self.controller.root))
        self.assertIsNone(preferences.schedule.call_args.args[2])
        self.assertEqual(pane.session_token(), "")
        original = pane.download_root()
        dialog.reject()
        self.assertEqual(dialog.token.text(), "")
        self.assertEqual(dialog.root_edit.text(), str(original))
        self.assertEqual(dialog.interval.value(), 1)
        self.assertEqual(self.controller.calls, [])

    def test_invalid_folder_prevents_entire_settings_apply_and_reports_inline(self):
        dialog = self.window.library.settings_dialog
        with tempfile.TemporaryDirectory() as temporary:
            file = Path(temporary) / "a-file"
            file.write_text("synthetic")
            dialog.root_edit.setText(str(file / "child"))
            dialog.token.setText(token_fixture())
            dialog.interval.setValue(7)
            dialog.apply()
            self.assertIn("not a file", dialog.root_error.text())
            self.assertEqual(dialog.applied.token, "")
            self.assertEqual(dialog.applied.interval, 1)
        dialog.root_edit.setText(str(self.controller.root))
        dialog.apply()
        self.assertEqual(dialog.applied.token, token_fixture())
        self.assertEqual(dialog.applied.interval, 7)

    def test_preference_failures_show_in_settings_and_clear_after_success(self):
        warning = PreferenceWarnings(
            settings="Settings could not be saved.", credentials="Session remains in memory only."
        )
        self.window._show_preference_warnings(warning)
        dialog = self.window.library.settings_dialog
        self.assertEqual(dialog.save_error.text(), warning.settings)
        self.assertEqual(dialog.token_error.text(), warning.credentials)
        self.window._show_preference_warnings(PreferenceWarnings())
        self.assertEqual(dialog.token_error.text(), warning.credentials)
        self.window._show_preference_warnings(PreferenceWarnings(credentials=""))
        self.assertEqual(dialog.save_error.text(), "")
        self.assertEqual(dialog.token_error.text(), "")
        self.assertEqual(self.window._local_error, "")

    def test_first_launch_guides_setup_and_help_can_reopen_it(self):
        from concurrent.futures import Future
        from unittest.mock import Mock

        preferences = Mock()
        preferences.restore = Future()
        preferences.restore.set_result(({}, "", PreferenceWarnings()))
        preferences.poll.return_value = None
        self.window.preferences = preferences
        self.window._poll_settings()
        self.app.processEvents()
        guide = self.window.connection_dialog
        dialog = self.window.library.settings_dialog
        self.assertTrue(guide.isVisible())
        self.assertFalse(dialog.isVisible())
        guide.close()
        self.window.setup_action.trigger()
        self.assertTrue(guide.isVisible())
        guide.settings_button.click()
        self.assertTrue(dialog.isVisible())
        self.assertTrue(guide.isVisible())
        self.assertFalse(self.window.refresh_action.isEnabled())
        dialog.token.setText(token_fixture())
        dialog.apply()
        self.assertTrue(self.window.refresh_action.isEnabled())
        self.assertFalse(self.window.settings_action.shortcut().isEmpty())
        self.assertTrue(self.window.refresh_action.shortcuts())
        self.window.refresh_action.trigger()
        self.assertEqual(self.controller.calls[-1][0], "library")

    def test_connection_help_is_independent_reusable_and_scrolls_large_text(self):
        from PySide6.QtGui import QFont
        from PySide6.QtCore import QUrl

        settings = self.window.library.settings_dialog
        guide = self.window.connection_dialog
        self.window.settings_action.trigger()
        self.app.processEvents()
        settings_size = settings.size()
        settings.guide_button.click()
        self.app.processEvents()
        self.assertTrue(guide.isVisible())
        self.assertFalse(guide.isModal())
        self.assertEqual(settings.size(), settings_size)
        self.assertTrue(settings.isVisible())
        font = QFont(guide.font())
        font.setPointSize(24)
        guide.setFont(font)
        guide.resize(480, 280)
        self.app.processEvents()
        self.assertGreater(guide.scroll_area.verticalScrollBar().maximum(), 0)
        for label in guide.instructions:
            self.assertGreaterEqual(label.height(), label.heightForWidth(label.width()))
            self.assertTrue(label.textInteractionFlags() & Qt.TextInteractionFlag.TextSelectableByKeyboard)
        last = guide.instructions[-1]
        guide.scroll_area.ensureWidgetVisible(last)
        self.app.processEvents()
        self.assertGreater(guide.scroll_area.verticalScrollBar().value(), 0)
        with patch("soundbooth_backup.gui_windows.QDesktopServices.openUrl") as opened:
            guide.website_button.click()
            opened.assert_called_once_with(QUrl("https://soundbooth.app"))
        guide.close()
        self.window.settings_action.trigger()
        self.assertFalse(guide.isVisible())
        self.window.setup_action.trigger()
        self.assertIs(self.window.connection_dialog, guide)
        self.assertTrue(guide.isVisible())
        settings.close()
        self.assertTrue(guide.isVisible())

    def test_utility_windows_restore_geometry_and_close_without_stopping_work(self):
        from concurrent.futures import Future
        from unittest.mock import Mock

        dialog = self.window.activity_dialog
        dialog.resize(650, 330)
        geometry = dialog.saveGeometry()
        dialog.resize(760, 420)
        preferences = Mock()
        preferences.restore = Future()
        preferences.restore.set_result(
            ({"window_geometry": {"activity": geometry}}, "", PreferenceWarnings())
        )
        preferences.poll.return_value = None
        self.window.preferences = preferences
        self.window._poll_settings()
        self.assertEqual((dialog.width(), dialog.height()), (650, 330))
        self.controller.state = replace(self.controller.state, busy=True, phase="backing up")
        self.window._poll()
        self.window.logs_action.trigger()
        self.window.logs_action.trigger()
        self.assertTrue(dialog.isVisible())
        self.assertFalse(dialog.isModal())
        dialog.close()
        self.assertFalse(dialog.isVisible())
        self.assertFalse(any(call[0] == "cancel" for call in self.controller.calls))
        self.assertTrue(self.window.library.table.isEnabled())
        self.window._save_settings()
        self.assertIn("activity", preferences.schedule.call_args.args[3])

    def test_download_rate_appears_next_to_overall_progress_only_while_active(self):
        self.controller.state = replace(self.controller.state, download_rate=2 * 1024**2)
        self.window._poll()
        self.assertEqual(self.window.rate_label.text(), "2.0 MiB/s")
        self.assertFalse(self.window.rate_label.isHidden())
        self.controller.state = replace(self.controller.state, download_rate=0)
        self.window._poll()
        self.assertTrue(self.window.rate_label.isHidden())

    def test_activity_preserves_reading_position_and_selection(self):
        from PySide6.QtGui import QTextCursor

        activity = self.window.activity_dialog
        activity.present()
        entries = tuple(f"Line {i}" for i in range(200))
        activity.set_entries(entries)
        self.app.processEvents()
        view = activity.log_view
        view.setTextCursor(view.document().find("Line 30"))
        view.verticalScrollBar().setValue(10)
        position = view.verticalScrollBar().value()
        activity.set_entries(entries + ("New message",))
        self.assertEqual(view.textCursor().selectedText(), "Line 30")
        self.assertEqual(view.verticalScrollBar().value(), position)
        cursor = view.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        view.setTextCursor(cursor)
        view.verticalScrollBar().setValue(view.verticalScrollBar().maximum())
        activity.set_entries(entries + ("New message", "Another message"))
        self.assertEqual(view.verticalScrollBar().value(), view.verticalScrollBar().maximum())

    def test_folder_edit_waits_for_commit_and_empty_states_explain_next_action(self):
        pane = self.window.library
        original = self.controller.root
        pane.root_edit.setText("/tmp/draft-folder")
        self.window._poll()
        self.assertEqual(self.controller.root, original)
        pane.settings_dialog.apply()
        self.assertEqual(self.controller.root, Path("/tmp/draft-folder").absolute())
        self.assertEqual(self.controller.calls[-1], ("local", (Path("/tmp/draft-folder").absolute(),)))
        pane.table.setCurrentItem(pane._book_items["a"])
        pane.search.setText("No matching title")
        self.assertIsNone(pane.table.currentItem())
        self.assertEqual(pane.table.selectedItems(), [])
        self.assertIs(pane.library_stack.currentWidget(), pane.empty_message)
        self.assertEqual(pane.empty_message.text(), "No matching books.")
        self.controller.state = replace(self.controller.state, entries=())
        self.window._poll()
        self.assertIn("Refresh Library", pane.empty_message.text())

    def test_loaded_empty_library_explains_no_purchases(self):
        self.controller.state = replace(self.controller.state, entries=(), library_loaded=True)
        self.window._poll()
        self.assertIn("No purchases yet", self.window.library.empty_message.text())

    def test_rejected_session_and_applied_cover_choice_are_visible(self):
        import hashlib

        pane = self.window.library
        token = token_fixture()
        pane.token.setText(token)
        pane.settings_dialog.apply()
        self.controller.state = replace(
            self.controller.state, authentication_failure=hashlib.sha256(token.encode()).hexdigest()
        )
        self.window._poll()
        self.assertEqual(pane.token_status.text(), "Session expired or rejected. Copy a new cookie.")
        self.assertIn("rejected", pane.token_status.toolTip())
        self.assertTrue(pane.load_button.isEnabled())
        pane.token.setText(token_fixture("A256GCM"))
        pane.settings_dialog.apply()
        self.assertEqual(pane.token_status.text(), "Cookie format looks valid.")
        pane.settings_dialog.include_cover.setChecked(False)
        self.window._poll()
        self.assertTrue(pane.cover_notice.isHidden())

        pane.settings_dialog.apply()
        self.window._poll()
        self.assertFalse(pane.cover_notice.isHidden())
        pane.settings_dialog.include_cover.setChecked(True)
        pane.settings_dialog.apply()
        self.window._poll()
        self.assertTrue(pane.cover_notice.isHidden())

    def test_destructive_confirmation_uses_action_name_and_defaults_to_cancel(self):
        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QMessageBox

        observed = {}

        def cancel_dialog():
            dialog = self.app.activeModalWidget()
            observed["buttons"] = [button.text().replace("&", "") for button in dialog.buttons()]
            observed["default"] = dialog.standardButton(dialog.defaultButton())
            dialog.button(QMessageBox.StandardButton.Cancel).click()

        QTimer.singleShot(0, cancel_dialog)
        self.assertFalse(
            self.window.library._confirm_destructive("Delete backups?", "Synthetic example", "Delete")
        )
        self.assertEqual(set(observed["buttons"]), {"Delete", "Cancel"})
        self.assertEqual(observed["default"], QMessageBox.StandardButton.Cancel)

    def test_startup_waits_for_remembered_folder_before_scanning(self):
        from concurrent.futures import Future
        from unittest.mock import Mock

        preferences = Mock()
        preferences.restore = Future()
        preferences.poll.return_value = None
        controller = FakeController()
        window = MainWindow(controller, preferences)
        try:
            self.assertEqual(controller.calls, [])
            preferences.restore.set_result(({"download_root": "/saved/downloads"}, "", PreferenceWarnings()))
            window._poll()
            self.assertEqual(controller.calls[-1], ("local", (Path("/saved/downloads").absolute(),)))
        finally:
            window.close()
            window.deleteLater()

    def test_library_selection_survives_filter_and_hidden_items_are_backed_up(self):
        self.window.library.token.setText(token_fixture())
        self.window.library.settings_dialog.apply()
        self.window.library._book_items["a"].setCheckState(0, Qt.CheckState.Checked)
        self.app.processEvents()
        self.window.library.search.setText("Beta")
        self.assertTrue(self.window.library._book_items["a"].isHidden())
        self.assertFalse(self.window.library._book_items["b"].isHidden())
        self.window.library._check_visible(True)
        self.assertEqual(self.window.library.selection_count.text(), "2 selected · 1 hidden")
        self.window.library._backup()
        self.assertEqual(self.controller.calls[-1][1][1], ["a", "b"])
        self.window.library.search.clear()
        self.assertEqual(self.window.library._book_items["a"].checkState(0), Qt.CheckState.Checked)
        self.window.library._clear_selection()
        self.assertEqual(self.window.library.selection_count.text(), "0 selected")

    def test_same_size_library_change_replaces_old_rows_and_selection(self):
        self.window.library._check_visible(True)
        self.controller.state = replace(
            self.controller.state,
            entries=(LibraryEntry(id="c", title="Gamma"), LibraryEntry(id="d", title="Delta")),
        )
        self.window._poll()
        self.assertEqual(self.window.library.table.topLevelItem(0).child(0).text(0), "Gamma")
        self.assertEqual(self.window.library.selection_count.text(), "0 selected")

    def test_native_season_checkbox_selects_children_and_tracks_partial_state(self):
        group = self.window.library.table.topLevelItem(0)
        self.assertTrue(group.flags() & Qt.ItemFlag.ItemIsAutoTristate)
        group.setCheckState(0, Qt.CheckState.Checked)
        self.app.processEvents()
        self.assertEqual(self.window.library.selection_count.text(), "2 selected")
        self.window.library._book_items["a"].setCheckState(0, Qt.CheckState.Unchecked)
        self.app.processEvents()
        self.assertEqual(group.checkState(0), Qt.CheckState.PartiallyChecked)
        self.assertEqual(self.window.library.selection_count.text(), "1 selected")
        group.setCheckState(0, Qt.CheckState.Unchecked)
        self.app.processEvents()
        self.assertEqual(self.window.library.selection_count.text(), "0 selected")

    def test_season_toggle_includes_filtered_children_and_never_mixes_series(self):
        self.controller.state = replace(
            self.controller.state,
            entries=(
                *self.controller.state.entries,
                LibraryEntry(id="c", title="Gamma", series="Other series", season="Season 1"),
                LibraryEntry(id="d", title="Delta", series="Series", season="Season 2"),
                LibraryEntry(id="e", title="Epsilon", series="Series"),
            ),
        )
        self.window._poll()
        self.assertEqual(self.window.library.table.topLevelItemCount(), 4)
        self.window.library.search.setText("Alpha")
        group = self.window.library._book_items["a"].parent()
        group.setCheckState(0, Qt.CheckState.Checked)
        self.app.processEvents()
        self.assertEqual(self.window.library._selected_ids, {"a", "b"})
        self.assertTrue(self.window.library._book_items["b"].isHidden())
        self.window.library.search.clear()
        self.assertEqual(group.checkState(0), Qt.CheckState.Checked)
        self.assertFalse(self.window.library._book_items["c"].checkState(0) == Qt.CheckState.Checked)
        self.window.library.search.setText("Alpha")
        self.window.library._clear_selection()
        self.assertEqual(group.checkState(0), Qt.CheckState.Unchecked)
        self.assertEqual(self.window.library._selected_ids, set())

    def test_double_click_toggles_books_but_expands_and_collapses_groups(self):
        from PySide6.QtTest import QTest

        self.window.show()
        self.app.processEvents()
        tree = self.window.library.table
        leaf = self.window.library._book_items["a"]
        group = leaf.parent()
        for expected in (Qt.CheckState.Checked, Qt.CheckState.Unchecked):
            position = QPoint(tree.columnWidth(0) // 2, tree.visualItemRect(leaf).center().y())
            QTest.mouseClick(tree.viewport(), Qt.MouseButton.LeftButton, pos=position)
            QTest.mouseDClick(tree.viewport(), Qt.MouseButton.LeftButton, pos=position)
            self.app.processEvents()
            self.assertEqual(leaf.checkState(0), expected)
            self.assertEqual(
                self.window.library._selected_ids,
                {"a"} if expected == Qt.CheckState.Checked else set(),
            )
        for expanded in (False, True):
            position = QPoint(tree.columnWidth(0) // 2, tree.visualItemRect(group).center().y())
            QTest.mouseClick(tree.viewport(), Qt.MouseButton.LeftButton, pos=position)
            QTest.mouseDClick(tree.viewport(), Qt.MouseButton.LeftButton, pos=position)
            self.app.processEvents()
            self.assertEqual(group.isExpanded(), expanded)
            self.assertEqual(group.checkState(0), Qt.CheckState.Unchecked)
            self.assertEqual(self.window.library._selected_ids, set())

    def test_mouse_and_keyboard_operate_native_book_and_season_checkboxes(self):
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QStyle, QStyleOptionViewItem

        self.window.show()
        self.app.processEvents()
        tree = self.window.library.table
        leaf = self.window.library._book_items["a"]
        tree.setCurrentItem(leaf)
        option = QStyleOptionViewItem()
        option.initFrom(tree.viewport())
        tree.itemDelegate().initStyleOption(option, tree.indexFromItem(leaf))
        option.rect = tree.visualItemRect(leaf)
        checkbox = tree.style().subElementRect(QStyle.SubElement.SE_ItemViewItemCheckIndicator, option, tree)
        self.assertTrue(checkbox.isValid())
        QTest.mouseClick(tree.viewport(), Qt.MouseButton.LeftButton, pos=checkbox.center())
        self.app.processEvents()
        self.assertEqual(self.window.library.selection_count.text(), "1 selected")
        self.assertEqual(leaf.parent().checkState(0), Qt.CheckState.PartiallyChecked)
        tree.setFocus()
        QTest.keyClick(tree, Qt.Key.Key_Space)
        self.app.processEvents()
        self.assertEqual(self.window.library.selection_count.text(), "0 selected")
        tree.setCurrentItem(leaf.parent())
        QTest.keyClick(tree, Qt.Key.Key_Space)
        self.app.processEvents()
        self.assertEqual(self.window.library.selection_count.text(), "2 selected")
        self.assertEqual(leaf.parent().checkState(0), Qt.CheckState.Checked)

    def test_macos_native_renderer_paints_distinct_checkbox_states_in_their_rows(self):
        if self.app.style().objectName() != "macos":
            self.skipTest("Run with QT_QPA_PLATFORM=cocoa on macOS to exercise native rendering")
        from PySide6.QtWidgets import QStyle, QStyleOptionViewItem
        from PySide6.QtTest import QTest

        self.window.library._book_items["a"].setCheckState(0, Qt.CheckState.Checked)
        self.app.processEvents()
        self.window.show()
        self.assertTrue(QTest.qWaitForWindowExposed(self.window))
        self.app.processEvents()
        tree = self.window.library.table
        image = tree.viewport().grab().toImage()
        ratio = image.devicePixelRatio()
        renders = []
        for item in (
            self.window.library._book_items["b"],
            self.window.library._book_items["a"],
            tree.topLevelItem(0),
        ):
            option = QStyleOptionViewItem()
            option.initFrom(tree.viewport())
            tree.itemDelegateForColumn(0).initStyleOption(option, tree.indexFromItem(item))
            option.rect = tree.visualItemRect(item)
            rect = tree.style().subElementRect(QStyle.SubElement.SE_ItemViewItemCheckIndicator, option, tree)
            crop = image.copy(
                round(rect.x() * ratio),
                round(rect.y() * ratio),
                round(rect.width() * ratio),
                round(rect.height() * ratio),
            )
            colors = {crop.pixel(x, y) for x in range(crop.width()) for y in range(crop.height())}
            self.assertGreater(len(colors), 3, "Checkbox region contains only an unpainted background")
            renders.append(bytes(crop.constBits()))
        self.assertEqual(len(set(renders)), 3, "Unchecked, checked, and partial indicators must differ")

    def test_library_actions_require_checks_and_ignore_the_highlighted_book(self):
        row = LocalBackup(
            entry=self.controller.state.entries[1],
            manifest=Path("/saved/manifest.json"),
            audiobook=Path("/saved/Author - Beta.m4b"),
            status="downloaded",
        )
        self.controller.state = replace(self.controller.state, local_backups=(row,))
        self.window._poll()
        self.window.library.table.setCurrentItem(self.window.library._book_items["b"])
        for _ in range(3):
            self.window._poll()
        self.assertEqual(self.window.library._highlighted_id(), "b")
        self.assertEqual(self.window.library._step_indicators["b"][1].text(), "Backed up")
        self.assertFalse(hasattr(self.window, "tabs"))
        self.assertFalse(hasattr(self.window, "completed"))
        self.assertFalse(self.window.library.verify_button.isEnabled())
        self.window.library._book_items["b"].setCheckState(0, Qt.CheckState.Checked)
        self.app.processEvents()
        self.window.library.table.setCurrentItem(self.window.library._book_items["a"])
        self.assertTrue(self.window.library.verify_button.isEnabled())
        self.window.library._verify_checked()
        self.assertEqual(self.controller.calls[-1], ("verify", (["b"],)))

    def test_loading_library_passes_selected_download_folder_for_reconciliation(self):
        self.window.library.root_edit.setText("/tmp/user-downloads")
        self.window.library.settings_dialog.apply()
        self.window.library.token.setText(token_fixture())
        self.window.library.settings_dialog.apply()
        self.window.library._load_library()
        self.assertEqual(self.controller.calls[-1][0], "library")
        self.assertEqual(self.controller.calls[-1][1][2], Path("/tmp/user-downloads").absolute())

    def test_continue_uses_checks_and_sidebar_open_uses_the_highlight(self):
        self.window.library.token.setText(token_fixture())
        self.window.library.settings_dialog.apply()
        row = LocalBackup(
            entry=self.controller.state.entries[0],
            manifest=Path("/saved/manifest.json"),
            audiobook=Path("/saved/Author - Alpha.m4b"),
            run_id="original-run",
            status="failed",
        )
        self.controller.state = replace(self.controller.state, local_backups=(row,))
        self.window._poll()
        self.window.library.table.setCurrentItem(self.window.library._book_items["a"])
        self.assertFalse(hasattr(self.window.library, "continue_button"))
        self.window.library._book_items["a"].setCheckState(0, Qt.CheckState.Checked)
        self.app.processEvents()
        self.window.library.table.setCurrentItem(self.window.library._book_items["b"])
        self.assertTrue(self.window.library.backup_action.isEnabled())
        self.window.library._backup()
        self.assertEqual(self.controller.calls[-1][0], "backup")
        self.assertEqual(self.controller.calls[-1][1][1], ["a"])
        with patch("soundbooth_backup.gui_library.QDesktopServices.openUrl") as opened:
            self.assertFalse(self.window.library.open_book_button.isEnabled())
            self.window.library._open_book()
            opened.assert_not_called()
            self.window.library.table.setCurrentItem(self.window.library._book_items["a"])
            self.assertTrue(self.window.library.open_book_button.isEnabled())
            self.window.library._open_book()
            self.assertEqual(opened.call_args.args[0].toLocalFile(), "/saved/Author - Alpha.m4b")

    def test_option_two_separates_folder_actions_checked_actions_and_sidebar_open(self):
        self.window.show()
        self.app.processEvents()
        pane = self.window.library
        file_menu = self.window.menuBar().actions()[0].menu()
        self.assertEqual(file_menu.title(), "&File")
        self.assertIn(pane.open_folder_action, file_menu.actions())
        self.assertIn(pane.clear_cache_action, file_menu.actions())
        self.assertIn(self.window.settings_action, file_menu.actions())
        self.assertEqual(pane.open_folder_action.text(), "Open Downloads Folder")
        table_bottom = pane.table.mapTo(self.window, pane.table.rect().bottomRight()).y()
        for button in (pane.verify_button, pane.delete_button, pane.backup_button):
            self.assertGreater(button.mapTo(self.window, button.rect().center()).y(), table_bottom)
        self.assertIsNot(pane.open_book_button.parentWidget(), pane.details_panel.widget())
        self.assertFalse(pane.verify_button.isEnabled())
        self.assertFalse(hasattr(pane, "continue_button"))
        self.assertFalse(pane.backup_action.isEnabled())
        self.assertTrue(pane.clear_cache_action.isEnabled())

    def test_verify_passes_all_checked_books_even_when_filtered_and_highlight_changes(self):
        rows = tuple(
            LocalBackup(
                entry=entry,
                manifest=Path(f"/saved/{entry.id}/manifest.json"),
                audiobook=Path(f"/saved/{entry.id}.m4b"),
            )
            for entry in self.controller.state.entries
        )
        self.controller.state = replace(self.controller.state, local_backups=rows)
        self.window._poll()
        pane = self.window.library
        pane._check_visible(True)
        pane.search.setText("Alpha")
        pane.table.setCurrentItem(pane._book_items["a"])
        pane._verify_checked()
        self.assertEqual(self.controller.calls[-1], ("verify", (["a", "b"],)))

    def test_busy_controls_disable_and_logs_and_local_errors_remain_visible(self):
        self.controller.state = replace(
            self.controller.state, busy=True, logs=tuple(f"Line {i}" for i in range(510))
        )
        self.window._poll()
        self.assertFalse(self.window.library.backup_action.isEnabled())
        self.assertFalse(self.window.library.pick_root.isEnabled())
        self.assertTrue(self.window.library.table.isEnabled())
        self.assertTrue(self.window.library.search.isEnabled())
        self.assertTrue(self.window.cancel_button.isEnabled())
        self.assertFalse(self.window.library.verify_button.isEnabled())
        self.assertFalse(hasattr(self.window.library, "continue_button"))
        self.assertLessEqual(self.window.activity_dialog.log_view.blockCount(), 500)
        self.window._show_error(ValueError("Select an output first"))
        self.window._poll()
        self.assertEqual(self.window.error_label.text(), "Select an output first")

    def test_background_failure_is_displayed_once_and_status_recovers(self):
        message = "Synthetic library parse failure"
        self.controller.state = replace(self.controller.state, phase="failed", message=message, error=message)
        self.window._poll()
        self.assertEqual(self.window.error_label.text(), message)
        self.assertFalse(self.window.error_label.isHidden())
        self.assertTrue(self.window.status.isHidden())
        self.controller.state = replace(self.controller.state, phase="idle", message="Ready", error=None)
        self.window._poll()
        self.assertTrue(self.window.error_label.isHidden())
        self.assertFalse(self.window.status.isHidden())
        self.assertEqual(self.window.status.text(), "Ready")

    def test_help_logs_command_keeps_failures_visible_and_opens_with_keyboard(self):
        from PySide6.QtTest import QTest

        self.window.show()
        self.controller.state = replace(self.controller.state, logs=("Routine work",))
        self.window._poll()
        self.assertFalse(self.window.activity_dialog.isVisible())
        self.assertEqual(self.window.activity_dialog.log_view.toPlainText(), "Routine work")
        self.window._show_error(ValueError("Backup failed\nUseful diagnostic detail"))
        self.window._poll()
        self.assertEqual(self.window.error_label.text(), "Backup failed")
        self.assertIn("Useful diagnostic detail", self.window.error_label.toolTip())
        self.assertIn("Useful diagnostic detail", self.window.activity_dialog.log_view.toPlainText())
        self.assertEqual(self.window.logs_action.text(), "View Logs")
        from PySide6.QtWidgets import QPushButton

        self.assertFalse(
            any(
                button.text().startswith("Activity")
                for button in self.window.centralWidget().findChildren(QPushButton)
            )
        )
        self.assertFalse(self.window.activity_dialog.isVisible())
        help_menu = next(
            action.menu() for action in self.window.menuBar().actions() if action.text() == "&Help"
        )
        self.assertIn(self.window.logs_action, help_menu.actions())
        help_menu.popup(self.window.mapToGlobal(self.window.rect().center()))
        help_menu.setActiveAction(self.window.logs_action)
        QTest.keyClick(help_menu, Qt.Key.Key_Return)
        self.assertTrue(self.window.activity_dialog.isVisible())
        self.window._start_action()
        self.window._poll()
        self.assertEqual(self.window.logs_action.text(), "View Logs")
        self.assertTrue(self.window.activity_dialog.isVisible())

    def test_short_groups_keep_context_and_selected_count_beside_actions(self):
        self.window.show()
        self.app.processEvents()
        pane = self.window.library
        group = pane.table.topLevelItem(0)
        self.assertEqual(group.text(0), "Series — Season 1")
        self.assertIn("Series — Season 1", group.data(0, Qt.ItemDataRole.AccessibleTextRole))
        self.assertIn("Series", group.toolTip(0))
        count = pane.selection_count.mapTo(self.window, pane.selection_count.rect().center())
        verify = pane.verify_button.mapTo(self.window, pane.verify_button.rect().center())
        self.assertLess(abs(count.y() - verify.y()), 3)
        self.assertLess(count.x(), verify.x())
        self.assertEqual(self.window.settings_action.text(), "Backup Settings…")
        self.assertEqual(pane._book_items["a"].text(3), "—")
        self.assertIn("available", pane._book_items["a"].toolTip(3))

    def test_backup_progress_tracks_original_run_while_tree_remains_interactive(self):
        self.window.library.token.setText(token_fixture())
        self.window.library.settings_dialog.apply()
        self.controller.state = replace(
            self.controller.state,
            busy=True,
            phase="backing up",
            book_progress=(
                BookProgress("a", 8, 8, "published", "Backup complete"),
                BookProgress("b", 3, 10, "running", "download, verify", ("download", "verify")),
            ),
        )
        self.window._poll()
        self.assertEqual(self.window.progress_label.text(), "11 of 18 tasks")
        self.assertEqual((self.window.progress.value(), self.window.progress.maximum()), (11, 18))
        bar, label = self.window.library._step_widgets["b"]
        self.assertEqual((bar.value(), bar.maximum(), label.text()), (3, 10, "3/10"))
        self.assertIn("download", bar.toolTip())
        icon, stage_label = self.window.library._step_indicators["b"]
        self.assertEqual(stage_label.text(), "Downloading")
        self.assertFalse(icon.pixmap().isNull())
        self.assertEqual(stage_label.toolTip(), "download, verify")
        self.assertEqual(self.window.library.table.headerItem().text(1), "Backup Progress")
        self.window.library.search.setText("Beta")
        self.window.library._book_items["b"].setCheckState(0, Qt.CheckState.Checked)
        self.app.processEvents()
        self.window.library.table.setCurrentItem(self.window.library._book_items["b"])
        self.window._poll()
        self.assertTrue(self.window.library.table.isEnabled())
        self.assertFalse(self.window.library.backup_action.isEnabled())
        self.assertIn("next action", self.window.library.selection_note.text())
        self.assertEqual(self.window.progress_label.text(), "11 of 18 tasks")
        self.assertEqual(self.controller.calls[-1][0], "cached details")
        self.window.library.search.clear()
        self.controller.state = replace(
            self.controller.state,
            busy=False,
            book_progress=(
                BookProgress("a", 8, 8, "published", "Backup complete"),
                BookProgress("b", 3, 10, "failed", "Unavailable chapter"),
            ),
        )
        self.window._poll()
        self.assertEqual(self.window.library._step_widgets["b"][1].text(), "3/10 · failed")
        self.assertEqual(self.window.progress.value(), 11)
        self.assertEqual(self.window.library._step_indicators["b"][1].text(), "Failed")

    def test_stage_indicators_prioritize_active_work_and_terminal_outcomes(self):
        from soundbooth_backup.qt_progress import progress_indicator
        from PySide6.QtWidgets import QStyle

        for steps, expected in (
            (("download", "verify"), "Downloading"),
            (("download", "cover_verify"), "Downloading"),
            (("cover_download",), "Downloading"),
            (("build", "download"), "Encoding"),
            (("validate", "build"), "Checking"),
            (("publish", "validate"), "Saving"),
            (("fetch",), "Metadata"),
            ((), "Queued"),
        ):
            row = BookProgress("a", status="running", active_steps=steps)
            self.assertEqual(progress_indicator(row)[1], expected)
        for status, expected in (
            ("published", "Completed"),
            ("failed", "Failed"),
            ("cancelled", "Cancelled"),
        ):
            row = BookProgress("a", status=status, active_steps=("download",))
            self.assertEqual(progress_indicator(row)[1], expected)
        self.assertEqual(
            progress_indicator(BookProgress("a", status="reused")),
            (QStyle.StandardPixmap.SP_MessageBoxInformation, "Reused"),
        )

    def test_failed_run_shows_finished_even_when_tasks_or_metadata_are_incomplete(self):
        for total in (None, 10):
            with self.subTest(total=total):
                self.controller.state = replace(
                    self.controller.state,
                    busy=False,
                    phase="failed",
                    message="Finished with failures: 0 completed; 1 failed.",
                    book_progress=(BookProgress("a", 1, total, "failed", "Synthetic failure"),),
                )
                self.window._poll()
                self.assertIn("Finished with failures", self.window.progress_label.text())
                self.assertNotIn("discovering", self.window.progress_label.text())
                self.assertNotIn("remaining", self.window.progress_label.text())
                self.assertFalse(self.window.cancel_button.isEnabled())
                self.assertGreater(self.window.progress.maximum(), 0)
                self.assertTrue(self.window.library.token.isEnabled())

    def test_monochrome_stage_icons_follow_text_palette_for_dark_mode_contrast(self):
        from PySide6.QtGui import QColor, QPalette
        from PySide6.QtWidgets import QStyle

        palette = self.window.palette()
        palette.setColor(QPalette.ColorRole.Text, QColor(240, 240, 240))
        self.window.setPalette(palette)
        for icon in (QStyle.StandardPixmap.SP_ArrowDown, QStyle.StandardPixmap.SP_MediaPause):
            image = self.window.library._stage_icon(icon).toImage()
            colors = [image.pixelColor(x, y) for x in range(image.width()) for y in range(image.height())]
            visible = [color for color in colors if color.alpha() > 128]
            self.assertTrue(visible)
            self.assertTrue(any(color.alpha() == 0 for color in colors))
            self.assertTrue(all(abs(color.red() - 240) <= 2 for color in visible))

    def test_steps_unknown_until_metadata_and_progress_column_widths_roundtrip(self):
        from unittest.mock import Mock

        self.controller.state = replace(
            self.controller.state, busy=True, phase="backing up", book_progress=(BookProgress("a"),)
        )
        self.window._poll()
        self.assertEqual(self.window.library._step_widgets["a"][1].text(), "0/?")
        self.assertEqual(self.window.library._step_widgets["a"][0].maximum(), 1)
        preferences = Mock()
        preferences.restore = None
        preferences.poll.return_value = None
        self.window.preferences = preferences
        self.window.library.table.setColumnWidth(1, 260)
        self.window._save_settings()
        self.assertEqual(preferences.schedule.call_args.args[1][1], 260)
        self.assertEqual(len(preferences.schedule.call_args.args), 7)

    def test_pending_close_waits_for_idle_and_clears_token(self):
        self.window.library.token.setText("secret-to-clear")
        self.controller.state = replace(self.controller.state, busy=True)
        self.window.request_close(cancel=True)
        self.window.close()
        self.assertFalse(self.controller.closed)
        self.assertTrue(self.window._pending_close)
        self.controller.state = replace(self.controller.state, busy=False)
        self.window._poll()
        self.assertTrue(self.controller.closed)
        self.assertEqual(self.window.library.token.text(), "")

    def test_token_accepts_long_paste_without_showing_it_and_roots_are_synced(self):
        self.window.library.token.setText("x" * 6000)
        self.assertEqual(len(self.window.library.token.text()), 6000)
        self.assertEqual(self.window.library.token.echoMode(), QLineEdit.EchoMode.Password)
        self.window.library.token.clear()
        self.window.library.root_edit.setText("/tmp/new-root")
        self.window.library.settings_dialog.apply()
        self.assertEqual(self.controller.root, Path("/tmp/new-root").absolute())

    def test_dynamic_status_and_errors_are_plain_text(self):
        self.assertEqual(self.window.status.textFormat(), Qt.TextFormat.PlainText)
        self.assertEqual(self.window.error_label.textFormat(), Qt.TextFormat.PlainText)

    def test_authors_appear_below_titles_and_group_authors_are_distinct(self):
        from soundbooth_backup.qt_progress import AUTHOR_ROLE, TitleDelegate

        self.controller.state = replace(
            self.controller.state,
            entries=(
                LibraryEntry(id="a", title="A", author="Author 2", series="Series", season="Season 1"),
                LibraryEntry(id="b", title="B", author="Author 1", series="Series", season="Season 1"),
                LibraryEntry(id="c", title="C", author="Author 2", series="Series", season="Season 1"),
            ),
        )
        self.window._poll()
        group = self.window.library.table.topLevelItem(0)
        self.assertEqual(group.data(0, AUTHOR_ROLE), "Author 1, Author 2")
        self.assertIn("Author 1, Author 2", group.data(0, Qt.ItemDataRole.AccessibleTextRole))
        item = self.window.library._book_items["a"]
        self.assertEqual(item.data(0, AUTHOR_ROLE), "Author 2")
        self.assertEqual(item.toolTip(0), "A\nAuthor 2")
        self.assertEqual(item.data(0, Qt.ItemDataRole.AccessibleTextRole), "A, Author 2")
        self.assertIsInstance(self.window.library.table.itemDelegateForColumn(0), TitleDelegate)
        self.assertNotIn("Author", [self.window.library.table.headerItem().text(i) for i in range(4)])

    def test_square_covers_load_off_thread_and_reuse_icons_with_book_fallback(self):
        import hashlib
        import threading
        from PySide6.QtCore import QBuffer, QIODevice, QSize
        from PySide6.QtGui import QImage, QColor, QPainter
        from PySide6.QtTest import QTest
        from soundbooth_backup.gui_thumbnails import _read_thumbnail
        from soundbooth_backup.previews import Preview, PreviewCache

        pane = self.window.library
        fallback = pane.thumbnails.fallback
        self.assertFalse(fallback.pixmap(QSize(36, 36)).isNull())
        self.assertEqual(pane.table.iconSize(), QSize(36, 36))
        image = QImage(120, 60, QImage.Format.Format_RGB32)
        image.fill(QColor("green"))
        painter = QPainter(image)
        painter.fillRect(0, 0, 20, 60, QColor("red"))
        painter.fillRect(100, 0, 20, 60, QColor("blue"))
        painter.end()
        buffer = QBuffer()
        buffer.open(QIODevice.OpenModeFlag.WriteOnly)
        image.save(buffer, "PNG")
        data = bytes(buffer.data())
        digest = hashlib.sha256(data).hexdigest()
        entry = self.controller.state.entries[0]
        book = Book(
            id=entry.id, title=entry.title, chapters=(Chapter(id="c", title="Scene", duration_seconds=1),)
        )
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cache = PreviewCache(root)
            cache.save(entry, Preview(book, data))
            thumbnail = _read_thumbnail(root, entry)
            self.assertEqual(thumbnail.size(), QSize(128, 128))
            for x, y in ((0, 0), (127, 0), (0, 127), (127, 127)):
                self.assertEqual(thumbnail.pixelColor(x, y), QColor("green"))
            self.controller.change_root(root)
            pane.settings_dialog.restore_preferences(root, "", True)
            self.controller.state = replace(self.controller.state, cover_versions=((entry.id, digest),))
            main_thread = threading.get_ident()
            threads = []

            def read(root, entry):
                threads.append(threading.get_ident())
                return _read_thumbnail(root, entry)

            with patch("soundbooth_backup.gui_thumbnails._read_thumbnail", side_effect=read):
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline:
                    self.window._poll()
                    if pane._book_items[entry.id].icon(0).cacheKey() != fallback.cacheKey():
                        break
                    QTest.qWait(10)
                self.assertTrue(threads)
                self.assertNotIn(main_thread, threads)
                icon_key = pane._book_items[entry.id].icon(0).cacheKey()
                self.assertNotEqual(icon_key, fallback.cacheKey())
                self.assertTrue(pane._book_items[entry.id].parent().icon(0).isNull())
                self.assertEqual(pane._book_items["b"].icon(0).cacheKey(), fallback.cacheKey())
                calls = len(threads)
                pane.search.setText("Alpha")
                self.window._poll()
                self.assertEqual(pane._book_items[entry.id].icon(0).cacheKey(), icon_key)
                self.assertEqual(len(threads), calls)
            # Replacing the artwork leaves metadata's original checksum untouched.
            image.fill(QColor("purple"))
            self.assertTrue(image.save(str(cache.cover_path(entry)), "PNG"))
            self.assertEqual(_read_thumbnail(root, entry).pixelColor(64, 64), QColor("purple"))
            self.assertEqual(cache.read(entry).cover, cache.cover_path(entry).read_bytes())
            cache.cover_path(entry).unlink()
            self.assertTrue(_read_thumbnail(root, entry).isNull())
            with cache.cover_path(entry).open("wb") as stream:
                stream.truncate(8 * 1024**2 + 1)
            self.assertTrue(_read_thumbnail(root, entry).isNull())
            cache.save(entry, Preview(book, b"not an image"))
            self.assertTrue(_read_thumbnail(root, entry).isNull())
            self.controller.change_root(root / "other")
            pane.settings_dialog.restore_preferences(self.controller.root, "", True)
            self.controller.state = replace(self.controller.state, cover_versions=())
            self.window._poll()
            self.assertEqual(pane._book_items[entry.id].icon(0).cacheKey(), fallback.cacheKey())

    def test_progress_counter_and_bar_are_below_status(self):
        self.controller.state = replace(
            self.controller.state,
            busy=True,
            phase="backing up",
            book_progress=(BookProgress("a", 3, 8, "running", "Downloading audio", ("download",)),),
        )
        self.window.show()
        self.window._poll()
        self.app.processEvents()
        pane = self.window.library
        bar, counter = pane._step_widgets["a"]
        _, status = pane._step_indicators["a"]
        cell = pane.table.itemWidget(pane._book_items["a"], 1)
        self.assertGreater(
            counter.mapTo(cell, counter.rect().topLeft()).y(),
            status.mapTo(cell, status.rect().bottomLeft()).y(),
        )
        self.assertGreater(
            bar.mapTo(cell, bar.rect().center()).x(), counter.mapTo(cell, counter.rect().center()).x()
        )

    def test_episode_line_and_group_ranges(self):
        ordinals = ["10", "3", "1", "2", "4", "5", "6", "7", "8", "", "3", "Bonus"]
        self.controller.state = replace(
            self.controller.state,
            entries=tuple(
                LibraryEntry(id=str(i), title=f"Book {i}", series="Series", season="Season 1", ordinal=value)
                for i, value in enumerate(ordinals)
            ),
        )
        self.window._poll()
        tree = self.window.library.table
        from soundbooth_backup.qt_progress import EPISODE_ROLE, TitleDelegate

        self.assertEqual(
            [tree.headerItem().text(i) for i in range(4)],
            ["Title", "Backup Progress", "Duration", "File Size"],
        )
        self.assertIsInstance(tree.itemDelegateForColumn(0), TitleDelegate)
        group = tree.topLevelItem(0)
        self.assertEqual(group.data(0, EPISODE_ROLE), "Episodes 1-8, 10, Bonus")
        self.assertIn("Series — Season 1\nEpisodes 1-8, 10, Bonus", group.toolTip(0))
        self.assertEqual(
            [group.child(i).data(0, EPISODE_ROLE) for i in range(group.childCount())],
            [
                f"Episode {v}" if v else ""
                for v in ["1", "2", "3", "3", "4", "5", "6", "7", "8", "10", "Bonus", ""]
            ],
        )
        for i, value in enumerate(ordinals):
            expected = f"Episode {value}" if value else ""
            item = self.window.library._book_items[str(i)]
            self.assertEqual(item.data(0, EPISODE_ROLE), expected)
            self.assertEqual(
                item.data(0, Qt.ItemDataRole.AccessibleTextRole),
                ", ".join(filter(None, (item.text(0), expected))),
            )

    def test_group_expansion_survives_rebuilds_and_a_new_window(self):
        from unittest.mock import Mock
        from soundbooth_backup.preferences import PreferencesStore, PreferencesSession

        with tempfile.TemporaryDirectory() as temporary:
            credentials = Mock()
            credentials.load.return_value = ""
            store = PreferencesStore(Path(temporary), credentials)
            store.save(str(self.controller.root), [], None)
            preferences = PreferencesSession(store)
            preferences.restore.result()
            self.window.preferences = preferences
            self.window._poll_settings()
            pane = self.window.library
            pane._book_items["a"].parent().setExpanded(False)
            self.assertTrue(self.window.settings_timer.isActive())
            # A late preferences restore must not override a user's recent toggle.
            pane.restore_group_expansion([["Series", "Season 1", True]])
            self.assertFalse(pane._book_items["a"].parent().isExpanded())
            self.controller.state = replace(
                self.controller.state,
                entries=(
                    self.controller.state.entries[0].model_copy(update={"title": "Updated title"}),
                    *self.controller.state.entries[1:],
                ),
            )
            self.window._poll()
            self.assertFalse(pane._book_items["a"].parent().isExpanded())
            self.window.close()
            self.assertEqual(store.load()[0]["group_expansion"], [["Series", "Season 1", False]])
            restored = PreferencesSession(store)
            restored.restore.result()
            controller = FakeController()
            controller.state = replace(
                controller.state,
                entries=(
                    *controller.state.entries,
                    LibraryEntry(id="new", title="New", series="New Series", season="Season 2"),
                ),
            )
            window = MainWindow(controller, restored)
            try:
                self.assertFalse(window.library._book_items["a"].parent().isExpanded())
                self.assertTrue(window.library._book_items["new"].parent().isExpanded())
                window.library._book_items["a"].parent().setExpanded(True)
            finally:
                window.close()
                window.deleteLater()
                self.app.processEvents()
            self.assertEqual(store.load()[0]["group_expansion"], [["Series", "Season 1", True]])

    def test_library_prefetch_starts_without_highlighting_any_row(self):
        self.assertIsNone(self.window.library._highlighted_id())
        self.window.library.token.setText(token_fixture())
        self.window.library.settings_dialog.apply()
        self.window._poll()
        self.assertEqual(self.controller.prefetches[-1][0], token_fixture())
        self.assertFalse(any(call[0] == "details" for call in self.controller.calls))

    def test_duration_and_size_update_without_highlighting_books(self):
        entries = self.controller.state.entries
        self.controller.state = replace(
            self.controller.state,
            durations=(("a", 3661),),
            local_backups=(LocalBackup(entries[0], size_bytes=10485760),),
        )
        self.window._poll()
        tree = self.window.library.table
        self.assertEqual(tree.header().visualIndex(2), tree.header().visualIndex(1) + 1)
        self.assertEqual(tree.header().visualIndex(3), tree.header().visualIndex(2) + 1)
        self.assertEqual(self.window.library._book_items["a"].text(2), "1:01:01")
        self.assertEqual(self.window.library._book_items["a"].text(3), "10.0 MiB")
        self.assertEqual(self.window.library._book_items["b"].text(2), "—")
        group = tree.topLevelItem(0)
        self.assertEqual(group.text(2), "≥ 1:01:01")
        self.assertEqual(group.text(3), "10.0 MiB")
        self.controller.state = replace(self.controller.state, durations=(("a", 3661), ("b", 59)))
        self.window._poll()
        self.assertEqual(group.text(2), "1:02:00")
        self.assertEqual(self.window.library._book_items["b"].text(2), "0:00:59")
        self.assertIsNone(self.window.library._highlighted_id())

    def test_delete_uses_checked_books_and_clear_cache_needs_no_cookie(self):

        self.controller.state = replace(
            self.controller.state,
            local_backups=(
                LocalBackup(
                    self.controller.state.entries[0], audiobook=Path("/saved/Alpha.m4b"), status="downloaded"
                ),
            ),
        )
        self.window.library._book_items["a"].setCheckState(0, Qt.CheckState.Checked)
        self.app.processEvents()
        self.window._poll()
        self.assertTrue(self.window.library.delete_button.isEnabled())
        with patch("soundbooth_backup.gui_library.LibraryPane._confirm_destructive", return_value=False):
            self.window.library.delete_button.click()
        self.assertFalse(any(call[0] == "delete" for call in self.controller.calls))
        with patch("soundbooth_backup.gui_library.LibraryPane._confirm_destructive", return_value=True):
            self.window.library.delete_button.click()
        self.assertEqual(self.controller.calls[-1][0], "delete")
        self.assertEqual(self.controller.calls[-1][1][0], ["a"])
        self.window.library.clear_cache_action.trigger()
        self.assertEqual(self.controller.calls[-1][0], "clear cache")
        self.controller.state = replace(self.controller.state, busy=True)
        self.window._poll()
        self.assertFalse(self.window.library.delete_button.isEnabled())
        self.assertFalse(self.window.library.clear_cache_action.isEnabled())

    def test_backup_and_delete_enable_and_target_only_applicable_checked_books(self):

        pane = self.window.library
        self.controller.state = replace(
            self.controller.state,
            local_backups=(
                LocalBackup(
                    self.controller.state.entries[0], audiobook=Path("/saved/Alpha.m4b"), status="downloaded"
                ),
            ),
        )
        pane.token.setText(token_fixture())
        pane.settings_dialog.apply()
        for checked, backup_enabled, delete_enabled in (
            ((), False, False),
            (("a",), False, True),
            (("b",), True, False),
            (("a", "b"), True, True),
        ):
            with self.subTest(checked=checked):
                pane._clear_selection()
                for book_id in checked:
                    pane._book_items[book_id].setCheckState(0, Qt.CheckState.Checked)
                    self.app.processEvents()
                self.assertEqual(pane.backup_action.isEnabled(), backup_enabled)
                self.assertEqual(pane.delete_button.isEnabled(), delete_enabled)
                self.window._poll()
                self.assertEqual(pane.backup_action.isEnabled(), backup_enabled)
                self.assertEqual(pane.delete_button.isEnabled(), delete_enabled)
        pane.search.setText("Alpha")
        pane._backup()
        self.assertEqual(self.controller.calls[-1][0], "backup")
        self.assertEqual(self.controller.calls[-1][1][1], ["a", "b"])
        with patch(
            "soundbooth_backup.gui_library.LibraryPane._confirm_destructive", return_value=True
        ) as dialog:
            pane._delete_selected()
        self.assertEqual(self.controller.calls[-1][0], "delete")
        self.assertEqual(self.controller.calls[-1][1][0], ["a"])
        self.assertIn("Alpha", dialog.call_args.args[1])
        self.assertNotIn("Beta", dialog.call_args.args[1])
        pane.token.clear()
        pane.settings_dialog.apply()
        self.assertFalse(pane.backup_action.isEnabled())
        self.assertTrue(pane.delete_button.isEnabled())
        pane.token.setText(token_fixture())
        pane.settings_dialog.apply()
        self.controller.state = replace(
            self.controller.state,
            local_backups=(
                *self.controller.state.local_backups,
                LocalBackup(
                    self.controller.state.entries[1], audiobook=Path("/saved/Beta.m4b"), status="reused"
                ),
            ),
        )
        self.window._poll()
        self.assertFalse(pane.backup_action.isEnabled())
        self.assertTrue(pane.delete_button.isEnabled())

    def test_unexpected_ui_errors_are_diagnosed_without_showing_their_payload(self):
        from contextlib import redirect_stderr
        import io

        diagnostic = io.StringIO()
        with redirect_stderr(diagnostic):
            try:
                raise RuntimeError("private-session-cookie")
            except RuntimeError as error:
                self.window._show_error(error)
        self.assertIn("RuntimeError", self.window.error_label.text())
        self.assertIn("test_unexpected_ui_errors", diagnostic.getvalue())
        self.assertNotIn("private-session-cookie", diagnostic.getvalue() + self.window.error_label.text())

    def test_layout_gives_fields_and_library_space(self):
        self.window.show()
        self.app.processEvents()
        self.window.settings_action.trigger()
        self.window.library.settings_dialog.resize(900, 650)
        self.settle_layout()
        self.assertGreater(self.window.library.token.width(), 400)
        self.assertGreater(self.window.library.root_edit.width(), 400)
        self.assertTrue(self.window.library.settings_dialog.isAncestorOf(self.window.library.token))
        self.assertTrue(self.window.library.settings_dialog.isAncestorOf(self.window.library.root_edit))
        self.window.library.settings_dialog.close()
        self.assertGreater(self.window.library.table.height(), 300)
        self.assertTrue(self.window.library.table.rootIsDecorated())
        self.assertFalse(self.window.library.settings_dialog.isVisible())

    def test_sidebar_follows_highlight_and_fetches_once_without_changing_backup_checks(self):
        self.window.library.token.setText(token_fixture())
        self.window.library.settings_dialog.apply()
        self.window.library.table.setCurrentItem(self.window.library._book_items["a"])
        self.window._poll()
        self.assertEqual(self.controller.calls[-1][0], "details")
        self.assertEqual(self.controller.calls[-1][1][1], "a")
        self.assertEqual(self.window.library.selection_count.text(), "0 selected")
        count = len(self.controller.calls)
        self.window._poll()
        self.assertEqual(len(self.controller.calls), count)
        book = Book(
            id="a",
            title="Alpha complete",
            chapters=(Chapter(id="chapter", title="Opening", duration_seconds=75),),
            author="Author",
            series="Series",
            contributors=("Narrator",),
            description="A full description <plain text>",
        )
        self.controller.state = replace(self.controller.state, detail_id="a", detail_book=book)
        self.window._poll()
        pane = self.window.library
        panel = pane.details_panel
        self.assertEqual(panel.heading.text(), "Alpha complete")
        self.assertEqual(panel.fields["Description"].text(), "A full description <plain text>")
        self.assertEqual(panel.fields["Contributors"].text(), "Narrator")
        self.assertEqual(panel.fields["Book ID"].text(), "a")
        self.assertEqual(panel.fields["Chapter 1"].text(), "Opening\n0:01:15")
        self.assertEqual(panel.fields["Chapter 1 ID"].text(), "chapter")
        self.assertEqual(panel.fields["Description"].textFormat(), Qt.TextFormat.PlainText)
        self.assertFalse(hasattr(pane, "details_toggle"))
        self.window.library.table.setCurrentItem(self.window.library._book_items["b"])
        self.window._poll()
        self.assertEqual(self.controller.calls[-1][1][1], "b")
        self.assertNotIn("Chapter 1", panel.fields)

    def test_sidebar_decodes_cover_and_handles_invalid_images(self):
        from PySide6.QtCore import QBuffer, QIODevice
        from PySide6.QtGui import QImage

        self.window.library.table.setCurrentItem(self.window.library._book_items["a"])
        book = Book(
            id="a", title="Alpha", chapters=(Chapter(id="chapter", title="Opening", duration_seconds=75),)
        )
        image = QImage(40, 40, QImage.Format.Format_RGB32)
        image.fill(Qt.GlobalColor.blue)
        buffer = QBuffer()
        buffer.open(QIODevice.OpenModeFlag.WriteOnly)
        image.save(buffer, "PNG")
        self.controller.state = replace(
            self.controller.state, detail_id="a", detail_book=book, detail_cover=bytes(buffer.data())
        )
        self.window._poll()
        self.assertFalse(self.window.library.details_panel.cover.pixmap().isNull())
        self.controller.state = replace(self.controller.state, detail_cover=b"invalid")
        self.window._poll()
        self.assertIn("invalid", self.window.library.details_panel.cover.text())

    def test_metadata_labels_have_one_scroll_area_and_open_stays_visible(self):
        from PySide6.QtWidgets import QAbstractScrollArea, QLabel

        book = Book(
            id="a",
            title="Example book",
            chapters=tuple(
                Chapter(id=f"chapter-{i}", title=f"Example chapter {i}", duration_seconds=60)
                for i in range(12)
            ),
            description="A long example description. " * 20,
        )
        self.controller.state = replace(
            self.controller.state,
            detail_id="a",
            detail_book=book,
            local_backups=(
                LocalBackup(self.controller.state.entries[0], audiobook=Path("/saved/example.m4b")),
            ),
        )
        self.window.library.table.setCurrentItem(self.window.library._book_items["a"])
        self.window.resize(1400, 740)
        self.window.show()
        self.window._poll()
        self.app.processEvents()
        pane = self.window.library
        panel = pane.details_panel
        self.assertEqual(panel.findChildren(QAbstractScrollArea), [])
        self.assertTrue(all(isinstance(value, QLabel) for value in panel.fields.values()))
        self.assertTrue(
            panel.fields["Book ID"].textInteractionFlags() & Qt.TextInteractionFlag.TextSelectableByKeyboard
        )
        self.assertGreater(panel.verticalScrollBar().maximum(), 0)
        before = pane.open_book_button.mapTo(self.window, pane.open_book_button.rect().center())
        panel.verticalScrollBar().setValue(panel.verticalScrollBar().maximum())
        self.app.processEvents()
        self.assertEqual(
            pane.open_book_button.mapTo(self.window, pane.open_book_button.rect().center()), before
        )
        self.assertTrue(pane.open_book_button.isVisible())
        self.assertTrue(pane.open_book_button.isEnabled())
        self.assertLess(before.y(), self.window.height())

    def test_draft_token_validation_is_immediate_and_operations_use_applied_token(self):
        self.assertFalse(self.window.library.load_button.isEnabled())
        self.window.library.token.setText("https://soundbooth.app/player/library")
        self.assertIn("website address", self.window.library.token_status.toolTip())
        self.assertTrue(self.window.library.token_status.text().startswith("Invalid cookie:"))
        self.assertEqual(
            self.window.library.token_status.accessibleDescription(),
            self.window.library.token_status.toolTip(),
        )
        self.window.library._load_library()
        self.assertEqual(self.controller.calls, [])
        token = token_fixture()
        self.window.library.token.setText(token)
        self.window.library.settings_dialog.apply()
        self.assertTrue(self.window.library.load_button.isEnabled())
        self.assertIn("Refresh Library to check access", self.window.library.token_status.toolTip())
        self.assertEqual(self.window.library.token_status.text(), "Cookie format looks valid.")
        self.assertEqual(self.window.library.token_status.accessibleName(), "Cookie format looks valid.")
        self.window.library._load_library()
        self.assertEqual(self.controller.calls[-1][1][0], token)
        self.window.library.token.setText("truncated")
        self.window._poll()
        self.assertTrue(self.window.library.load_button.isEnabled())
        self.assertEqual(self.window.library.session_token(), token)
        self.assertNotIn(token, self.window.library.token_status.toolTip())
        self.assertTrue(self.window.library.token_status.text().startswith("Invalid cookie:"))
        self.window.library.token.clear()
        self.assertEqual(self.window.library.token_status.text(), "Paste your session cookie to connect.")
        self.assertIn("Paste your session cookie", self.window.library.token_status.toolTip())
        self.window.show()
        self.app.processEvents()
        dialog = self.window.library.settings_dialog
        dialog.present()
        self.app.processEvents()
        status = self.window.library.token_status.mapTo(
            dialog, self.window.library.token_status.rect().topLeft()
        )
        field = self.window.library.token.mapTo(dialog, self.window.library.token.rect().bottomLeft())
        self.assertEqual(status.x(), field.x())
        self.assertGreater(status.y(), field.y())

    def test_cookie_is_green_only_after_online_verification_of_that_value(self):
        import hashlib
        from PySide6.QtGui import QPalette

        pane = self.window.library
        token = token_fixture()
        pane.token.setText(token)
        pane.settings_dialog.apply()
        self.assertEqual(pane.token_status.text(), "Cookie format looks valid.")
        grey = pane.settings_dialog.palette().color(
            QPalette.ColorGroup.Disabled, QPalette.ColorRole.WindowText
        )
        pane.token.setText("invalid")
        pane.token.setText(token)
        self.assertEqual(pane.token_status.palette().color(QPalette.ColorRole.WindowText), grey)
        fingerprint = hashlib.sha256(token.encode()).hexdigest()
        self.controller.state = replace(self.controller.state, authentication_verified=fingerprint)
        self.window._poll()
        self.assertEqual(pane.token_status.text(), "Cookie verified.")
        green = pane.token_status.palette().color(QPalette.ColorRole.WindowText)
        self.assertNotEqual(grey, green)
        self.assertGreater(green.green(), green.red())
        pane.token.setText(token_fixture("A256GCM"))
        self.assertEqual(pane.token_status.text(), "Cookie format looks valid.")
        self.assertEqual(pane.token_status.palette().color(QPalette.ColorRole.WindowText), grey)
        pane.token.setText(token)
        self.assertEqual(pane.token_status.text(), "Cookie verified.")
        self.controller.state = replace(self.controller.state, authentication_failure=fingerprint)
        self.window._poll()
        self.assertEqual(pane.token_status.text(), "Session expired or rejected. Copy a new cookie.")
        red = pane.token_status.palette().color(QPalette.ColorRole.WindowText)
        self.assertGreater(red.red(), red.green())
        self.assertNotIn(token, pane.token_status.text())
        pane.token.setText(token_fixture("A256GCM"))
        self.assertEqual(pane.token_status.palette().color(QPalette.ColorRole.WindowText), grey)
        pane.token.clear()
        self.assertEqual(pane.token_status.palette().color(QPalette.ColorRole.WindowText), grey)

    def test_application_launch_and_external_stop_exit_cleanly(self):
        import threading
        from soundbooth_backup.gui import launch

        stop = threading.Event()
        stop.set()
        with patch("soundbooth_backup.gui.create_preferences", return_value=None):
            self.assertEqual(launch(Path("/tmp/unused-gui-root"), external_cancel=stop), 0)

    def test_refresh_beside_filter_and_title_stretches_with_resizable_metrics(self):
        self.window.show()
        self.app.processEvents()
        pane = self.window.library
        search = pane.search.mapTo(self.window, pane.search.rect().center())
        button = pane.load_button.mapTo(self.window, pane.load_button.rect().center())
        self.assertLess(abs(search.y() - button.y()), 10)
        self.assertLess(button.x(), search.x())
        self.assertEqual(self.window.library.load_button.text(), "Refresh Library")
        header = self.window.library.table.header()
        self.assertEqual(header.sectionResizeMode(0), header.ResizeMode.Stretch)
        for col in range(1, self.window.library.table.columnCount()):
            self.assertEqual(header.sectionResizeMode(col), header.ResizeMode.Interactive)
            self.window.library.table.setColumnWidth(col, 110 + col * 10)
            self.assertEqual(self.window.library.table.columnWidth(col), 110 + col * 10)

    def test_settings_restore_and_close_preserve_folder_cookie_and_column_widths(self):
        from unittest.mock import Mock
        from soundbooth_backup.preferences import PreferencesStore, PreferencesSession

        with tempfile.TemporaryDirectory() as folder:
            credentials = Mock()
            credentials.load.return_value = token_fixture()
            store = PreferencesStore(Path(folder), credentials)
            store.save("/saved/downloads", [40, 160, 200, 100], None, include_cover=False)
            session = PreferencesSession(store)
            session.restore.result()
            self.window.preferences = session
            self.window._poll_settings()
            self.assertEqual(self.window.library.root_edit.text(), str(Path("/saved/downloads").absolute()))
            self.assertEqual(self.window.library.token.text(), token_fixture())
            self.assertFalse(self.window.library.settings_dialog.applied.include_cover)
            self.assertFalse(self.window.library.settings_dialog.include_cover.isChecked())
            self.assertEqual(self.window.library._wide_widths[0], 40)
            self.assertEqual(self.window.library.table.columnWidth(1), 160)
            self.window.library.root_edit.setText("/tmp/changed-downloads")
            self.window.library.settings_dialog.apply()
            self.window.close()
            self.assertEqual(self.window.library.token.text(), "")
            self.assertEqual(store.load()[0]["download_root"], str(Path("/tmp/changed-downloads").absolute()))
            self.assertIs(store.load()[0]["include_cover_art"], False)
            credentials.save.assert_not_called()  # Clearing the widget on exit does not delete the saved cookie.

    def test_slow_restore_does_not_replace_user_edits(self):
        from concurrent.futures import Future
        from unittest.mock import Mock

        preferences = Mock()
        preferences.restore = Future()
        preferences.poll.return_value = None
        self.window.preferences = preferences
        self.window.library.root_edit.setText("/typed/downloads")
        self.window.library.root_edit.textEdited.emit("/typed/downloads")
        self.window.library.token.setText("user-edit")
        self.window.library.token.textEdited.emit("user-edit")
        preferences.restore.set_result(
            ({"download_root": "/saved/downloads"}, token_fixture(), PreferenceWarnings())
        )
        self.window._poll_settings()
        self.assertEqual(self.window.library.root_edit.text(), "/typed/downloads")
        self.assertEqual(self.window.library.token.text(), "user-edit")

    def test_season_progress_rolls_up_hidden_books_and_failure_has_priority(self):
        rows = (
            BookProgress("a", 8, 8, "published", "Backup complete"),
            BookProgress("b", 3, 10, "running", "build", ("build",)),
        )
        self.controller.state = replace(
            self.controller.state, busy=True, phase="backing up", book_progress=rows
        )
        self.window._poll()
        widgets, indicators = self.window.library._group_progress_widgets[("Series", "Season 1")]
        self.assertEqual((widgets[0].value(), widgets[0].maximum(), widgets[1].text()), (11, 18, "11/18"))
        self.assertEqual(indicators[1].text(), "Encoding")
        self.window.library.table.topLevelItem(0).setExpanded(False)
        self.window.library.search.setText("Alpha")
        self.controller.state = replace(
            self.controller.state,
            book_progress=(
                BookProgress("a", 8, 8, "running", "validate", ("validate",)),
                BookProgress("b", 3, 10, "failed", "Synthetic unavailable chapter"),
            ),
        )
        self.window._poll()
        self.assertEqual(indicators[1].text(), "Failed")
        self.assertTrue(indicators[1].toolTip().startswith("Beta: Synthetic unavailable chapter"))
        self.assertIn("Alpha: validate", indicators[1].toolTip())
        self.assertEqual(widgets[0].value(), 11)
        self.assertEqual(self.window.progress.value(), 11)

    def test_group_rollup_terminal_and_unknown_totals(self):
        from soundbooth_backup.qt_progress import group_progress, progress_indicator

        self.assertIsNone(group_progress([]))
        rows = [("Alpha", BookProgress("a", 8, 8, "published", "Completed")), ("Beta", BookProgress("b"))]
        summary = group_progress(rows)
        self.assertIsNone(summary.total_steps)
        self.assertEqual(summary.completed_steps, 8)
        done = group_progress(
            [(title, BookProgress(row.book_id, 8, 8, "published", "Completed")) for title, row in rows]
        )
        self.assertEqual(
            (done.completed_steps, done.total_steps, progress_indicator(done)[1]), (16, 16, "Completed")
        )
        reused = group_progress(
            [
                (title, BookProgress(row.book_id, 8, 8, "reused", "Reused verified backup"))
                for title, row in rows
            ]
        )
        self.assertEqual(
            (reused.completed_steps, reused.total_steps, progress_indicator(reused)[1]), (16, 16, "Reused")
        )
        mixed = group_progress(
            [("Alpha", BookProgress("a", 8, 8, "reused")), ("Beta", BookProgress("b", 8, 8, "published"))]
        )
        self.assertEqual(progress_indicator(mixed)[1], "Completed")
        failed = group_progress(
            [("Alpha", BookProgress("a", 8, 8, "reused")), ("Beta", BookProgress("b", 3, 8, "failed"))]
        )
        self.assertEqual(progress_indicator(failed)[1], "Failed")

    def test_replacement_menu_is_available_when_primary_backup_is_disabled(self):

        pane = self.window.library
        pane.token.setText(token_fixture())
        pane.settings_dialog.apply()
        self.controller.state = replace(
            self.controller.state,
            local_backups=(
                LocalBackup(
                    self.controller.state.entries[0],
                    manifest=Path("/saved/a/manifest.json"),
                    audiobook=Path("/saved/a.m4b"),
                    status="downloaded",
                ),
            ),
        )
        pane._book_items["a"].setCheckState(0, Qt.CheckState.Checked)
        self.app.processEvents()
        self.window._poll()
        self.assertFalse(pane.backup_action.isEnabled())
        self.assertTrue(pane.backup_button.isEnabled())
        self.assertTrue(pane.replace_action.isEnabled())
        self.assertEqual(pane.replace_action.text(), "Replace Backups 🗑️")
        for removed in ("refresh", "bitrate", "continue_button"):
            self.assertFalse(hasattr(pane, removed))
        with patch("soundbooth_backup.gui_library.LibraryPane._confirm_destructive", return_value=False):
            pane.replace_action.trigger()
        self.assertFalse(any(call[0] == "backup" for call in self.controller.calls))
        pane.backup_button.click()
        self.assertFalse(any(call[0] == "backup" for call in self.controller.calls))
        pane.settings_dialog.include_cover.setChecked(False)
        pane.settings_dialog.apply()
        with patch(
            "soundbooth_backup.gui_library.LibraryPane._confirm_destructive", return_value=True
        ) as question:
            pane.replace_action.trigger()
        self.assertIn("Alpha", question.call_args.args[1])
        self.assertNotIn("Beta", question.call_args.args[1])
        name, args = self.controller.calls[-1]
        self.assertEqual((name, args[1]), ("backup", ["a"]))
        self.assertTrue(args[3].replace_backups)
        self.assertTrue(args[3].no_cover)
        self.assertFalse(pane.settings_dialog.include_cover.isChecked())
        for choice in ("replace_backups", "no_cover", "refresh_sources"):
            self.assertNotIn(choice, args[3].to_dict())
        self.controller.state = replace(self.controller.state, busy=True)
        self.window._poll()
        self.assertFalse(pane.replace_action.isEnabled())
        self.assertFalse(pane.replace_action.isEnabled())

    def test_verify_requires_download_and_unified_backup_can_resume_offline(self):
        pane = self.window.library
        self.controller.state = replace(
            self.controller.state,
            local_backups=(
                LocalBackup(
                    self.controller.state.entries[0],
                    manifest=Path("/saved/a/manifest.json"),
                    run_id="offline",
                    offline=True,
                ),
            ),
        )
        pane._book_items["a"].setCheckState(0, Qt.CheckState.Checked)
        self.app.processEvents()
        self.window._poll()
        self.assertFalse(pane.verify_button.isEnabled())
        self.assertTrue(pane.backup_action.isEnabled())
        self.assertFalse(pane.replace_action.isEnabled())
        pane.backup_button.click()
        self.assertEqual(self.controller.calls[-1][0], "backup")
        self.assertEqual(self.controller.calls[-1][1][0:2], ("", ["a"]))

    def test_native_split_button_routes_primary_and_menu_clicks(self):
        from PySide6.QtCore import QTimer
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QToolButton, QStyleOptionToolButton, QStyle

        pane = self.window.library
        pane.token.setText(token_fixture())
        pane.settings_dialog.apply()
        pane._book_items["b"].setCheckState(0, Qt.CheckState.Checked)
        self.app.processEvents()
        self.window.show()
        self.app.processEvents()
        self.assertIsInstance(pane.backup_button, QToolButton)
        self.assertEqual(pane.backup_button.popupMode(), QToolButton.ToolButtonPopupMode.MenuButtonPopup)
        self.assertIs(pane.backup_button.defaultAction(), pane.backup_action)
        self.assertFalse(hasattr(pane, "backup_arrow"))
        self.assertFalse(hasattr(pane, "backup_split"))
        pane.backup_button.click()
        self.assertEqual(self.controller.calls[-1][0], "backup")
        self.assertEqual(self.controller.calls[-1][1][1], ["b"])
        before = sum(call[0] == "backup" for call in self.controller.calls)
        shown = []
        menu = pane.backup_button.menu()
        menu.aboutToShow.connect(lambda: shown.append(True))
        option = QStyleOptionToolButton()
        pane.backup_button.initStyleOption(option)
        arrow = pane.backup_button.style().subControlRect(
            QStyle.ComplexControl.CC_ToolButton,
            option,
            QStyle.SubControl.SC_ToolButtonMenu,
            pane.backup_button,
        )
        self.assertFalse(arrow.isEmpty())
        QTimer.singleShot(0, menu.close)
        QTest.mouseClick(
            pane.backup_button, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, arrow.center()
        )
        self.assertEqual(shown, [True])
        self.assertEqual(sum(call[0] == "backup" for call in self.controller.calls), before)

    def test_groups_sort_by_show_and_season_but_keep_book_and_catalog_order(self):
        entries = (
            LibraryEntry(id="b", title="Beta", series="beta show", season="Season 1"),
            LibraryEntry(id="z", title="Z comes first", series="Alpha show", season="Season 2"),
            LibraryEntry(id="a1", title="One", series="Alpha show", season="Season 1"),
            LibraryEntry(id="a10", title="Ten", series="Alpha show", season="Season 10"),
            LibraryEntry(id="a", title="A comes second", series="Alpha show", season="Season 2"),
        )
        self.controller.state = replace(self.controller.state, entries=entries)
        self.window._poll()
        tree = self.window.library.table
        groups = [tree.topLevelItem(i) for i in range(tree.topLevelItemCount())]
        self.assertEqual(
            [group.text(0) for group in groups],
            [
                "Alpha show — Season 1",
                "Alpha show — Season 10",
                "Alpha show — Season 2",
                "beta show — Season 1",
            ],
        )
        self.assertEqual(
            [groups[2].child(i).text(0) for i in range(groups[2].childCount())],
            ["Z comes first", "A comes second"],
        )
        self.assertEqual(self.controller.state.entries, entries)

    def test_backup_selection_follows_tree_order_including_filtered_and_collapsed_books(self):
        entries = (
            LibraryEntry(id="z", title="Last show", series="Zulu", season="Season 1", ordinal="1"),
            LibraryEntry(id="ten", title="Episode ten", series="Alpha", season="Season 1", ordinal="10"),
            LibraryEntry(id="next", title="Next season", series="Alpha", season="Season 2", ordinal="1"),
            LibraryEntry(id="two", title="Episode two", series="Alpha", season="Season 1", ordinal="2"),
        )
        self.controller.state = replace(self.controller.state, entries=entries)
        self.window._poll()
        pane = self.window.library
        pane.token.setText(token_fixture())
        pane.settings_dialog.apply()
        pane._check_visible(True)
        pane.search.setText("Episode ten")
        for i in range(pane.table.topLevelItemCount()):
            pane.table.topLevelItem(i).setExpanded(False)
        pane._backup()
        self.assertEqual(self.controller.calls[-1][1][1], ["two", "ten", "next", "z"])
        self.assertEqual(self.controller.state.entries, entries)

    def test_delete_and_replace_confirmations_follow_tree_order(self):
        entries = (
            LibraryEntry(id="ten", title="Episode Ten", series="Example", ordinal="10"),
            LibraryEntry(id="two", title="Episode Two", series="Example", ordinal="2"),
        )
        self.controller.state = replace(
            self.controller.state,
            entries=entries,
            local_backups=tuple(
                LocalBackup(entry, audiobook=Path("/synthetic") / (entry.id + ".m4b")) for entry in entries
            ),
        )
        self.window._poll()
        pane = self.window.library
        pane._check_visible(True)
        pane.search.setText("Episode Ten")
        with patch.object(pane, "_confirm_destructive", return_value=True) as confirm:
            pane._delete_selected()
        self.assertEqual(self.controller.calls[-1][1][0], ["two", "ten"])
        text = confirm.call_args.args[1]
        self.assertLess(text.index("Episode Two"), text.index("Episode Ten"))
        with (
            patch.object(pane, "_confirm_destructive", return_value=True) as confirm,
            patch.object(pane, "_backup") as backup,
        ):
            pane._replace_backups()
        text = confirm.call_args.args[1]
        self.assertLess(text.index("Episode Two"), text.index("Episode Ten"))
        backup.assert_called_once_with(replace_existing=True)
        self.assertEqual(self.controller.state.entries, entries)

    def test_group_download_status_precedes_verification_but_failure_still_wins(self):
        from soundbooth_backup.qt_progress import group_progress, progress_indicator

        rows = [
            ("First", BookProgress("a", 2, 8, "running", "verify", ("verify",))),
            ("Second", BookProgress("b", 2, 8, "running", "download", ("download",))),
        ]
        self.assertEqual(progress_indicator(group_progress(rows))[1], "Downloading")
        rows.append(("Third", BookProgress("c", 2, 8, "failed", "Unavailable")))
        self.assertEqual(progress_indicator(group_progress(rows))[1], "Failed")
