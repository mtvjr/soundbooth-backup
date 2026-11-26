"""Native, searchable viewer for the bundled offline attribution snapshot."""

from PySide6.QtCore import Qt, QSortFilterProxyModel
from PySide6.QtGui import QDesktopServices, QStandardItem, QStandardItemModel
from PySide6.QtCore import QUrl
from PySide6.QtWidgets import (
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QTableView,
    QAbstractItemView,
    QHeaderView,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from .attributions import AttributionLibrary
from .gui_windows import UtilityWindow

_COMPONENT_ROLE = int(Qt.ItemDataRole.UserRole) + 1
_SEARCH_ROLE = _COMPONENT_ROLE + 1


class ThirdPartyNoticesWindow(UtilityWindow):
    def __init__(self, parent=None, library: AttributionLibrary | None = None):
        super().__init__("Third-party notices", parent)
        self.library = library
        layout = QVBoxLayout(self)
        splitter = QSplitter()
        left = QWidget()
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(0, 0, 0, 0)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Find a component or license")
        self.search.setAccessibleName("Search third-party notices")
        left_layout.addWidget(self.search)
        self.components = QTableView()
        self.components.setAccessibleName("Third-party components")
        self.components.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.components.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.components.setAlternatingRowColors(True)
        self.components.setShowGrid(False)
        self.components.setWordWrap(False)
        self.components.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.components.verticalHeader().hide()
        self.components.verticalHeader().setDefaultSectionSize(self.components.fontMetrics().height() + 14)
        self.model = QStandardItemModel(self)
        self.model.setHorizontalHeaderLabels(["Component", "Version"])
        self.proxy = QSortFilterProxyModel(self)
        self.proxy.setSourceModel(self.model)
        self.proxy.setFilterCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self.proxy.setFilterRole(_SEARCH_ROLE)
        self.components.setModel(self.proxy)
        self.components.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.components.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.components.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
        left_layout.addWidget(self.components)
        splitter.addWidget(left)
        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(0, 0, 0, 0)
        self.summary = QLabel()
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        self.summary.setWordWrap(True)
        self.summary.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse | Qt.TextInteractionFlag.TextSelectableByKeyboard
        )
        self.summary.setAccessibleName("Component information")
        right_layout.addWidget(self.summary)
        links = QHBoxLayout()
        self.project = QPushButton("Project website")
        self.source = QPushButton("Source information")
        self.project.setEnabled(False)
        self.source.setEnabled(False)
        self.project.clicked.connect(lambda: self._open_link("project_url"))
        self.source.clicked.connect(lambda: self._open_link("source_url"))
        links.addWidget(self.project)
        links.addWidget(self.source)
        links.addStretch()
        right_layout.addLayout(links)
        self.text = QPlainTextEdit()
        self.text.setReadOnly(True)
        self.text.setTabChangesFocus(True)
        self.text.setAccessibleName("License and notice text")
        right_layout.addWidget(self.text)
        splitter.addWidget(right)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([350, 650])
        layout.addWidget(splitter, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.close)
        layout.addWidget(buttons)
        self.search.textChanged.connect(self._filter)
        self.components.selectionModel().currentChanged.connect(self._show_component)
        self.resize(1040, 650)

    def present(self):
        try:
            if self.library is None:
                self.library = AttributionLibrary()
            if not self.model.rowCount():
                self._populate()
        except (OSError, ValueError):
            self.summary.setText("Third-party notices could not be read.")
        super().present()

    def _populate(self):
        assert self.library is not None
        for component in self.library.components:
            item = QStandardItem(component.name)
            version = QStandardItem(component.version)
            tooltip = f"{component.name} {component.version}\n{component.license_expression}"
            item.setToolTip(tooltip)
            version.setToolTip(tooltip)
            item.setData(component.id, _COMPONENT_ROLE)
            item.setData(f"{component.name} {component.version} {component.license_expression}", _SEARCH_ROLE)
            self.model.appendRow([item, version])
        self.components.resizeColumnToContents(1)
        self._select_first()

    def _filter(self, value):
        self.proxy.setFilterFixedString(value)
        self._select_first()

    def _select_first(self):
        index = self.proxy.index(0, 0)
        if index == self.components.currentIndex():
            self._show_component()
        else:
            self.components.setCurrentIndex(index)

    def _current_component(self):
        if self.library is None:
            return None
        component_id = self.components.currentIndex().siblingAtColumn(0).data(_COMPONENT_ROLE)
        return next(
            (component for component in self.library.components if component.id == component_id), None
        )

    def _show_component(self, *_):
        component = self._current_component()
        self.project.setEnabled(bool(component and component.project_url))
        self.source.setEnabled(bool(component and component.source_url))
        if component is None or self.library is None:
            self.summary.setText("No matching components.")
            self.text.clear()
            return
        lines = [component.name, f"Version: {component.version}", f"License: {component.license_expression}"]
        if component.author:
            lines.append(f"Author: {component.author}")
        self.summary.setText("\n".join(lines))
        try:
            self.text.setPlainText(self.library.component_text(component))
        except (OSError, ValueError):
            self.text.setPlainText("This component’s license text could not be read.")

    def _open_link(self, field):
        component = self._current_component()
        if component:
            value = getattr(component, field)
            if value:
                QDesktopServices.openUrl(QUrl(value))
