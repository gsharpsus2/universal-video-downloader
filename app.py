from __future__ import annotations

import re
import sys
import threading
from pathlib import Path

from PySide6.QtCore import QObject, QThread, QTimer, Signal, Slot
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QFileDialog, QHBoxLayout, QLabel, QLineEdit,
    QMainWindow, QMessageBox, QProgressBar, QPushButton, QVBoxLayout, QWidget,
)

from capture import CaptureDialog
from downloader import (
    CancelledDownload, DownloadReport, download_playlist, download_video, is_playlist_only_url,
    is_web_url, list_audio_tracks, youtube_playlist_id,
)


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


class DownloadWorker(QObject):
    progress = Signal(float, str)
    status = Signal(str)
    succeeded = Signal(object)
    failed = Signal(str)
    cancelled = Signal()
    finished = Signal()

    def __init__(self, url: str, folder: Path, stop: threading.Event, *, playlist: bool,
                 container: str, max_height: int | None, audio_format_id: str | None,
                 http_headers: dict[str, str]) -> None:
        super().__init__()
        self.url, self.folder, self.stop = url, folder, stop
        self.playlist = playlist
        self.container, self.max_height = container, max_height
        self.audio_format_id = audio_format_id
        self.http_headers = http_headers

    @Slot()
    def run(self) -> None:
        try:
            if self.playlist:
                report: DownloadReport = download_playlist(
                    self.url, self.folder, container=self.container, max_height=self.max_height,
                    cancel=self.stop, on_progress=self.progress.emit, on_status=self.status.emit,
                )
            else:
                report = download_video(
                    self.url, self.folder, container=self.container, max_height=self.max_height,
                    audio_format_id=self.audio_format_id, http_headers=self.http_headers,
                    cancel=self.stop, on_progress=self.progress.emit, on_status=self.status.emit,
                )
            self.succeeded.emit(report)
        except CancelledDownload:
            self.cancelled.emit()
        except Exception as exc:
            if self.stop.is_set():
                self.cancelled.emit()
            else:
                self.failed.emit(str(exc))
        finally:
            self.finished.emit()


class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("Universal Video Downloader")
        self.resize(760, 560)
        self.setMinimumSize(640, 520)
        self.stop = threading.Event()
        self._busy = False
        self._running_playlist = False
        self.thread: QThread | None = None
        self.worker: DownloadWorker | None = None
        self.analysis_thread: QThread | None = None
        self.analyzer: AnalyzeWorker | None = None
        self.captured_headers: dict[str, str] = {}
        self.capture_page_url = ""
        self._ui()
        self._refresh_controls()

    def _ui(self) -> None:
        panel, layout = QWidget(), QVBoxLayout()
        panel.setLayout(layout)
        layout.setContentsMargins(24, 22, 24, 22)

        title = QLabel("Скачать видео")
        title.setStyleSheet("font-size: 22px; font-weight: 600; margin-bottom: 4px")
        layout.addWidget(title)
        notice = QLabel(
            "Только для видео, которое вам разрешено скачивать. "
            "DRM и защищённые потоки не поддерживаются."
        )
        notice.setWordWrap(True)
        notice.setStyleSheet("color: #777; margin-bottom: 6px")
        layout.addWidget(notice)

        layout.addWidget(QLabel("Ссылка"))
        self.url = QLineEdit()
        self.url.setPlaceholderText("https://www.youtube.com/watch?v=… или плейлист YouTube, "
                                    "либо https://example.com/master.m3u8")
        self.url.returnPressed.connect(self.start)
        self.url.textChanged.connect(self._on_url_changed)
        layout.addWidget(self.url)
        self.playlist_check = QCheckBox("Скачать весь плейлист (каждое видео в отдельный файл)")
        self.playlist_check.setVisible(False)
        self.playlist_check.toggled.connect(lambda _checked: self._refresh_controls())
        layout.addWidget(self.playlist_check)
        layout.addSpacing(8)

        layout.addWidget(QLabel("Папка для сохранения"))
        folders = QHBoxLayout()
        self.folder = QLineEdit(str(Path.home() / "Downloads"))
        self.pick = QPushButton("Выбрать…")
        self.pick.clicked.connect(self.choose_folder)
        folders.addWidget(self.folder, 1); folders.addWidget(self.pick)
        layout.addLayout(folders); layout.addSpacing(8)

        options = QHBoxLayout()
        quality_group = QVBoxLayout(); quality_group.addWidget(QLabel("Качество"))
        self.quality = QComboBox()
        self.quality.addItem("Максимальное", None)
        for label, height in (("4K (2160p)", 2160), ("2K (1440p)", 1440),
                              ("Full HD (1080p)", 1080), ("HD (720p)", 720),
                              ("480p", 480), ("360p", 360)):
            self.quality.addItem(label, height)
        quality_group.addWidget(self.quality)
        format_group = QVBoxLayout(); format_group.addWidget(QLabel("Формат"))
        self.container = QComboBox()
        self.container.addItem("MP4", "mp4"); self.container.addItem("MKV", "mkv")
        self.container.addItem("WebM", "webm")
        format_group.addWidget(self.container)
        options.addLayout(quality_group, 1); options.addLayout(format_group, 1)
        layout.addLayout(options); layout.addSpacing(8)

        audio_row = QHBoxLayout()
        self.audio = QComboBox()
        self.audio.addItem("Автоматически (лучшая дорожка)", None)
        self.analyze_button = QPushButton("Найти озвучки")
        self.analyze_button.clicked.connect(self.analyze)
        audio_row.addWidget(QLabel("Озвучка:"))
        audio_row.addWidget(self.audio, 1)
        audio_row.addWidget(self.analyze_button)
        layout.addLayout(audio_row)
        self.capture_button = QPushButton("Перехватить поток в браузере…")
        self.capture_button.clicked.connect(self.open_capture)
        layout.addWidget(self.capture_button)
        layout.addSpacing(10)

        self.bar = QProgressBar(); self.bar.setRange(0, 1000); self.bar.setTextVisible(False)
        layout.addWidget(self.bar)
        statuses = QHBoxLayout()
        self.status = QLabel("Вставьте ссылку на видео"); self.details = QLabel()
        statuses.addWidget(self.status, 1); statuses.addWidget(self.details)
        layout.addLayout(statuses); layout.addStretch()

        buttons = QHBoxLayout(); buttons.addStretch()
        self.cancel = QPushButton("Отмена"); self.cancel.clicked.connect(self.cancel_download)
        self.download = QPushButton("Скачать"); self.download.setDefault(True)
        self.download.clicked.connect(self.start)
        buttons.addWidget(self.cancel); buttons.addWidget(self.download)
        layout.addLayout(buttons)

        self.setCentralWidget(panel); self.url.setFocus()

    # --- state ------------------------------------------------------------

    def _playlist_mode(self) -> bool:
        text = self.url.text()
        if youtube_playlist_id(text) is None:
            return False
        return self.playlist_check.isChecked() or is_playlist_only_url(text)

    def _on_url_changed(self, text: str) -> None:
        has_list = youtube_playlist_id(text) is not None
        self.playlist_check.setVisible(has_list)
        if is_playlist_only_url(text):
            self.playlist_check.setChecked(True)
        elif not has_list:
            self.playlist_check.setChecked(False)
        self._refresh_controls()

    def _refresh_controls(self) -> None:
        idle = not self._busy
        playlist = self._playlist_mode()
        forced_playlist = is_playlist_only_url(self.url.text())
        self.url.setEnabled(idle)
        self.playlist_check.setEnabled(idle and not forced_playlist)
        self.folder.setEnabled(idle); self.pick.setEnabled(idle)
        self.quality.setEnabled(idle); self.container.setEnabled(idle)
        # Audio tracks are picked per video, so they do not apply to a whole playlist.
        self.audio.setEnabled(idle and not playlist)
        self.analyze_button.setEnabled(idle and not playlist and self.analysis_thread is None)
        self.capture_button.setEnabled(idle)
        self.download.setEnabled(idle)
        self.cancel.setEnabled(not idle)

    def selected_audio_id(self) -> str | None:
        value = self.audio.currentData()
        return str(value) if value else None

    def choose_folder(self) -> None:
        value = QFileDialog.getExistingDirectory(self, "Папка для сохранения", self.folder.text())
        if value: self.folder.setText(value)

    # --- download ---------------------------------------------------------

    @Slot()
    def start(self) -> None:
        if self._busy:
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

        playlist = self._playlist_mode()
        self._running_playlist = playlist
        self.stop.clear(); self.bar.setValue(0); self.details.clear()
        self.status.setText("Получение списка видео плейлиста…" if playlist
                            else "Получение информации о видео…")
        self._busy = True; self._refresh_controls()
        self.thread = QThread(self)
        self.worker = DownloadWorker(
            url, folder, self.stop, playlist=playlist,
            container=str(self.container.currentData()),
            max_height=self.quality.currentData(),
            audio_format_id=self.selected_audio_id(),
            # Captured stream headers belong to one stream; never send them to a playlist.
            http_headers={} if playlist else dict(self.captured_headers),
        )
        self.worker.moveToThread(self.thread); self.thread.started.connect(self.worker.run)
        self.worker.progress.connect(self.on_progress); self.worker.status.connect(self.status.setText)
        self.worker.succeeded.connect(self.on_success); self.worker.failed.connect(self.on_error)
        self.worker.cancelled.connect(self.on_cancelled); self.worker.finished.connect(self.thread.quit)
        self.thread.finished.connect(self._download_thread_finished)
        self.worker.finished.connect(self.worker.deleteLater); self.thread.finished.connect(self.thread.deleteLater)
        self.thread.start()

    @Slot(float, str)
    def on_progress(self, percent: float, text: str) -> None:
        self.bar.setValue(round(percent * 10)); self.details.setText(text)
        # A playlist keeps its "Видео N из M: …" status line; only single videos get this label.
        if not self._running_playlist:
            self.status.setText("Загрузка в выбранном качестве…")

    @Slot(object)
    def on_success(self, report: DownloadReport) -> None:
        self.bar.setValue(1000); self.details.setText("Готово")
        if not report.playlist:
            self.status.setText(f"Скачано: {report.title}")
            QMessageBox.information(self, "Готово", "Видео успешно скачано.")
            return
        summary = f"Плейлист «{report.title}»: скачано {report.saved} из {report.total}"
        self.status.setText(summary + (f", ошибок: {len(report.errors)}" if report.errors else ""))
        message = f"{summary}.\n\nПапка: {report.folder}"
        if report.errors:
            shown = report.errors[:15]
            message += "\n\nНе скачаны:\n" + "\n".join(shown)
            if len(report.errors) > len(shown):
                message += f"\n… и ещё {len(report.errors) - len(shown)}"
            QMessageBox.warning(self, "Плейлист скачан не полностью", message)
        else:
            QMessageBox.information(self, "Готово", message)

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
            if answer == QMessageBox.Yes:
                self.url.setText(self.capture_page_url)
                QTimer.singleShot(0, self.open_capture)
            return
        self.bar.setValue(0); self.details.clear(); self.status.setText("Ошибка загрузки")
        QMessageBox.critical(self, "Ошибка", error)

    @Slot()
    def on_cancelled(self) -> None:
        self.bar.setValue(0); self.details.clear(); self.status.setText("Загрузка отменена")

    @Slot()
    def _download_thread_finished(self) -> None:
        self.thread = None
        self.worker = None
        self._busy = False
        self._refresh_controls()

    def cancel_download(self) -> None:
        self.stop.set(); self.status.setText("Отмена загрузки…"); self.cancel.setEnabled(False)

    # --- audio tracks -----------------------------------------------------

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

    # --- browser capture --------------------------------------------------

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
        self.stop.set(); event.accept()


if __name__ == "__main__":
    application = QApplication(sys.argv)
    window = MainWindow()
    window.show()
    sys.exit(application.exec())
