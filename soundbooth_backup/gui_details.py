"""A single scrolling metadata inspector built from standard Qt labels."""

from PySide6.QtCore import Qt, QBuffer, QIODevice
from PySide6.QtGui import QImageReader, QPalette, QPixmap
from PySide6.QtWidgets import QFrame, QGridLayout, QLabel, QScrollArea, QSizePolicy, QVBoxLayout, QWidget


class MetadataPanel(QScrollArea):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setAccessibleName("Book information")
        content = QWidget()
        self.content_layout = QVBoxLayout(content)
        self.heading = self._label("Book details")
        font = self.heading.font()
        font.setBold(True)
        self.heading.setFont(font)
        self.cover = self._label("Select a book to view its cover")
        self.cover.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.cover.setFixedHeight(180)
        self.content_layout.addWidget(self.heading)
        self.content_layout.addWidget(self.cover)
        self.body = QWidget()
        self.content_layout.addWidget(self.body)
        self.content_layout.addStretch()
        self.fields: dict[str, QLabel] = {}
        self._structure = None
        self._cover_data = None
        self.setWidget(content)

    @staticmethod
    def _label(text):
        label = QLabel(text)
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setWordWrap(True)
        label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse | Qt.TextInteractionFlag.TextSelectableByKeyboard
        )
        label.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        return label

    def _section(self, layout, title, rows):
        heading = self._label(title)
        font = heading.font()
        font.setBold(True)
        heading.setFont(font)
        heading.setTextInteractionFlags(Qt.TextInteractionFlag.NoTextInteraction)
        heading.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        layout.addSpacing(12)
        layout.addWidget(heading)
        grid = QGridLayout()
        grid.setColumnStretch(1, 1)
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(5)
        for i, (name, text) in enumerate(rows):
            caption = QLabel(name)
            caption.setTextFormat(Qt.TextFormat.PlainText)
            caption.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
            value = self._label(text)
            value.setAlignment(
                (Qt.AlignmentFlag.AlignLeft if "\n" in text else Qt.AlignmentFlag.AlignRight)
                | Qt.AlignmentFlag.AlignTop
            )
            value.setAccessibleName(name)
            caption.setBuddy(value)
            grid.addWidget(caption, i * 2, 0)
            grid.addWidget(value, i * 2, 1)
            separator = QFrame()
            separator.setFrameShape(QFrame.Shape.HLine)
            separator.setForegroundRole(QPalette.ColorRole.Mid)
            grid.addWidget(separator, i * 2 + 1, 0, 1, 2)
            self.fields[name] = value
        layout.addLayout(grid)

    def show_metadata(self, title, information, description, chapters, identifiers, cover, notice=""):
        self.heading.setText(title)
        structure = (
            title,
            tuple(name for name, _ in information),
            bool(description),
            tuple(name for name, _ in chapters),
            tuple(name for name, _ in identifiers),
        )
        if structure == self._structure:
            for name, text in [*information, *chapters, *identifiers]:
                if self.fields[name].text() != text:
                    self.fields[name].setText(text)
            if description and self.fields["Description"].text() != description:
                self.fields["Description"].setText(description)
            status = self.fields["Status"]
            if status.text() != notice:
                status.setText(notice)
            status.setVisible(bool(notice))
            if cover != self._cover_data:
                self._update_cover(cover, bool(information))
            return
        self._structure = structure
        old = self.body
        self.content_layout.removeWidget(old)
        old.hide()
        old.deleteLater()
        self.body = QWidget()
        layout = QVBoxLayout(self.body)
        layout.setContentsMargins(0, 0, 0, 0)
        self.fields = {}
        if information:
            self._section(layout, "Information", information)
        if description:
            self._section(layout, "Description", [])
            value = self._label(description)
            value.setAccessibleName("Description")
            layout.addWidget(value)
            self.fields["Description"] = value
        if chapters:
            self._section(layout, "Chapters", chapters)
        if identifiers:
            self._section(layout, "Identifiers", identifiers)
        value = self._label(notice)
        value.setAccessibleName("Metadata status")
        value.setVisible(bool(notice))
        layout.addWidget(value)
        self.fields["Status"] = value
        self.content_layout.insertWidget(2, self.body)
        self._update_cover(cover, bool(information))

    def _update_cover(self, cover, information):
        self._cover_data = cover
        self.cover.clear()
        self.cover.setText("No cover available" if information else "Select a book to view its cover")
        if cover:
            self._show_cover(cover)

    def _show_cover(self, data):
        buffer = QBuffer()
        buffer.setData(data)
        buffer.open(QIODevice.OpenModeFlag.ReadOnly)
        reader = QImageReader(buffer)
        size = reader.size()
        if size.isValid() and size.width() * size.height() <= 16_000_000:
            reader.setScaledSize(size.scaled(240, 180, Qt.AspectRatioMode.KeepAspectRatio))
            image = reader.read()
            if not image.isNull():
                self.cover.setPixmap(QPixmap.fromImage(image))
            else:
                self.cover.setText("Cover image could not be displayed")
        else:
            self.cover.setText("Cover image is invalid or too large")
        buffer.close()
