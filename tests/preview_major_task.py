"""Render the local HUD with synthetic task progress, without audio or services."""
import json
import os
from pathlib import Path
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QTWEBENGINE_CHROMIUM_FLAGS", "--disable-gpu")
from PyQt6.QtCore import QFile, QIODevice, QObject, QTimer, QUrl, pyqtSignal, pyqtSlot
from PyQt6.QtWebChannel import QWebChannel
from PyQt6.QtWebEngineCore import QWebEngineScript, QWebEngineUrlRequestInterceptor
from PyQt6.QtWebEngineWidgets import QWebEngineView
from PyQt6.QtWidgets import QApplication

ROOT = Path(__file__).resolve().parent.parent
CONFIRMATION = "--confirmation" in sys.argv


class LocalOnly(QWebEngineUrlRequestInterceptor):
    def interceptRequest(self, info):
        if info.requestUrl().scheme() in ("http", "https", "ws", "wss"):
            info.block(True)


class Bridge(QObject):
    telemetryUpdated = pyqtSignal(str)
    stateUpdated = pyqtSignal(str)
    spectrumUpdated = pyqtSignal(str)
    suggestionsUpdated = pyqtSignal(str)
    safetyPromptUpdated = pyqtSignal(str)
    modeChanged = pyqtSignal(str)

    @pyqtSlot()
    def uiReady(self):
        self.stateUpdated.emit(json.dumps({"state": "THINKING", "transcript": "Checking generated files before finishing.",
            "task_progress": {"id": "preview", "status": "running", "current_step": 3, "summary": "", "steps": [
                {"title": "Inspect the project structure", "status": "completed", "evidence": "Files read."},
                {"title": "Implement the requested changes", "status": "completed", "evidence": "Files saved."},
                {"title": "Run checks and verify the output", "status": "running", "evidence": ""},
                {"title": "Summarize the result", "status": "pending", "evidence": ""},
            ]}}))
        if CONFIRMATION:
            self.safetyPromptUpdated.emit(json.dumps({"active": True, "message": "A long action description that should never expand this prompt."}))
        QTimer.singleShot(500, inspect)


def inspect():
    view.page().runJavaScript("""JSON.stringify({
      label: document.getElementById('task-progress-label').textContent,
      steps: document.querySelectorAll('#task-progress-steps li').length,
      panelBottom: document.getElementById('task-progress').getBoundingClientRect().bottom,
      inputTop: document.getElementById('command-form').getBoundingClientRect().top,
      confirmation: document.getElementById('safety-detail').textContent,
      buttons: [...document.querySelectorAll('#safety-banner button')].map(b => b.textContent.trim()),
      bannerWidth: document.getElementById('safety-banner').getBoundingClientRect().width,
      bannerHeight: document.getElementById('safety-banner').getBoundingClientRect().height,
      bannerBottom: document.getElementById('safety-banner').getBoundingClientRect().bottom,
      height: innerHeight
    })""", finish)


def finish(raw):
    data = json.loads(raw)
    out = ROOT / "cache" / ("confirmation-preview.png" if CONFIRMATION else "major-task-preview.png")
    out.parent.mkdir(exist_ok=True)
    view.grab().save(str(out))
    print(json.dumps({**data, "screenshot": str(out)}))
    valid = data["steps"] == 4 and data["panelBottom"] < data["inputTop"] < data["height"]
    if CONFIRMATION:
        valid = valid and data["confirmation"] == "Yes or no?" and data["buttons"] == ["YES", "NO"]
        valid = valid and 0 < data["bannerWidth"] <= 320 and 0 < data["bannerHeight"] <= 60
        valid = valid and data["bannerBottom"] < data["inputTop"]
    app.exit(0 if valid else 1)


app = QApplication(sys.argv)
view = QWebEngineView()
blocker = LocalOnly()
view.page().profile().setUrlRequestInterceptor(blocker)
channel = QWebChannel(view.page())
bridge = Bridge()
channel.registerObject("hudBridge", bridge)
view.page().setWebChannel(channel)
qfile = QFile(":/qtwebchannel/qwebchannel.js")
if qfile.open(QIODevice.OpenModeFlag.ReadOnly):
    script = QWebEngineScript()
    script.setSourceCode(bytes(qfile.readAll()).decode("utf-8"))
    script.setInjectionPoint(QWebEngineScript.InjectionPoint.DocumentCreation)
    script.setWorldId(QWebEngineScript.ScriptWorldId.MainWorld)
    view.page().scripts().insert(script)
    qfile.close()
view.resize(1240, 740)
view.setUrl(QUrl.fromLocalFile(str(ROOT / "ui" / "index.html")))
view.show()
QTimer.singleShot(10000, lambda: app.exit(2))
sys.exit(app.exec())
