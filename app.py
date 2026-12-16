from __future__ import annotations

import re
import sys
import threading
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import (
    QEvent, QItemSelectionModel, QObject, QPoint, QSettings, QThread, QTimer, QUrl, Qt, Signal, Slot,
)
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QFileDialog, QFrame, QGridLayout, QHBoxLayout, QHeaderView,
    QLabel, QLineEdit, QMainWindow, QMessageBox, QProgressBar, QPushButton,
    QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from capture import CaptureDialog
from downloader import (
    DownloadOptions, DownloadQueue, DownloadReport, ItemUpdate, Listing, classify,
    download_listing, download_video, is_web_url, list_audio_tracks, list_entries,
    matches_search, move_items, move_to_position, youtube_playlist_id,
)

STATE_TEXT = {
    "queued": "Ожидает",
    "downloading": "Загрузка",
    "done": "Готово",
    "skipped": "Уже скачано",
    "failed": "Ошибка",
    "cancelled": "Отменено",
}


SETTINGS_NAME = "UniversalVideoDownloader"


def saved_folder() -> str:
    """The download folder the user chose last time (stored in the user's settings)."""
    return str(QSettings(SETTINGS_NAME, SETTINGS_NAME).value("last_folder", "") or "")


def remember_folder(path: str) -> None:
    settings = QSettings(SETTINGS_NAME, SETTINGS_NAME)
    settings.setValue("last_folder", path)
    settings.sync()


class AnalyzeWorker(QObject):
    succeeded = Signal(list)
    failed = Signal(str)
    finished = Signal()

    def __init__(self, url: str) -> None:
        super().__init__()
        self.url = url

    @Slot()
    def run(self) -> None:
        try:
            self.succeeded.emit(list_audio_tracks(self.url))
        except Exception as exc:
            self.failed.emit(str(exc))
        finally:
            self.finished.emit()


class ListWorker(QObject):
    succeeded = Signal(object)
    failed = Signal(str)
    finished = Signal()

    def __init__(self, url: str) -> None:
        super().__init__()
        self.url = url

    @Slot()
    def run(self) -> None:
        try:
            self.succeeded.emit(list_entries(self.url))
        except Exception as exc:
            self.failed.emit(str(exc))
        finally:
            self.finished.emit()


@dataclass
class Job:
    url: str
    options: DownloadOptions
    listing: Listing | None = None
    queue: DownloadQueue | None = None   # the ticked videos of a list, in download order


class DownloadWorker(QObject):
    item_updated = Signal(object)
    succeeded = Signal(object)
    failed = Signal(str)
    finished = Signal()

    def __init__(self, job: Job, stop: threading.Event) -> None:
        super().__init__()
        self.job = job
        self.stop = stop

    @Slot()
    def run(self) -> None:
        try:
            if self.job.listing is None or self.job.queue is None:
                report: DownloadReport = download_video(
                    self.job.url, self.job.options, self.stop, self.item_updated.emit)
            else:
                report = download_listing(
                    self.job.listing, self.job.queue, self.job.options, self.stop,
                    self.item_updated.emit)
            self.succeeded.emit(report)
        except Exception as exc:
            self.failed.emit(str(exc))
        finally:
            self.finished.emit()


class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("Universal Video Downloader")
        self.stop = threading.Event()
        self._busy = False
        self._job_is_list = False
        self._listing: Listing | None = None
        self._listing_request = ""
        self._order: list[int] = []          # entry numbers in list order = queue order
        self._rows: dict[int, int] = {}      # entry number -> table row
        self._percent: dict[int, float] = {}
        self._states: dict[int, str] = {}
        self._queue: DownloadQueue | None = None
        # Mouse state for clicks and drags in the list (see _viewport_event)
        self._press_row: int | None = None
        self._press_pos = QPoint()
        self._press_col0 = False
        self._press_was_selected = False
        self._dragging = False
        self._dragged: set[int] = set()
        self.thread: QThread | None = None
        self.worker: DownloadWorker | None = None
        self.list_thread: QThread | None = None
        self.lister: ListWorker | None = None
        self.analysis_thread: QThread | None = None
        self.analyzer: AnalyzeWorker | None = None
        self.captured_headers: dict[str, str] = {}
        self.capture_page_url = ""
        # The extra-audio box's own state, remembered while audio-only mode forces it on.
        self._extra_audio_before_audio_only = False
        self._ui()
        self._refresh_controls()
        self.adjustSize()

    # --- layout -------------------------------------------------------------

    def _ui(self) -> None:
        panel = QWidget()
        root = QVBoxLayout(panel)
        root.setContentsMargins(20, 18, 20, 16)
        root.setSpacing(8)

        title = QLabel("Скачать видео")
        title.setStyleSheet("font-size: 20px; font-weight: 600;")
        root.addWidget(title)
        notice = QLabel("Только для видео, которое вам разрешено скачивать. "
                        "DRM и защищённые потоки не поддерживаются.")
        notice.setWordWrap(True)
        notice.setStyleSheet("color: #777;")
        root.addWidget(notice)

        source = QHBoxLayout()
        self.url = QLineEdit()
        self.url.setPlaceholderText("Ссылка на видео, плейлист или канал YouTube, либо .m3u8 / .mpd")
        self.url.returnPressed.connect(self.start)
        self.url.textChanged.connect(self._on_url_changed)
        self.check_button = QPushButton("Показать видео")
        self.check_button.clicked.connect(self.load_list)
        source.addWidget(self.url, 1)
        source.addWidget(self.check_button)
        root.addLayout(source)
        self.capture_button = QPushButton("Перехватить поток в браузере…")
        self.capture_button.clicked.connect(self.open_capture)
        root.addWidget(self.capture_button, 0, Qt.AlignmentFlag.AlignLeft)

        self.kind_label = QLabel()
        self.kind_label.setStyleSheet("color: #555;")
        root.addWidget(self.kind_label)
        self.playlist_check = QCheckBox("Скачать весь плейлист, в который входит это видео")
        self.playlist_check.setVisible(False)
        self.playlist_check.toggled.connect(lambda _checked: self._on_url_changed(self.url.text()))
        root.addWidget(self.playlist_check)

        # Search by title: hides the videos that do not match. Shown only together with a list.
        self.search_bar = QWidget()
        search_row = QHBoxLayout(self.search_bar)
        search_row.setContentsMargins(0, 0, 0, 0)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Поиск по названию в списке")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self._apply_filter)
        self.search_count = QLabel()
        search_row.addWidget(self.search, 1)
        search_row.addWidget(self.search_count)
        self.search_bar.setVisible(False)
        root.addWidget(self.search_bar)
        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["", "№", "Название", "Статус", "Прогресс"])
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        # Explorer-like selection: Shift for a range, Ctrl for single rows, whole rows at a time.
        self.table.setSelectionMode(QTableWidget.SelectionMode.ExtendedSelection)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.viewport().installEventFilter(self)
        # Thin line that shows where a dragged video will land.
        self._drop_line = QFrame(self.table.viewport())
        self._drop_line.setStyleSheet("background: #3478f6;")
        self._drop_line.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self._drop_line.hide()
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.table.setColumnWidth(0, 36)
        self.table.setColumnWidth(1, 48)
        self.table.setColumnWidth(3, 120)
        self.table.setColumnWidth(4, 150)
        self.table.itemChanged.connect(lambda _item: self._recount_selection())
        self.table.setVisible(False)
        root.addWidget(self.table, 1)

        self.list_bar = QWidget()
        list_row = QHBoxLayout(self.list_bar)
        list_row.setContentsMargins(0, 0, 0, 0)
        self.select_all = QPushButton("Выбрать все")
        self.select_all.clicked.connect(lambda: self._set_all_checked(True))
        self.select_none = QPushButton("Снять все")
        self.select_none.clicked.connect(lambda: self._set_all_checked(False))
        self.order_label = QLabel("Порядок:")
        self.order_label.setToolTip("Видео качаются по одному, сверху вниз. Порядок меняется перетаскиванием "
                                    "строки за любую колонку, кроме галочки, или кнопками. "
                                    "Можно менять и во время загрузки.")
        self.move_top = QPushButton("Наверх")
        self.move_top.setToolTip("Выделенные видео качаются раньше остальных")
        self.move_up = QPushButton("Вверх")
        self.move_down = QPushButton("Вниз")
        self.move_top.clicked.connect(lambda: self._move("top"))
        self.move_up.clicked.connect(lambda: self._move("up"))
        self.move_down.clicked.connect(lambda: self._move("down"))
        self.selection_label = QLabel()
        list_row.addWidget(self.select_all)
        list_row.addWidget(self.select_none)
        list_row.addSpacing(16)
        list_row.addWidget(self.order_label)
        list_row.addWidget(self.move_top)
        list_row.addWidget(self.move_up)
        list_row.addWidget(self.move_down)
        list_row.addStretch(1)
        list_row.addWidget(self.selection_label)
        self.list_bar.setVisible(False)
        root.addWidget(self.list_bar)

        self.audio_only = QCheckBox("Скачать только аудио, без видео")
        self.audio_only.toggled.connect(self._on_audio_only_toggled)

        grid = QGridLayout()
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(4)
        self.quality = QComboBox()
        self.quality.addItem("Максимальное", None)
        for label, height in (("4K (2160p)", 2160), ("2K (1440p)", 1440),
                              ("Full HD (1080p)", 1080), ("HD (720p)", 720),
                              ("480p", 480), ("360p", 360)):
            self.quality.addItem(label, height)
        self.container = QComboBox()
        self.container.addItem("MP4", "mp4")
        self.container.addItem("MKV", "mkv")
        self.container.addItem("WebM", "webm")
        audio_row = QHBoxLayout()
        self.audio = QComboBox()
        self.audio.addItem("Автоматически (лучшая дорожка)", None)
        self.analyze_button = QPushButton("Найти озвучки")
        self.analyze_button.clicked.connect(self.analyze)
        audio_row.addWidget(self.audio, 1)
        audio_row.addWidget(self.analyze_button)
        # Off by default: only the video is saved. Audio-only mode forces it on.
        self.extra_audio_check = QCheckBox("Дополнительно скачать аудио")
        self.extra_audio_check.setToolTip("Рядом с видео сохранить отдельный файл с аудио. "
                                          "В режиме «только аудио» включена всегда.")
        self.extra_audio_check.toggled.connect(lambda _checked: self._refresh_controls())
        # The source's own audio comes first; it is saved without re-encoding.
        self.extra_audio = QComboBox()
        self.extra_audio.addItem("Исходный M4A (AAC), как есть", "source-m4a")
        self.extra_audio.addItem("Исходный WebM (Opus), как есть", "source-webm")
        self.extra_audio.addItem("MP3, 320 kbps (перекодирование)", "mp3")
        self.extra_audio.addItem("FLAC, без потерь (перекодирование)", "flac")

        grid.addWidget(QLabel("Качество"), 0, 0)
        grid.addWidget(self.quality, 1, 0)
        grid.addWidget(QLabel("Контейнер"), 0, 1)
        grid.addWidget(self.container, 1, 1)
        grid.addWidget(QLabel("Озвучка"), 0, 2)
        grid.addLayout(audio_row, 1, 2)
        # Row order: quality and container, audio-only switch, extra audio format, extra audio switch.
        grid.addWidget(self.audio_only, 2, 0, 1, 3)
        grid.addWidget(self.extra_audio, 3, 0)
        grid.addWidget(self.extra_audio_check, 4, 0)
        grid.setColumnStretch(2, 1)
        root.addLayout(grid)

        folder_row = QHBoxLayout()
        folder_row.addWidget(QLabel("Папка"))
        self.folder = QLineEdit(saved_folder() or str(Path.home() / "Downloads"))
        self.folder.editingFinished.connect(self._save_folder)
        self.pick = QPushButton("Выбрать…")
        self.pick.clicked.connect(self.choose_folder)
        self.open_folder = QPushButton("Открыть")
        self.open_folder.setToolTip("Открыть папку для сохранения в проводнике")
        self.open_folder.clicked.connect(self.show_folder)
        folder_row.addWidget(self.folder, 1)
        folder_row.addWidget(self.pick)
        folder_row.addWidget(self.open_folder)
        root.addLayout(folder_row)

        self.bar = QProgressBar()
        self.bar.setRange(0, 1000)
        self.bar.setTextVisible(False)
        root.addWidget(self.bar)
        statuses = QHBoxLayout()
        self.status = QLabel("Вставьте ссылку и нажмите «Скачать» или «Показать видео»")
        self.details = QLabel()
        statuses.addWidget(self.status, 1)
        statuses.addWidget(self.details)
        root.addLayout(statuses)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self.cancel = QPushButton("Отмена")
        self.cancel.clicked.connect(self.cancel_download)
        self.download = QPushButton("Скачать")
        self.download.setDefault(True)
        self.download.clicked.connect(self.start)
        buttons.addWidget(self.cancel)
        buttons.addWidget(self.download)
        root.addLayout(buttons)

        self.setCentralWidget(panel)
        self.setMinimumWidth(760)
        self.url.setFocus()

    def _fit_window(self) -> None:
        """Shrink to the content, or grow to fit the video list, so no blank space is left."""
        self.adjustSize()
        if self.table.isVisible() and self.height() < 720:
            self.resize(self.width(), 720)

    # --- mode and state ------------------------------------------------------

    def _mode(self) -> str:
        """'list' for a playlist or channel (or a video inside one, ticked), 'web' or 'single'."""
        text = self.url.text().strip()
        kind = classify(text)
        if kind in {"channel", "playlist"}:
            return "list"
        if kind == "video" and self.playlist_check.isChecked() and youtube_playlist_id(text):
            return "list"
        return "web" if kind == "web" else "single"

    def _on_url_changed(self, text: str) -> None:
        text = text.strip()
        kind = classify(text) if text else ""
        has_list = bool(youtube_playlist_id(text)) if text else False
        # Only a video that sits inside a playlist gets the box. A playlist or channel link is already a list.
        video_in_list = kind == "video" and has_list
        self.playlist_check.setVisible(video_in_list)
        if not video_in_list:
            self.playlist_check.setChecked(False)
        self._reset_listing()
        self._refresh_controls()

    def _reset_listing(self) -> None:
        self._listing = None
        self._listing_request = ""
        self._order = []
        self._states = {}
        self._percent = {}
        self.table.setRowCount(0)
        self._rows = {}
        self.table.setVisible(False)
        self.search.clear()  # a new list starts with no search; _apply_filter ignores it while _listing is None
        self.search_bar.setVisible(False)
        self.list_bar.setVisible(False)
        self._fit_window()

    def _update_kind_label(self) -> None:
        text = self.url.text().strip()
        kind = classify(text) if text else ""
        if kind == "channel":
            label = "Канал YouTube"
        elif kind == "playlist" or (kind == "video" and self.playlist_check.isChecked()):
            label = "Плейлист YouTube"
        elif kind == "video":
            label = "Видео YouTube"
        elif kind == "web":
            label = "Прямая ссылка или поток" if text else ""
        else:
            label = ""
        if self._listing is not None and self._listing_request == text:
            label += f" · найдено видео: {len(self._listing.entries)}"
        elif self._mode() == "list" and label:
            label += " · нажмите «Показать видео», чтобы выбрать, что качать"
        self.kind_label.setText(label)

    def _on_audio_only_toggled(self, checked: bool) -> None:
        """Audio-only mode needs an audio file, so the extra-audio box is forced on while it is ticked.

        The box's own state is remembered and restored when audio-only mode is turned off.
        """
        if checked:
            self._extra_audio_before_audio_only = self.extra_audio_check.isChecked()
            self.extra_audio_check.setChecked(True)
        else:
            self.extra_audio_check.setChecked(self._extra_audio_before_audio_only)
        self._refresh_controls()

    def _refresh_controls(self) -> None:
        idle = not self._busy and self.list_thread is None
        text = self.url.text().strip()
        mode = self._mode()
        self.url.setEnabled(idle)
        self.playlist_check.setEnabled(idle and classify(text) == "video")
        self.check_button.setEnabled(idle and mode == "list")
        # The list stays open during a download so its order can still be changed.
        self.table.setEnabled(self.list_thread is None)
        self._set_checkboxes_editable(not self._busy)
        self.select_all.setEnabled(idle)
        self.select_none.setEnabled(idle)
        for button in (self.move_top, self.move_up, self.move_down):
            # The order cannot change while a search hides some rows.
            button.setEnabled(self.list_thread is None and not self._searching())
        self.folder.setEnabled(idle)
        self.pick.setEnabled(idle)
        audio_only = self.audio_only.isChecked()
        self.quality.setEnabled(idle and not audio_only)
        self.container.setEnabled(idle and not audio_only)
        self.extra_audio_check.setEnabled(idle and not audio_only)  # forced on in audio-only mode
        self.extra_audio.setEnabled(idle and self.extra_audio_check.isChecked())
        self.audio.setEnabled(idle and mode == "single" and not audio_only)
        self.analyze_button.setEnabled(idle and mode in {"single", "web"} and not audio_only)
        self.capture_button.setEnabled(idle)
        self.download.setEnabled(idle and bool(text))
        self.cancel.setEnabled(self._busy)
        self._update_kind_label()
        self._recount_selection()

    def selected_audio_id(self) -> str | None:
        value = self.audio.currentData()
        return str(value) if value else None

    def selected_extra_audio(self) -> str | None:
        """The format of the extra audio file, or None when only the video is wanted.

        Audio-only mode always has a format, even if the box was changed in code.
        """
        if not (self.audio_only.isChecked() or self.extra_audio_check.isChecked()):
            return None
        return self.extra_audio.currentData()

    def choose_folder(self) -> None:
        value = QFileDialog.getExistingDirectory(self, "Папка для сохранения", self.folder.text())
        if value:
            self.folder.setText(value)
            self._save_folder()

    def show_folder(self) -> None:
        """Open the download folder in Explorer; it is created first if it does not exist yet."""
        text = self.folder.text().strip()
        if not text:
            QMessageBox.information(self, "Папка не выбрана", "Сначала выберите папку для сохранения.")
            return
        path = Path(text).expanduser()
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            QMessageBox.critical(self, "Ошибка папки", str(exc))
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))

    def _save_folder(self) -> None:
        text = self.folder.text().strip()
        if text:
            remember_folder(text)

    # --- choosing videos from a list -----------------------------------------

    @Slot()
    def load_list(self) -> None:
        if self._busy or self.list_thread is not None:
            return
        url = self.url.text().strip()
        self.status.setText("Получение списка видео…")
        self._listing_request = url
        self.list_thread = QThread(self)
        self.lister = ListWorker(url)
        self.lister.moveToThread(self.list_thread)
        self.list_thread.started.connect(self.lister.run)
        self.lister.succeeded.connect(self.on_listing)
        self.lister.failed.connect(self.on_listing_error)
        self.lister.finished.connect(self.list_thread.quit)
        self.lister.finished.connect(self.lister.deleteLater)
        self.list_thread.finished.connect(self.list_thread.deleteLater)
        self.list_thread.finished.connect(self._listing_finished)
        self._refresh_controls()
        self.list_thread.start()

    @Slot(object)
    def on_listing(self, listing: Listing) -> None:
        if self.url.text().strip() != self._listing_request:
            return  # the link was changed while the list was loading
        self._listing = listing
        self._fill_table(listing)
        self.status.setText(f"Найдено видео: {len(listing.entries)}. Отметьте нужные и нажмите «Скачать».")
        self._refresh_controls()
        self._fit_window()

    @Slot(str)
    def on_listing_error(self, error: str) -> None:
        self.status.setText("Не удалось получить список")
        QMessageBox.critical(self, "Ошибка", error)

    @Slot()
    def _listing_finished(self) -> None:
        self.list_thread = None
        self.lister = None
        self._refresh_controls()

    def _fill_table(self, listing: Listing) -> None:
        self._order = [entry.number for entry in listing.entries]
        self._states = {}
        self._percent = {}
        self._draw_table({})

    def _checkbox_flags(self) -> Qt.ItemFlag:
        if self._busy:
            return Qt.ItemFlag.ItemIsEnabled
        return Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable

    def _set_checkboxes_editable(self, editable: bool) -> None:
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 0)
            if item is not None:
                item.setFlags(Qt.ItemFlag.ItemIsEnabled
                              | (Qt.ItemFlag.ItemIsUserCheckable if editable else Qt.ItemFlag.NoItemFlags))

    def _draw_table(self, checked: dict[int, bool]) -> None:
        """Draw the list in `self._order`, keeping each video's checkbox, status and progress."""
        by_number = {entry.number: entry for entry in self._listing.entries}
        self.table.setRowCount(0)
        self.table.setRowCount(len(self._order))
        self._rows = {}
        for row, number in enumerate(self._order):
            entry = by_number[number]
            check = QTableWidgetItem()
            check.setFlags(self._checkbox_flags())
            is_checked = checked.get(number, True)
            check.setCheckState(Qt.CheckState.Checked if is_checked else Qt.CheckState.Unchecked)
            self.table.setItem(row, 0, check)
            self.table.setItem(row, 1, QTableWidgetItem(str(entry.number)))
            self.table.setItem(row, 2, QTableWidgetItem(entry.title))
            self.table.setItem(row, 3, QTableWidgetItem(""))
            bar = QProgressBar()
            bar.setRange(0, 100)
            bar.setValue(0)
            bar.setTextVisible(False)
            self.table.setCellWidget(row, 4, bar)
            self._rows[number] = row
        for number, state in self._states.items():
            self._set_row(number, state, self._percent.get(number, 0.0))
        self.table.setVisible(True)
        self.list_bar.setVisible(True)
        self.search_bar.setVisible(True)
        self._apply_filter()  # the rows were rebuilt, so the current search is applied again
        self._recount_selection()

    def eventFilter(self, obj, event):  # type: ignore[no-untyped-def]
        if obj is self.table.viewport() and self._viewport_event(event):
            return True
        return super().eventFilter(obj, event)

    def _viewport_event(self, event) -> bool:
        """Plain clicks select, a click on the checkbox column toggles it, and dragging moves rows.

        Shift and Ctrl selection is left to the table itself.
        """
        kind = event.type()
        if kind == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
            return self._press(event)
        if self._press_row is None:
            return False
        if kind == QEvent.Type.MouseMove:
            self._drag_move(event.position().toPoint())
            return True
        if kind == QEvent.Type.MouseButtonRelease and event.button() == Qt.MouseButton.LeftButton:
            self._release(event.position().toPoint())
            return True
        return False

    def _press(self, event) -> bool:
        modifiers = Qt.KeyboardModifier.ShiftModifier | Qt.KeyboardModifier.ControlModifier
        if self._listing is None or event.modifiers() & modifiers:
            return False
        pos = event.position().toPoint()
        index = self.table.indexAt(pos)
        if not index.isValid():
            return False
        row = index.row()
        self._press_row = row
        self._press_pos = pos
        self._press_col0 = index.column() == 0
        self._press_was_selected = row in self._selected_rows()
        self._dragging = False
        self.table.setFocus()
        if not self._press_col0 and not self._press_was_selected:
            self._select_rows({row})
        return True

    def _drag_move(self, pos) -> None:
        if self._searching():
            return  # the order is fixed while a search hides some rows
        if not self._dragging:
            if (pos - self._press_pos).manhattanLength() < QApplication.startDragDistance():
                return
            self._dragging = True
            if self._press_row not in self._selected_rows():
                self._select_rows({self._press_row})
            self._dragged = {self._order[row] for row in self._selected_rows() if row < len(self._order)}
            self.table.viewport().setCursor(Qt.CursorShape.ClosedHandCursor)
        self._show_drop_line(self._boundary_at(pos))

    def _release(self, pos) -> None:
        if self._dragging:
            self._drop_line.hide()
            self.table.viewport().unsetCursor()
            self._apply_drop(self._dragged, self._boundary_at(pos))
        elif self._press_col0:
            self._toggle_checkbox(self._press_row)
        elif self._press_was_selected:
            self._select_rows({self._press_row})  # a plain click narrows a selection to this row
        self._press_row = None
        self._dragging = False
        self._dragged = set()

    def _boundary_at(self, pos) -> int:
        """Index in the order that a drop at this point goes in front of (len = at the end)."""
        count = self.table.rowCount()
        row = self.table.rowAt(pos.y())
        if row < 0:
            return 0 if pos.y() < 0 else count
        rect = self.table.visualRect(self.table.model().index(row, 0))
        return row if pos.y() < rect.center().y() else row + 1

    def _show_drop_line(self, boundary: int) -> None:
        count = self.table.rowCount()
        if count == 0:
            return
        if boundary < count:
            y = self.table.rowViewportPosition(boundary)
        else:
            y = self.table.rowViewportPosition(count - 1) + self.table.rowHeight(count - 1)
        self._drop_line.setGeometry(0, y - 1, self.table.viewport().width(), 3)
        self._drop_line.show()
        self._drop_line.raise_()

    def _apply_drop(self, picked: set[int], position: int) -> None:
        if self._listing is None or self.list_thread is not None or not picked:
            return
        self._apply_order(move_to_position(self._order, picked, position), picked)

    def _select_rows(self, rows: set[int]) -> None:
        self.table.clearSelection()
        model = self.table.selectionModel()
        flags = QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows
        for row in rows:
            model.select(self.table.model().index(row, 0), flags)

    def _selected_rows(self) -> set[int]:
        return {index.row() for index in self.table.selectionModel().selectedIndexes()}

    def _toggle_checkbox(self, row: int) -> None:
        """Explorer-like: a checkbox on a selected row changes every selected row, otherwise just this one."""
        if self._busy:
            return  # the ticked videos are fixed once the download has started
        item = self.table.item(row, 0)
        if item is None:
            return
        selected = {index.row() for index in self.table.selectionModel().selectedIndexes()}
        new_state = (Qt.CheckState.Unchecked if item.checkState() == Qt.CheckState.Checked
                     else Qt.CheckState.Checked)
        targets = selected if row in selected and len(selected) > 1 else {row}
        for target in targets:
            cell = self.table.item(target, 0)
            if cell is not None:
                cell.setCheckState(new_state)

    def _searching(self) -> bool:
        return bool(self.search.text().strip())

    def _apply_filter(self) -> None:
        """Hide the videos whose title does not match the search text.

        A hidden video keeps its checkbox, its place and its download, so the whole list is
        still downloaded. Hidden rows are also dropped from the selection, so moves cannot touch them.
        """
        if self._listing is None:
            return
        query = self.search.text()
        titles = {entry.number: entry.title for entry in self._listing.entries}
        model = self.table.selectionModel()
        shown = 0
        for row, number in enumerate(self._order):
            hidden = not matches_search(titles[number], query)
            if hidden:
                model.select(self.table.model().index(row, 0),
                             QItemSelectionModel.SelectionFlag.Deselect | QItemSelectionModel.SelectionFlag.Rows)
            self.table.setRowHidden(row, hidden)
            shown += not hidden
        self.search_count.setText(f"Показано: {shown} из {len(self._order)}" if self._searching() else "")
        self._refresh_controls()

    def _set_all_checked(self, value: bool) -> None:
        state = Qt.CheckState.Checked if value else Qt.CheckState.Unchecked
        for row in range(self.table.rowCount()):
            if self.table.isRowHidden(row):
                continue  # with a search on, "select all" only touches the shown videos
            item = self.table.item(row, 0)
            if item is not None:
                item.setCheckState(state)

    def _checked_map(self) -> dict[int, bool]:
        result: dict[int, bool] = {}
        for row, number in enumerate(self._order):
            item = self.table.item(row, 0)  # rows are still being filled while the table loads
            if item is not None:
                result[number] = item.checkState() == Qt.CheckState.Checked
        return result

    def _checked_numbers(self) -> list[int]:
        """Ticked videos in list order, which is also the download order."""
        checked = self._checked_map()
        return [number for number in self._order if checked.get(number)]

    def _recount_selection(self) -> None:
        if self._listing is None:
            self.selection_label.setText("")
            return
        self.selection_label.setText(f"Выбрано: {len(self._checked_numbers())} из {len(self._listing.entries)}")

    def _move(self, where: str) -> None:
        """Move the highlighted videos to the top, or one step up or down.

        Works during a download too: a video that is already running keeps running,
        and the waiting ones start in the new order.
        """
        if self._listing is None or self.list_thread is not None:
            return
        rows = {index.row() for index in self.table.selectionModel().selectedIndexes()}
        picked = {self._order[row] for row in rows if row < len(self._order)}
        if not picked:
            self.status.setText("Выделите видео, которое нужно переместить")
            return
        self._apply_order(move_items(self._order, picked, where), picked)

    def _apply_order(self, order: list[int], picked: set[int]) -> None:
        """Show a new list order and keep the moved videos highlighted; the queue follows it."""
        checked = self._checked_map()
        self._order = order
        self._draw_table(checked)
        self._select_numbers(picked)
        if self._queue is not None:
            self._queue.reorder(self._order)

    def _select_numbers(self, numbers: set[int]) -> None:
        self.table.clearSelection()
        model = self.table.selectionModel()
        flags = QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows
        for number in numbers:
            row = self._rows.get(number)
            if row is not None:
                model.select(self.table.model().index(row, 0), flags)

    # --- download -----------------------------------------------------------

    @Slot()
    def start(self) -> None:
        if self._busy or self.list_thread is not None:
            return
        url = self.url.text().strip()
        if not is_web_url(url):
            QMessageBox.critical(self, "Неверная ссылка", "Вставьте корректную ссылку HTTP или HTTPS.")
            return
        folder = Path(self.folder.text()).expanduser()
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            QMessageBox.critical(self, "Ошибка папки", str(exc))
            return
        self._save_folder()

        mode = self._mode()
        listing: Listing | None = None
        queue: DownloadQueue | None = None
        if mode == "list":
            if self._listing is None or self._listing_request != url:
                self.load_list()
                return
            numbers = self._checked_numbers()
            if not numbers:
                QMessageBox.information(self, "Ничего не выбрано", "Отметьте хотя бы одно видео.")
                return
            by_number = {entry.number: entry for entry in self._listing.entries}
            queue = DownloadQueue(by_number[number] for number in numbers)
            listing = self._listing

        audio_only = self.audio_only.isChecked()
        options = DownloadOptions(
            folder=folder,
            container=str(self.container.currentData()),
            max_height=self.quality.currentData(),
            audio_format_id=None if mode == "list" or audio_only else self.selected_audio_id(),
            extra_audio=self.selected_extra_audio(),
            audio_only=audio_only,
            # Captured stream headers belong to one stream; never send them to a list.
            http_headers={} if mode == "list" else dict(self.captured_headers),
        )
        self._begin_job(Job(url=url, options=options, listing=listing, queue=queue))

    def _begin_job(self, job: Job) -> None:
        self._job_is_list = job.queue is not None
        self._queue = job.queue
        numbers = [entry.number for entry in job.queue.snapshot()] if job.queue is not None else [1]
        self._percent = {number: 0.0 for number in numbers}
        self._states = {number: "queued" for number in numbers}
        for number in numbers:
            self._set_row(number, "queued", 0.0)
        self.stop.clear()
        self.bar.setValue(0)
        self.details.clear()
        self.status.setText("Запуск…")
        self._busy = True
        self._refresh_controls()

        self.thread = QThread(self)
        self.worker = DownloadWorker(job, self.stop)
        self.worker.moveToThread(self.thread)
        self.thread.started.connect(self.worker.run)
        self.worker.item_updated.connect(self.on_item_update)
        self.worker.succeeded.connect(self.on_success)
        self.worker.failed.connect(self.on_error)
        self.worker.finished.connect(self.thread.quit)
        self.thread.finished.connect(self._download_thread_finished)
        self.worker.finished.connect(self.worker.deleteLater)
        self.thread.finished.connect(self.thread.deleteLater)
        self.thread.start()

    @Slot(object)
    def on_item_update(self, update: ItemUpdate) -> None:
        if update.number not in self._percent:
            return
        self._states[update.number] = update.state
        if update.state in {"done", "skipped", "failed"}:
            self._percent[update.number] = 100.0
        elif update.state == "downloading":
            self._percent[update.number] = update.percent
        self._set_row(update.number, update.state, update.percent)
        overall = sum(self._percent.values()) / len(self._percent)
        self.bar.setValue(round(overall * 10))
        if self._job_is_list:
            self._refresh_list_status()
        else:
            self.status.setText(STATE_TEXT.get(update.state, update.state))
            self.details.setText(update.text)

    def _refresh_list_status(self) -> None:
        total = len(self._states)
        finished = sum(state in {"done", "skipped", "failed", "cancelled"} for state in self._states.values())
        active = sum(state == "downloading" for state in self._states.values())
        self.status.setText(f"Готово {finished} из {total}" + (f", качается: {active}" if active else ""))
        self.details.setText("")

    def _set_row(self, number: int, state: str, percent: float) -> None:
        row = self._rows.get(number)
        if row is None:
            return
        text = STATE_TEXT.get(state, state)
        if state == "downloading":
            text = f"Загрузка {percent:.0f}%"
        status_item = self.table.item(row, 3)
        if status_item is not None:
            status_item.setText(text)
        bar = self.table.cellWidget(row, 4)
        if isinstance(bar, QProgressBar):
            bar.setValue(round(percent))

    @Slot(object)
    def on_success(self, report: DownloadReport) -> None:
        self.bar.setValue(1000)
        parts = [f"готово: {report.done}"]
        if report.skipped:
            parts.append(f"уже были: {report.skipped}")
        if report.failed:
            parts.append(f"ошибок: {len(report.failed)}")
        if report.cancelled:
            parts.append(f"не начато или отменено: {report.cancelled}")
        summary = ", ".join(parts)
        if report.is_list:
            self.status.setText(f"«{report.title}»: {summary}")
        else:
            self.status.setText(f"{report.title}: {summary}")
        self.details.setText("Готово")
        if report.cancelled:
            self.status.setText(self.status.text() + " · нажмите «Скачать», чтобы продолжить")
            return
        if report.failed:
            message = (f"Скачано: {report.done + report.skipped} из {report.total}.\n\n"
                       f"Папка: {report.folder}\n\nНе скачаны:\n" + "\n".join(report.failed[:15]))
            if len(report.failed) > 15:
                message += f"\n… и ещё {len(report.failed) - 15}"
            QMessageBox.warning(self, "Скачано не всё", message)
        elif report.is_list:
            QMessageBox.information(self, "Готово", f"Скачано: {report.done + report.skipped} из {report.total}.\n\nПапка: {report.folder}")
        else:
            QMessageBox.information(self, "Готово", "Видео успешно скачано.")

    @Slot(str)
    def on_error(self, error: str) -> None:
        if self.capture_page_url and re.search(r"(?:401|403|forbidden|unauthorized)", error, re.I):
            self.bar.setValue(0)
            self.details.clear()
            self.status.setText("Срок действия ссылки истёк")
            answer = QMessageBox.question(
                self,
                "Нужна свежая ссылка",
                "Сервер отклонил временную ссылку. Снова открыть исходную страницу для перехвата?",
            )
            if answer == QMessageBox.StandardButton.Yes:
                self.url.setText(self.capture_page_url)
                QTimer.singleShot(0, self.open_capture)
            return
        self.bar.setValue(0)
        self.details.clear()
        self.status.setText("Ошибка загрузки")
        QMessageBox.critical(self, "Ошибка", error)

    @Slot()
    def _download_thread_finished(self) -> None:
        self.thread = None
        self.worker = None
        self._queue = None
        self._busy = False
        self._refresh_controls()

    def cancel_download(self) -> None:
        self.stop.set()
        self.status.setText("Отмена… уже скачанное сохранится, продолжить можно повторным «Скачать».")
        self.cancel.setEnabled(False)

    # --- audio tracks -------------------------------------------------------

    @Slot()
    def analyze(self) -> None:
        if not is_web_url(self.url.text()):
            QMessageBox.critical(self, "Неверная ссылка", "Вставьте корректную ссылку HTTP или HTTPS.")
            return
        if self.analysis_thread and self.analysis_thread.isRunning():
            return
        self.analyze_button.setText("Поиск…")
        self.status.setText("Получение списка аудиодорожек…")
        self.analysis_thread = QThread(self)
        self.analyzer = AnalyzeWorker(self.url.text().strip())
        self.analyzer.moveToThread(self.analysis_thread)
        self.analysis_thread.started.connect(self.analyzer.run)
        self.analyzer.succeeded.connect(self.on_tracks)
        self.analyzer.failed.connect(self.on_analysis_error)
        self.analyzer.finished.connect(self.analysis_thread.quit)
        self.analyzer.finished.connect(self.analyzer.deleteLater)
        self.analysis_thread.finished.connect(self.analysis_thread.deleteLater)
        self.analysis_thread.finished.connect(self.analysis_finished)
        self._refresh_controls()
        self.analysis_thread.start()

    @Slot(list)
    def on_tracks(self, tracks: list) -> None:
        self.audio.clear()
        self.audio.addItem("Автоматически (лучшая дорожка)", None)
        for label, format_id in tracks:
            self.audio.addItem(label, format_id)
        if tracks:
            self.audio.setCurrentIndex(1)
            self.status.setText(f"Найдено аудиодорожек: {len(tracks)}")
        else:
            self.status.setText("Отдельные озвучки не найдены")

    @Slot(str)
    def on_analysis_error(self, error: str) -> None:
        self.status.setText("Не удалось получить список озвучек")
        QMessageBox.critical(self, "Ошибка анализа", error)

    @Slot()
    def analysis_finished(self) -> None:
        self.analyze_button.setText("Найти озвучки")
        self.analyzer = None
        self.analysis_thread = None
        self._refresh_controls()

    # --- browser capture ----------------------------------------------------

    @Slot()
    def open_capture(self) -> None:
        dialog = CaptureDialog(self.url.text().strip(), self)
        dialog.selected.connect(self.use_captured_media)
        dialog.exec()

    @Slot(str, object, str)
    def use_captured_media(self, url: str, headers: object, page_url: str) -> None:
        self.url.setText(url)
        self.captured_headers = dict(headers)
        auto_download = self.captured_headers.pop("X-Auto-Download", "0") == "1"
        self.capture_page_url = page_url
        self.status.setText("Поток перехвачен — можно выбрать параметры и скачать")
        if auto_download:
            QTimer.singleShot(0, self.start)

    def closeEvent(self, event) -> None:  # type: ignore[no-untyped-def]
        self.stop.set()
        self._save_folder()
        event.accept()


if __name__ == "__main__":
    application = QApplication(sys.argv)
    window = MainWindow()
    window.show()
    sys.exit(application.exec())
