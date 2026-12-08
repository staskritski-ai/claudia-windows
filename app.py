"""Стив-бридж для Windows: окно на pywebview (WebView2) + мост claudia_bridge."""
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


def selftest(report_path: str) -> int:
    """Run inside the built exe (no window): checks bundled files and the key store, writes a JSON report."""
    import traceback
    report = {"version": cb.APP_VERSION, "frozen": bool(getattr(sys, "frozen", False)), "checks": {}}
    ok = True
    for name in ("index.html", "skills_catalog.json"):
        found = (BASE / name).is_file()
        report["checks"][name] = found
        ok &= found
    try:
        import keyring
        cb.KEYCHAIN_SERVICE = "Stiw Bridge selftest"
        probe = "sk-or-selftest-0000"
        cb._native_write(probe)
        round_trip = cb._native_read() == probe
        keyring.delete_password(cb.KEYCHAIN_SERVICE, cb._account())
        report["checks"]["key_store_roundtrip"] = round_trip
        report["checks"]["keyring_backend"] = type(keyring.get_keyring()).__name__
        ok &= round_trip
    except Exception:  # noqa: BLE001 - the report must say what failed
        report["checks"]["key_store_roundtrip"] = False
        report["error"] = traceback.format_exc()
        ok = False
    Path(report_path).write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    return 0 if ok else 1


def main() -> None:
    global window
    if len(sys.argv) >= 3 and sys.argv[1] == "--selftest":
        sys.exit(selftest(sys.argv[2]))
    cb.EVENT_SINK = push
    cb.heal_state()
    threading.Thread(target=worker, daemon=True).start()
    window = webview.create_window(
        "Стив-бридж", str(BASE / "index.html"), js_api=Api(),
        width=1000, height=760, background_color="#120a08",
    )
    window.events.closed += on_closed
    webview.start(on_loaded)


if __name__ == "__main__":
    main()
