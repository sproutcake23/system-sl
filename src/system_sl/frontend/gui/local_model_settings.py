"""Settings tab + setup dialog for the separate local LLM.

Used by task enrichment and knowledge notes only. Chat keeps its own
provider in Settings -> LLM.
"""

from __future__ import annotations

import threading

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
    QMessageBox,
)

from system_sl.chatbot.local_model_config import (
    LocalModelConfig,
    is_loopback_url,
    load_local_model_config,
    save_local_model_config,
)
from system_sl.services import model_installer
from system_sl.services.local_model_service import (
    detect_local_models,
    get_local_model_service,
    probe_endpoint,
)


class _DownloadWorker(QThread):
    progress = Signal(str)
    done = Signal(str)
    failed = Signal(str)

    def __init__(self, model_key: str, parent=None):
        super().__init__(parent)
        self.model_key = model_key
        self.cancel_event = threading.Event()

    def run(self) -> None:
        try:
            url = get_local_model_service().ensure_managed_model(
                self.model_key,
                progress_cb=lambda msg: self.progress.emit(str(msg)),
                cancel_event=self.cancel_event,
            )
            save_local_model_config(
                LocalModelConfig(provider="managed", model_key=self.model_key)
            )
            self.done.emit(url)
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(f"{type(exc).__name__}: {exc}")


class LocalModelSetupDialog(QDialog):
    """Pick a detected local model, enter a manual endpoint, or download one."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Choose Local Model")
        self.resize(560, 420)
        self._worker: _DownloadWorker | None = None

        layout = QVBoxLayout(self)
        intro = QLabel(
            "This local model is used only for AI task descriptions and "
            "visited-link notes. Chat keeps the provider from Settings → LLM. "
            "No cloud model is used here."
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)

        self.model_list = QListWidget()
        self.model_list.setToolTip("Models detected on LM Studio / Ollama / saved config")
        layout.addWidget(self.model_list)

        refresh_row = QHBoxLayout()
        self.refresh_button = QPushButton("Detect Models")
        self.refresh_button.clicked.connect(self._refresh)
        refresh_row.addWidget(self.refresh_button)
        refresh_row.addStretch(1)
        layout.addLayout(refresh_row)

        manual_box = QGroupBox("Manual local endpoint")
        manual_layout = QVBoxLayout(manual_box)
        self.manual_url = QLineEdit()
        self.manual_url.setPlaceholderText("http://localhost:1234/v1")
        self.manual_url.setToolTip("Loopback OpenAI-compatible base URL only")
        manual_layout.addWidget(QLabel("Base URL:"))
        manual_layout.addWidget(self.manual_url)
        self.manual_model = QLineEdit()
        self.manual_model.setPlaceholderText("Model id as reported by the server")
        manual_layout.addWidget(QLabel("Model:"))
        manual_layout.addWidget(self.manual_model)
        self.test_button = QPushButton("Test Connection")
        self.test_button.clicked.connect(self._test_manual)
        manual_layout.addWidget(self.test_button)
        layout.addWidget(manual_box)

        self.download_button = QPushButton("Download Qwen3-0.6B (Q8_0) + llama-server")
        asset = model_installer.asset_for(model_installer.DEFAULT_MODEL_KEY)
        size_mb = int(asset.get("size") or 0) // (1024 * 1024)
        self.download_button.setToolTip(
            f"Pinned model download (~{size_mb} MB). Reuses llama-server on PATH "
            "when present, otherwise downloads the pinned binary."
        )
        self.download_button.clicked.connect(self._download_managed)
        layout.addWidget(self.download_button)

        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.setVisible(False)
        layout.addWidget(self.progress)
        self.status_label = QLabel("")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self._accept_choice)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self._refresh()

    # -- detection -------------------------------------------------------
    def _refresh(self) -> None:
        self.model_list.clear()
        found = detect_local_models()
        for item in found:
            from PySide6.QtWidgets import QListWidgetItem

            row = QListWidgetItem(item["display"])
            row.setData(Qt.UserRole, item)
            self.model_list.addItem(row)
        if not found:
            self.status_label.setText(
                "No running LM Studio/Ollama models detected. Start one, enter "
                "a manual endpoint, or download Qwen3-0.6B below."
            )
        else:
            self.model_list.setCurrentRow(0)
            self.status_label.setText(f"Detected {len(found)} local model(s).")

    def _test_manual(self) -> None:
        url = self.manual_url.text().strip()
        if not is_loopback_url(url):
            self.status_label.setText("Endpoint must be on this machine (localhost).")
            return
        ok = probe_endpoint(url)
        self.status_label.setText("Connection OK." if ok else "No answer from that endpoint.")
        if ok and self.manual_model.text().strip():
            QMessageBox.information(self, "Local Model", "Connection OK.")

    def _selected_manual(self) -> LocalModelConfig | None:
        url = self.manual_url.text().strip().rstrip("/")
        model = self.manual_model.text().strip()
        if not url and not model:
            return None
        if not is_loopback_url(url):
            self.status_label.setText("Endpoint must be on this machine (localhost).")
            return None
        if not model:
            self.status_label.setText("Enter the model id for the manual endpoint.")
            return None
        return LocalModelConfig(provider="endpoint", base_url=url, model=model)

    def _accept_choice(self) -> None:
        manual = self._selected_manual()
        if manual is not None:
            try:
                save_local_model_config(manual)
            except Exception as exc:  # noqa: BLE001
                self.status_label.setText(f"Could not save: {exc}")
                return
            self.accept()
            return
        row = self.model_list.currentItem()
        if row is None:
            self.status_label.setText(
                "Choose a detected model, enter a manual endpoint, or download Qwen3-0.6B."
            )
            return
        data = row.data(Qt.UserRole) or {}
        try:
            save_local_model_config(
                LocalModelConfig(
                    provider=str(data.get("provider") or "endpoint"),
                    base_url=str(data.get("base_url") or ""),
                    model=str(data.get("model") or ""),
                )
            )
        except Exception as exc:  # noqa: BLE001
            self.status_label.setText(f"Could not save: {exc}")
            return
        self.accept()

    # -- managed download --------------------------------------------------
    def _download_managed(self) -> None:
        if self._worker is not None and self._worker.isRunning():
            return
        self._worker = _DownloadWorker(model_installer.DEFAULT_MODEL_KEY, self)
        self._worker.progress.connect(self._on_progress)
        self._worker.done.connect(self._on_download_done)
        self._worker.failed.connect(self._on_download_failed)
        self.progress.setVisible(True)
        self.download_button.setEnabled(False)
        self._worker.start()

    def _on_progress(self, message: str) -> None:
        self.status_label.setText(message)

    def _on_download_done(self, _url: str) -> None:
        self.progress.setVisible(False)
        self.download_button.setEnabled(True)
        self.status_label.setText("Qwen3-0.6B (Q8_0) is ready. Click OK to use it.")
        self.accept()

    def _on_download_failed(self, message: str) -> None:
        self.progress.setVisible(False)
        self.download_button.setEnabled(True)
        self.status_label.setText(f"Download failed: {message}")

    def done(self, result: int) -> None:
        if self._worker is not None and self._worker.isRunning():
            self._worker.cancel_event.set()
            self._worker.wait(2000)
        super().done(result)


class LocalModelSettingsPage(QWidget):
    """Settings tab showing/changing the local model used off-chat."""

    saved = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(10)

        intro = QLabel(
            "Local model for AI task descriptions and visited-link notes. "
            "This never uses the chat provider (e.g. OpenRouter)."
        )
        intro.setWordWrap(True)
        root.addWidget(intro)

        self.status_label = QLabel("")
        self.status_label.setTextFormat(Qt.PlainText)
        self.status_label.setWordWrap(True)
        root.addWidget(self.status_label)

        row = QHBoxLayout()
        self.choose_button = QPushButton("Choose / Detect Model…")
        self.choose_button.clicked.connect(self._choose)
        row.addWidget(self.choose_button)
        self.download_button = QPushButton("Download Qwen3-0.6B (Q8_0)")
        self.download_button.clicked.connect(self._choose)
        row.addWidget(self.download_button)
        self.test_button = QPushButton("Test Connection")
        self.test_button.clicked.connect(self._test)
        row.addWidget(self.test_button)
        root.addLayout(row)
        root.addStretch(1)
        self.reload()

    def reload(self) -> None:
        try:
            status = get_local_model_service().status()
        except Exception:
            status = {}
        if not status.get("configured"):
            text = "No local model configured yet."
        elif status.get("provider") == "managed":
            state = "running" if status.get("managed_running") else "installed, idle" if status.get("managed_installed") else "not downloaded"
            text = f"Managed: {status.get('model_key')} ({state})"
            if status.get("managed_path"):
                text += f"\n{status['managed_path']}"
        else:
            text = f"{status.get('provider')}: {status.get('model')} @ {status.get('base_url')}"
        if status.get("llama_server"):
            text += f"\nllama-server: {status['llama_server']}"
        self.status_label.setText(text)

    def _choose(self) -> None:
        dialog = LocalModelSetupDialog(self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.reload()
            self.saved.emit()

    def _test(self) -> None:
        config = load_local_model_config()
        if not config.configured:
            self.status_label.setText("No local model configured yet.")
            return
        if config.provider == "managed":
            self.status_label.setText("Managed model: use Choose / Detect Model to test downloads.")
            return
        ok = probe_endpoint(config.base_url)
        self.status_label.setText("Connection OK." if ok else "No answer from endpoint.")
