"""Клаудия для Windows: окно на pywebview (WebView2) + мост claudia_bridge."""
import json
import queue
import sys
import threading
from pathlib import Path

import webview

import claudia_bridge as cb

BASE = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
WORK: "queue.Queue[dict]" = queue.Queue()  # requests run one at a time, in order, like the stdin loop
window = None


def push(line: str) -> None:
    """Deliver a bridge event to the page (called from any thread)."""
    if window is not None:
        window.evaluate_js(f"window.bridgeEvent({json.dumps(line)})")


def worker() -> None:
    while True:
        request = WORK.get()
        try:
            cb.handle(request)
        except Exception as exc:  # noqa: BLE001 - keep the window alive
            cb.log(f"request failed: {exc!r}")
            cb.emit("error", message=f"Ошибка моста: {exc}")


class Api:
    """Methods available to the page as window.pywebview.api.*"""

    def post(self, name, body=None):
        if name == "bridge":
            if isinstance(body, dict):
                WORK.put(body)
        elif name in ("selectFiles", "selectFolder"):
            threading.Thread(target=self._pick, args=(name,), daemon=True).start()

    def _pick(self, name):
        if name == "selectFiles":
            paths = window.create_file_dialog(webview.OPEN_DIALOG, allow_multiple=True)
            if paths:
                window.evaluate_js(f"window.filesSelected({json.dumps(list(paths))})")
        else:
            paths = window.create_file_dialog(webview.FOLDER_DIALOG)
            if paths:
                WORK.put({"type": "set", "cwd": paths[0]})


def on_loaded() -> None:
    cb.emit("ready")
    threading.Thread(target=cb.load_catalog, daemon=True).start()


def on_closed() -> None:
    cb.stop_claude()
    cb.stop_speaking()


def main() -> None:
    global window
    cb.EVENT_SINK = push
    cb.heal_state()
    threading.Thread(target=worker, daemon=True).start()
    window = webview.create_window(
        "Клаудия", str(BASE / "index.html"), js_api=Api(),
        width=1000, height=760, background_color="#120a08",
    )
    window.events.closed += on_closed
    webview.start(on_loaded)


if __name__ == "__main__":
    main()
