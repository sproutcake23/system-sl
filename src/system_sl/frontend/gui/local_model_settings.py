"""Settings tab + setup dialog for the separate local LLM.

Used by task enrichment and knowledge notes only. Chat keeps its own
provider in Settings -> LLM.
"""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from system_sl.chatbot.local_model_config import (
    LocalModelConfig,
    is_loopback_url,
    load_local_model_config,
    save_local_model_config,
)
from system_sl.frontend.gui.toast import show_toast
from system_sl.services import model_installer
from system_sl.services.background_tasks import get_background_task_manager
from system_sl.services.local_model_service import (
    detect_local_models,
    get_local_model_service,
    probe_endpoint,
)
from system_sl.utils.worker_threads import run_in_background

_LOCAL_MODEL_JOB_ID = "local-model-install"


class LocalModelSetupDialog(QDialog):
    """Pick a detected local model, enter a manual endpoint, or download one."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Choose Local Model")
        self.resize(560, 420)
        self._closed = False
        self._refresh_generation = 0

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
            f"Pinned model download (~{size_mb} MB). Runs in the background so "
            "you can close this dialog and keep using the app."
        )
        self.download_button.clicked.connect(self._download_managed)
        layout.addWidget(self.download_button)

        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.setVisible(get_background_task_manager().is_running(_LOCAL_MODEL_JOB_ID))
        layout.addWidget(self.progress)
        self.status_label = QLabel("")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self._accept_choice)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        if get_background_task_manager().is_running(_LOCAL_MODEL_JOB_ID):
            self.download_button.setEnabled(False)
            self.status_label.setText(
                "Download running in the background — you can close this dialog and keep using the app."
            )

        self._refresh()

    # -- detection (off GUI thread) --------------------------------------
    def _refresh(self) -> None:
        self._refresh_generation += 1
        gen = self._refresh_generation
        self.model_list.clear()
        self.refresh_button.setEnabled(False)
        self.status_label.setText("Detecting local models…")

        run_in_background(
            detect_local_models,
            on_result=lambda found, g=gen: self._on_detected(g, found),
            on_error=lambda err, g=gen: self._on_detect_failed(g, err),
        )

    def _on_detected(self, gen: int, found) -> None:
        if self._closed or gen != self._refresh_generation:
            return
        self.refresh_button.setEnabled(True)
        self.model_list.clear()
        items = list(found or [])
        for item in items:
            row = QListWidgetItem(item["display"])
            row.setData(Qt.UserRole, item)
            self.model_list.addItem(row)
        if not items:
            self.status_label.setText(
                "No running LM Studio/Ollama models detected. Start one, enter "
                "a manual endpoint, or download Qwen3-0.6B below."
            )
        else:
            self.model_list.setCurrentRow(0)
            self.status_label.setText(f"Detected {len(items)} local model(s).")

    def _on_detect_failed(self, gen: int, error: str) -> None:
        if self._closed or gen != self._refresh_generation:
            return
        self.refresh_button.setEnabled(True)
        self.status_label.setText(f"Could not detect local models: {error}")

    def _test_manual(self) -> None:
        url = self.manual_url.text().strip()
        if not is_loopback_url(url):
            self.status_label.setText("Endpoint must be on this machine (localhost).")
            return
        self.test_button.setEnabled(False)
        self.status_label.setText("Testing connection…")
        run_in_background(
            lambda: probe_endpoint(url),
            on_result=self._on_manual_tested,
            on_error=self._on_manual_test_failed,
        )

    def _on_manual_tested(self, ok: bool) -> None:
        if self._closed:
            return
        self.test_button.setEnabled(True)
        self.status_label.setText("Connection OK." if ok else "No answer from that endpoint.")
        if ok and self.manual_model.text().strip():
            show_toast(self.parentWidget() or self, "Connection OK.", level="success", title="Local Model")

    def _on_manual_test_failed(self, error: str) -> None:
        if self._closed:
            return
        self.test_button.setEnabled(True)
        self.status_label.setText(f"Connection test failed: {error}")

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

    # -- managed download (non-modal via BackgroundTaskManager) ----------
    def _download_managed(self) -> None:
        manager = get_background_task_manager()
        if manager.is_running(_LOCAL_MODEL_JOB_ID):
            self.status_label.setText(
                "Download already running in the background — you can close this dialog."
            )
            return
        model_key = model_installer.DEFAULT_MODEL_KEY
        host = self.window() or self.parentWidget() or self

        def _job(ctx):
            url = get_local_model_service().ensure_managed_model(
                model_key,
                progress_cb=lambda msg: ctx.report_status(str(msg)),
                cancel_event=ctx.cancel_event,
            )
            save_local_model_config(
                LocalModelConfig(provider="managed", model_key=model_key)
            )
            return url

        def _done(_url: str) -> None:
            show_toast(
                host,
                "Qwen3-0.6B (Q8_0) is downloaded and configured.",
                level="success",
                title="Local Model ready",
            )
            if not self._closed:
                self.progress.setVisible(False)
                self.download_button.setEnabled(True)
                self.status_label.setText("Qwen3-0.6B (Q8_0) is ready.")
                self.accept()

        def _failed(message: str, cancelled: bool) -> None:
            if cancelled:
                show_toast(host, "Local model download cancelled.", level="info", title="Local Model")
            else:
                show_toast(host, message, level="error", title="Local Model download failed")
            if not self._closed:
                self.progress.setVisible(False)
                self.download_button.setEnabled(True)
                self.status_label.setText(
                    "Download cancelled." if cancelled else f"Download failed: {message}"
                )

        started = manager.start_job(
            _LOCAL_MODEL_JOB_ID,
            "Downloading local model (Qwen3-0.6B)",
            _job,
            kind="download",
            status_text="Starting download…",
            cancellable=True,
            on_done=_done,
            on_error=_failed,
        )
        if started:
            self.progress.setVisible(True)
            self.download_button.setEnabled(False)
            self.status_label.setText(
                "Downloading in the background — you can close this dialog and keep using the app."
            )
            show_toast(
                host,
                "Downloading Qwen3-0.6B in the background. You can keep using the app.",
                level="info",
                title="Local Model",
            )

    def done(self, result: int) -> None:
        # Never block or cancel the managed download when closing the dialog:
        # it lives in BackgroundTaskManager and completes independently.
        self._closed = True
        super().done(result)


class LocalModelSettingsPage(QWidget):
    """Settings tab showing/changing the local model used off-chat."""

    saved = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._reload_generation = 0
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

        get_background_task_manager().jobFinished.connect(self._on_bg_job_finished)
        self.reload()

    def _on_bg_job_finished(self, job) -> None:
        if getattr(job, "id", "") == _LOCAL_MODEL_JOB_ID and getattr(job, "state", "") == "succeeded":
            self.reload()
            self.saved.emit()

    def reload(self) -> None:
        self._reload_generation += 1
        gen = self._reload_generation
        self.status_label.setText("Checking local model status…")

        def _fetch():
            try:
                return get_local_model_service().status()
            except Exception:
                return {}

        run_in_background(
            _fetch,
            on_result=lambda status, g=gen: self._apply_status(g, status),
        )

    def _apply_status(self, gen: int, status) -> None:
        if gen != self._reload_generation:
            return
        status = status or {}
        if not status.get("configured"):
            text = "No local model configured yet."
        elif status.get("provider") == "managed":
            state = (
                "running"
                if status.get("managed_running")
                else "installed, idle"
                if status.get("managed_installed")
                else "not downloaded"
            )
            text = f"Managed: {status.get('model_key')} ({state})"
            if status.get("managed_path"):
                text += f"\n{status['managed_path']}"
        else:
            text = f"{status.get('provider')}: {status.get('model')} @ {status.get('base_url')}"
        if status.get("llama_server"):
            text += f"\nllama-server: {status['llama_server']}"
        self.status_label.setText(text)

    def _choose(self) -> None:
        dialog = LocalModelSetupDialog(self.window() or self)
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
        self.test_button.setEnabled(False)
        self.status_label.setText("Testing connection…")
        run_in_background(
            lambda: probe_endpoint(config.base_url),
            on_result=self._on_tested,
            on_error=self._on_test_failed,
        )

    def _on_tested(self, ok: bool) -> None:
        self.test_button.setEnabled(True)
        self.status_label.setText("Connection OK." if ok else "No answer from endpoint.")

    def _on_test_failed(self, error: str) -> None:
        self.test_button.setEnabled(True)
        self.status_label.setText(f"Test failed: {error}")
