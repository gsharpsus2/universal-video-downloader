"""Browser stream capture: opens a page in Chrome and lists media requests (M3U8, DASH, MP4, WebM)."""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

from PySide6.QtCore import QObject, QThread, Signal, Slot
from PySide6.QtWidgets import (
    QCheckBox, QDialog, QHBoxLayout, QLabel, QLineEdit, QListWidget, QMessageBox,
    QPushButton, QVBoxLayout,
)

from downloader import is_web_url


def find_chrome() -> str | None:
    candidates = [shutil.which("chrome"), shutil.which("chrome.exe")]
    for root in (os.environ.get("PROGRAMFILES"), os.environ.get("PROGRAMFILES(X86)"),
                 os.environ.get("LOCALAPPDATA")):
        if root:
            candidates.append(str(Path(root) / "Google/Chrome/Application/chrome.exe"))
    return next((path for path in candidates if path and Path(path).is_file()), None)


class ChromeCaptureWorker(QObject):
    media_found = Signal(str, object)
    status = Signal(str)
    failed = Signal(str)
    finished = Signal()

    def __init__(self, page_url: str) -> None:
        super().__init__()
        self.page_url = page_url
        self.stop = False
        self.chrome: subprocess.Popen | None = None

    @Slot()
    def run(self) -> None:
        profile = tempfile.mkdtemp(prefix="uvd-chrome-")
        try:
            chrome = find_chrome()
            if not chrome:
                raise RuntimeError("Google Chrome не найден.")
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0)); port = sock.getsockname()[1]
            flags = subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform.startswith("win") else 0
            self.chrome = subprocess.Popen([
                chrome, f"--remote-debugging-port={port}", "--remote-allow-origins=*",
                f"--user-data-dir={profile}", "--no-first-run", "--no-default-browser-check",
                "about:blank",
            ], creationflags=flags)
            endpoint = f"http://127.0.0.1:{port}/json"
            targets = None
            for _ in range(100):
                if self.stop: return
                try:
                    targets = json.load(urllib.request.urlopen(endpoint, timeout=.5))
                    if targets: break
                except Exception:
                    time.sleep(.1)
            target = next((item for item in targets or [] if item.get("type") == "page"), None)
            if not target:
                raise RuntimeError("Не удалось подключиться к Chrome.")
            import websocket
            ws = websocket.create_connection(target["webSocketDebuggerUrl"], timeout=1)
            ws.send(json.dumps({"id": 1, "method": "Network.enable"}))
            ws.send(json.dumps({"id": 2, "method": "Page.enable"}))
            ws.send(json.dumps({
                "id": 3,
                "method": "Page.navigate",
                "params": {"url": self.page_url},
            }))
            self.status.emit("Chrome подключён. Запустите воспроизведение видео.")
            requests: dict[str, tuple[str, dict]] = {}
            while not self.stop and self.chrome.poll() is None:
                try:
                    event = json.loads(ws.recv())
                except Exception:
                    continue
                method, params = event.get("method"), event.get("params", {})
                request_id = params.get("requestId", "")
                if method == "Network.requestWillBeSent":
                    req = params.get("request", {})
                    url = req.get("url", "")
                    headers = dict(req.get("headers", {}))
                    requests[request_id] = (url, headers)
                    clean = url.lower().split("?", 1)[0]
                    if clean.endswith((".m3u8", ".mpd")):
                        self.media_found.emit(url, headers)
                elif method == "Network.requestWillBeSentExtraInfo" and request_id in requests:
                    url, headers = requests[request_id]
                    headers.update(params.get("headers", {})); requests[request_id] = (url, headers)
                elif method == "Network.responseReceived":
                    response = params.get("response", {})
                    url = response.get("url", "")
                    mime = str(response.get("mimeType", "")).lower()
                    clean = url.lower().split("?", 1)[0]
                    if clean.endswith((".ts", ".m4s", ".aac", ".vtt")): continue
                    if clean.endswith((".m3u8", ".mpd", ".mp4", ".webm")) or any(
                        value in mime for value in ("mpegurl", "dash+xml", "video/mp4", "video/webm")
                    ):
                        headers = requests.get(request_id, (url, {}))[1]
                        self.media_found.emit(url, headers)
            ws.close()
        except Exception as exc:
            if not self.stop: self.failed.emit(str(exc))
        finally:
            if self.chrome and self.chrome.poll() is None: self.chrome.terminate()
            shutil.rmtree(profile, ignore_errors=True)
            self.finished.emit()


class CaptureDialog(QDialog):
    selected = Signal(str, object, str)

    def __init__(self, initial_url: str, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Перехватчик видеопотока")
        self.resize(1050, 720)
        self.items: dict[str, dict[str, str]] = {}
        self.worker: ChromeCaptureWorker | None = None
        self.thread: QThread | None = None
        self.finished.connect(self.stop_capture)
        layout = QVBoxLayout(self)
        address_row = QHBoxLayout()
        self.address = QLineEdit(initial_url)
        go = QPushButton("Запустить Chrome")
        go.clicked.connect(self.open_page)
        self.address.returnPressed.connect(self.open_page)
        address_row.addWidget(self.address, 1); address_row.addWidget(go)
        layout.addLayout(address_row)
        self.capture_status = QLabel("Подключение к Chrome…")
        layout.addWidget(self.capture_status)

        self.results = QListWidget()
        self.results.setMinimumHeight(300)
        self.results.itemDoubleClicked.connect(lambda _item: self.use_selected())
        layout.addWidget(self.results)
        self.auto_download = QCheckBox("Сразу начать скачивание после выбора")
        self.auto_download.setChecked(True)
        layout.addWidget(self.auto_download)
        buttons = QHBoxLayout(); buttons.addStretch()
        use = QPushButton("Использовать выбранный поток")
        use.clicked.connect(self.use_selected)
        buttons.addWidget(use); layout.addLayout(buttons)
        if is_web_url(initial_url):
            self.open_page()

    @Slot()
    def open_page(self) -> None:
        value = self.address.text().strip()
        if not is_web_url(value) or (self.thread and self.thread.isRunning()): return
        self.thread = QThread(self); self.worker = ChromeCaptureWorker(value)
        self.worker.moveToThread(self.thread); self.thread.started.connect(self.worker.run)
        self.worker.media_found.connect(self.add_media); self.worker.failed.connect(
            lambda error: QMessageBox.critical(self, "Ошибка Chrome", error))
        self.worker.status.connect(self.capture_status.setText)
        self.worker.finished.connect(self.thread.quit); self.worker.finished.connect(self.worker.deleteLater)
        self.thread.finished.connect(self.thread.deleteLater); self.thread.start()

    @Slot(str, object)
    def add_media(self, url: str, headers: object) -> None:
        if url in self.items:
            self.items[url].update(dict(headers))
            return
        self.items[url] = dict(headers)
        clean_url = url.lower().split("?", 1)[0]
        kind = "MASTER" if clean_url.endswith((".m3u8", ".mpd")) else "VIDEO"
        self.results.addItem(f"[{kind}] {url}")
        if kind == "MASTER" or self.results.currentRow() < 0:
            self.results.setCurrentRow(self.results.count() - 1)
        self.capture_status.setText(f"Найдено потоков: {self.results.count()}")

    @Slot()
    def use_selected(self) -> None:
        item = self.results.currentItem()
        if not item:
            QMessageBox.information(self, "Поток не выбран", "Сначала выберите найденный URL.")
            return
        url = item.text().split("] ", 1)[-1]
        headers = dict(self.items[url])
        headers["X-Auto-Download"] = "1" if self.auto_download.isChecked() else "0"
        self.selected.emit(url, headers, self.address.text().strip())
        self.accept()

    def closeEvent(self, event) -> None:  # type: ignore[no-untyped-def]
        if self.worker: self.worker.stop = True
        event.accept()

    @Slot(int)
    def stop_capture(self, _result: int = 0) -> None:
        if self.worker:
            self.worker.stop = True
