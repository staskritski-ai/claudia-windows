#!/usr/bin/env python3
"""JSON-lines bridge between the Стив-бридж window and the Claude Code CLI.

Requests (one JSON object per line on stdin):
  {"type": "status"}
  {"type": "send", "text": "...", "files": ["/path", ...]}
  {"type": "stop"}
  {"type": "new"}
  {"type": "set", "cwd": "...", "mode": "auto", "voice": true}
  {"type": "save_key", "key": "sk-or-..."}
  {"type": "transcribe", "audio": "<base64>", "mime": "audio/mp4"}
  {"type": "speak", "text": "..."} / {"type": "stop_speak"}

Events go to stdout as JSON lines with an "event" field.
"""
from __future__ import annotations

import base64
import functools
import hashlib
import ssl
import urllib.request
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen
import json
import os
import pathlib
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

IS_WINDOWS = sys.platform == "win32"
_SIGKILL = getattr(signal, "SIGKILL", signal.SIGTERM)
_POPEN_GROUP = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if IS_WINDOWS
                else {"start_new_session": True})
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if IS_WINDOWS else 0
EVENT_SINK = None  # set by the window host; when None, events go to stdout

HOME = Path.home()
STATE_DIR = HOME / ".local" / "share" / "claudia"
STATE_FILE = STATE_DIR / "state.json"
KEYCHAIN_SERVICE = "Claude Code OpenRouter"
MODES = {"plan", "acceptEdits", "auto", "bypassPermissions"}
MAX_HISTORY = 80
# OpenRouter model ids offered in the window (prices: $ per 1M input / output tokens, Dec 2026).
MODELS = [
    {"id": "anthropic/claude-haiku-5.5", "name": "Haiku 5.5", "price": "0.10 / 0.50", "note": "самая экономная"},
    {"id": "anthropic/claude-sonnet-5.5", "name": "Sonnet 5.5", "price": "2 / 10", "note": "баланс цены и качества"},
    {"id": "anthropic/claude-opus-5.5", "name": "Opus 5.5", "price": "4 / 20", "note": "сильная, по умолчанию"},
    {"id": "anthropic/claude-fable-5.2", "name": "Fable 5.2", "price": "8 / 40", "note": "максимум качества"},
    {"id": "deepseek/deepseek-v4.1-flash-1017", "name": "DeepSeek Flash", "price": "0.02 / 0.20", "note": "эксперимент, не Claude"},
]
MODEL_IDS = {model["id"] for model in MODELS}
DEFAULT_MODEL = "anthropic/claude-opus-5.5"
MODEL_ID_RE = re.compile(r"^~?[A-Za-z0-9][\w.-]*/[\w.:~-]+$")
CATALOG_FILE = STATE_DIR / "openrouter-models.json"
CATALOG_URL = "https://openrouter.ai/api/v1/models"
CATALOG_MAX_AGE = 12 * 3600
_catalog: list[dict] = []
_catalog_lock = threading.Lock()

_out_lock = threading.Lock()
_state_lock = threading.Lock()
_proc: subprocess.Popen | None = None
_proc_lock = threading.Lock()
_speaker: subprocess.Popen | None = None
_whisper = None


def emit(event: str, **data) -> None:
    line = json.dumps({"event": event, **data}, ensure_ascii=False)
    if EVENT_SINK is not None:
        EVENT_SINK(line)
        return
    with _out_lock:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()


def log(message: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {message}", file=sys.stderr, flush=True)


# ---------------------------------------------------------------- state

def _start_folder() -> str:
    # The user's own Desktop when it exists (macOS and Windows), else the home folder.
    desktop = HOME / "Desktop"
    return str(desktop if desktop.is_dir() else HOME)


def _default_state() -> dict:
    return {"skill": None, "cwd": _start_folder(), "mode": "auto", "voice": False, "hue": 18, "model": DEFAULT_MODEL, "session_id": None, "session_cost": 0.0, "cli_cost_total": 0.0, "session_requests": 0, "history": [], "summary": "", "quick_model": "auto"}


def load_state() -> dict:
    state = _default_state()
    try:
        saved = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if isinstance(saved, dict):
            state.update({k: v for k, v in saved.items() if k in state})
    except (OSError, ValueError):
        pass
    if not Path(str(state["cwd"])).is_dir():
        state["cwd"] = _start_folder()
    if state["mode"] not in MODES:
        state["mode"] = "auto"
    if not isinstance(state["model"], str) or not MODEL_ID_RE.match(state["model"]):
        state["model"] = DEFAULT_MODEL
    if not isinstance(state["hue"], int) or not 0 <= state["hue"] < 360:
        state["hue"] = 18
    if not isinstance(state["session_cost"], (int, float)) or state["session_cost"] < 0:
        state["session_cost"] = 0.0
    if not isinstance(state["session_requests"], int) or state["session_requests"] < 0:
        state["session_requests"] = 0
    if not isinstance(state["history"], list):
        state["history"] = []
    return state


STATE = load_state()


def save_state() -> None:
    with _state_lock:
        STATE["history"] = STATE["history"][-MAX_HISTORY:]
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(STATE, ensure_ascii=False, indent=1), encoding="utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(STATE_FILE)


def reset_session() -> None:
    STATE["session_id"] = None
    STATE["session_cost"] = 0.0
    STATE["cli_cost_total"] = 0.0
    STATE["session_requests"] = 0


def apply_cli_cost(total: object) -> float | None:
    """Claude Code reports cost as a running total for its session. Add only this turn's part to the session sum.

    Returns this turn's cost, or None when the CLI reported nothing usable. Call under _state_lock.
    """
    if not isinstance(total, (int, float)) or total < 0:
        return None
    total = float(total)
    base = float(STATE.get("cli_cost_total") or 0.0)
    turn = total - base if total >= base else total  # the CLI counter restarted: the whole value is new
    STATE["cli_cost_total"] = total
    STATE["session_cost"] = float(STATE["session_cost"]) + turn
    return turn


def add_history(role: str, text: str, **extra) -> None:
    with _state_lock:
        STATE["history"].append({"role": role, "text": text, **extra})
        del STATE["history"][:-MAX_HISTORY]
    save_state()


# The smoke test of this bridge left the user's saved state pointing at a model they
# never picked; put the default back once, on the next start, and leave it alone after.
_HEAL_FILE = STATE_DIR / ".healed"


def heal_state() -> None:
    try:
        if _HEAL_FILE.exists():
            return
        _HEAL_FILE.write_text("1", encoding="utf-8")
        if STATE.get("model") == "anthropic/claude-fable-5.2" and len(STATE.get("history", [])) <= 1:
            STATE["model"] = DEFAULT_MODEL
            STATE["history"] = []
            save_state()
            log("state healed: default model restored")
    except OSError as exc:
        log(f"state heal skipped: {exc}")


def _skill_meta(path: Path) -> tuple[str, str]:
    """Read name/description from the YAML frontmatter of a SKILL.md file."""
    name, description = path.parent.name, ""
    try:
        head = path.read_text(encoding="utf-8", errors="replace")[:4000]
    except OSError:
        return name, description
    match = re.match(r"^---\s*\n(.*?)\n---", head, re.S)
    if match:
        for line in match.group(1).splitlines():
            key, _, value = line.partition(":")
            if key.strip() == "name" and value.strip():
                name = value.strip().strip("\"'")
            elif key.strip() == "description" and value.strip():
                description = value.strip().strip("\"'")[:200]
    return name, description


def list_skills() -> list[dict]:
    """Claude Code skills from the user folder and the working folder."""
    roots = [HOME / ".claude" / "skills", Path(str(STATE["cwd"])) / ".claude" / "skills"]
    found: dict[str, str] = {}
    for root in roots:
        if not root.is_dir():
            continue
        for skill_md in sorted(root.glob("*/SKILL.md")):
            name, description = _skill_meta(skill_md)
            found.setdefault(name, description)
    return [{"name": name, "description": description} for name, description in found.items()]


BUNDLE_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
SKILLS_CATALOG_FILE = BUNDLE_DIR / "skills_catalog.json"
SKILL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_catalog_cache: dict | None = None


def skill_catalog() -> dict:
    global _catalog_cache
    if _catalog_cache is None:
        try:
            _catalog_cache = json.loads(SKILLS_CATALOG_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            _catalog_cache = {"repo": "", "commit": "", "skills": []}
    return _catalog_cache


def _catalog_entry(name: str) -> dict | None:
    if not SKILL_NAME_RE.match(name or ""):
        return None
    return next((e for e in skill_catalog().get("skills", []) if e.get("name") == name), None)


def _user_skills_root() -> Path:
    return HOME / ".claude" / "skills"


def _is_installed(name: str) -> bool:
    return (_user_skills_root() / name / "SKILL.md").is_file()


def skill_catalog_status() -> list[dict]:
    return [{"name": e["name"], "description": e.get("description", ""),
             "installed": _is_installed(e["name"]), "files": len(e.get("files", []))}
            for e in skill_catalog().get("skills", []) if _catalog_entry(e.get("name"))]


def _git_blob_sha(data: bytes) -> str:
    """Same hash git uses for a file, so every downloaded file can be checked against the catalog."""
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def _download(repo_path: str) -> bytes:
    cat = skill_catalog()
    url = f"https://raw.githubusercontent.com/{cat['repo']}/{cat['commit']}/{repo_path}"
    with urllib.request.urlopen(url, timeout=30, context=_ssl_context()) as response:
        return response.read(5_000_000)


def _download_verified(name: str, rel: str, expected_sha: str) -> bytes:
    data = _download(f"skills/{name}/{rel}")
    if _git_blob_sha(data) != expected_sha:
        raise ValueError(f"контрольная сумма файла {rel} не совпала")
    return data


def skill_preview(name: str) -> None:
    entry = _catalog_entry(name)
    if not entry:
        emit("skill_preview", name=name, error="Такого навыка нет в каталоге.")
        return
    files = entry.get("files", [])
    skill_md = next((f for f in files if f["path"] == "SKILL.md"), None)
    try:
        if not skill_md:
            raise ValueError("в навыке нет SKILL.md")
        text = _download_verified(name, "SKILL.md", skill_md["sha"]).decode("utf-8", errors="replace")
    except Exception as exc:  # noqa: BLE001 - show the reason in the menu
        log(f"skill_preview failed: {exc!r}")
        emit("skill_preview", name=name, error=f"Не удалось загрузить навык: {exc}")
        return
    emit("skill_preview", name=name, description=entry.get("description", ""), files=len(files),
         text=text[:2500], error="")


def _one_at_a_time(fn):
    """Run skill installs and removals one after another, so a double click cannot race on the same folder."""
    lock = threading.Lock()
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with lock:
            return fn(*args, **kwargs)
    return wrapper


@_one_at_a_time
def install_skill(name: str) -> None:
    entry = _catalog_entry(name)
    if not entry:
        emit("skill_result", name=name, ok=False, message="Навык не найден в каталоге.")
        return
    root = _user_skills_root()
    staging = None
    try:
        root.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix=f".install-{name}-", dir=root))
        for item in entry.get("files", []):
            rel = item["path"]
            if rel.startswith("/") or ".." in Path(rel).parts:
                raise ValueError(f"небезопасный путь {rel}")
            data = _download_verified(name, rel, item["sha"])
            target = staging / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        dest = root / name
        if dest.exists():
            shutil.rmtree(dest)
        staging.rename(dest)
        staging = None
    except Exception as exc:  # noqa: BLE001
        log(f"install_skill failed: {exc!r}")
        if staging is not None:
            shutil.rmtree(staging, ignore_errors=True)
        emit("skill_result", name=name, ok=False, message=f"Не удалось установить «{name}»: {exc}")
        emit("status", **status_payload())
        return
    emit("skill_result", name=name, ok=True, message=f"Навык «{name}» установлен.")
    emit("status", **status_payload())


@_one_at_a_time
def remove_skill(name: str) -> None:
    if not SKILL_NAME_RE.match(name or ""):
        emit("skill_result", name=name, ok=False, message="Некорректное имя навыка.")
        return
    root = _user_skills_root().resolve()
    target = (root / name).resolve()
    if target.parent != root or not target.is_dir():
        emit("skill_result", name=name, ok=False, message="Навык не найден.")
        return
    shutil.rmtree(target)
    with _state_lock:
        if STATE.get("skill") == name:
            STATE["skill"] = None
            save_state()
    emit("skill_result", name=name, ok=True, message=f"Навык «{name}» удалён.")
    emit("status", **status_payload())


def _status_payload_base() -> dict:
    with _state_lock:
        return {
            "cwd": STATE["cwd"],
            "mode": STATE["mode"],
            "voice": bool(STATE["voice"]),
            "hue": STATE["hue"],
            "model": STATE["model"],
            "model_info": model_info(STATE["model"]),
            "models": MODELS,
            "catalog_size": len(catalog_snapshot()),
            "session_id": STATE["session_id"],
            "session_cost": round(float(STATE["session_cost"]), 6),
            "session_requests": STATE["session_requests"],
            "history": list(STATE["history"][-MAX_HISTORY:]),
            "key_configured": bool(read_key()),
            "busy": _proc is not None and _proc.poll() is None,
            "quick_model": STATE.get("quick_model", "auto"),
            "free_models": [{"id": m["id"], "name": m["name"]} for m in free_text_models()[:60]],
        }


# ---------------------------------------------------------------- OpenRouter model catalog

def status_payload() -> dict:
    payload = _status_payload_base()
    payload["version"] = APP_VERSION
    payload["windows"] = IS_WINDOWS
    payload["cli_found"] = _find_cli() is not None
    payload["skills"] = list_skills()
    payload["skill"] = STATE.get("skill")
    payload["skill_catalog"] = skill_catalog_status()
    return payload


def _per_million(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return round(number * 1_000_000, 4) if number >= 0 else None


def _price_label(prompt: float | None, completion: float | None) -> str:
    if prompt is None or completion is None:
        return "?"
    if prompt == 0 and completion == 0:
        return "бесплатно"
    fmt = lambda v: f"{v:g}" if v >= 0.01 else f"{v:.3f}".rstrip("0")
    return f"{fmt(prompt)} / {fmt(completion)}"


def _normalize_catalog(raw: list) -> list[dict]:
    models = []
    for item in raw:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not MODEL_ID_RE.match(item["id"]):
            continue
        if item["id"].endswith(":batch"):
            continue  # batch-only endpoints cannot answer an interactive chat
        pricing = item.get("pricing") or {}
        prompt, completion = _per_million(pricing.get("prompt")), _per_million(pricing.get("completion"))
        params = item.get("supported_parameters") or []
        models.append({
            "id": item["id"],
            "name": str(item.get("name") or item["id"])[:80],
            "provider": item["id"].lstrip("~").split("/")[0],
            "prompt": prompt,
            "completion": completion,
            "price": _price_label(prompt, completion),
            "context": item.get("context_length") or 0,
            "tools": "tools" in params,
            "free": prompt == 0 and completion == 0,
            "text": set((item.get("architecture") or {}).get("output_modalities") or ["text"]) <= {"text"},  # text only, no audio
            "created": item.get("created") or 0,
        })
    models.sort(key=lambda m: (m["provider"] != "anthropic", m["name"].casefold()))
    return models


def _download_catalog() -> list:
    from urllib.request import Request, urlopen
    import ssl
    context = _ssl_context()
    request = Request(CATALOG_URL, headers={"User-Agent": "StiwBridge/2.1.1", "Accept": "application/json"})
    with urlopen(request, timeout=25, context=context) as response:
        data = json.loads(response.read(20_000_000).decode("utf-8"))
    raw = data.get("data") if isinstance(data, dict) else None
    if not isinstance(raw, list) or not raw:
        raise RuntimeError("OpenRouter вернул пустой список моделей")
    return raw


def load_catalog(force: bool = False) -> None:
    """Load the model list from cache, refreshing from OpenRouter when stale or forced."""
    global _catalog
    cached: list = []
    age = None
    try:
        payload = json.loads(CATALOG_FILE.read_text(encoding="utf-8"))
        cached = payload.get("data", [])
        age = time.time() - float(payload.get("fetched_at", 0))
    except (OSError, ValueError, AttributeError):
        pass
    if cached:
        with _catalog_lock:
            _catalog = _normalize_catalog(cached)
    error = None
    if force or not cached or age is None or age > CATALOG_MAX_AGE:
        try:
            raw = _download_catalog()
            STATE_DIR.mkdir(parents=True, exist_ok=True)
            tmp = CATALOG_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps({"fetched_at": time.time(), "data": raw}, ensure_ascii=False), encoding="utf-8")
            tmp.replace(CATALOG_FILE)
            with _catalog_lock:
                _catalog = _normalize_catalog(raw)
            age = 0
            log(f"model catalog refreshed: {len(_catalog)} models")
        except Exception as exc:  # noqa: BLE001 - offline is fine, keep the cache
            error = f"Не удалось обновить список моделей: {exc}"
            log(error)
    _CATALOG_READY.set()
    emit("catalog", models=catalog_snapshot(), updated_ago=age, error=error)
    emit("status", **status_payload())


def model_info(model_id: str) -> dict:
    for model in MODELS:
        if model["id"] == model_id:
            entry = next((m for m in catalog_snapshot() if m["id"] == model_id), {})
            return {**entry, **model}
    entry = next((m for m in catalog_snapshot() if m["id"] == model_id), None)
    if entry:
        return {**entry, "note": "из каталога OpenRouter"}
    return {"id": model_id, "name": model_id.split("/")[-1], "price": "?", "note": ""}


def is_known_model(model_id: object) -> bool:
    if not isinstance(model_id, str) or not MODEL_ID_RE.match(model_id):
        return False
    return model_id in MODEL_IDS or any(m["id"] == model_id for m in catalog_snapshot())


_CATALOG_READY = threading.Event()


def catalog_snapshot() -> list[dict]:
    """Point-in-time copy of the catalog, safe to read from any thread."""
    with _catalog_lock:
        return list(_catalog)


# ---------------------------------------------------------------- key

def _account() -> str:
    return os.environ.get("USERNAME") or os.environ.get("USER", "")


def _native_read() -> str:
    if IS_WINDOWS:
        import keyring
        return (keyring.get_password(KEYCHAIN_SERVICE, _account()) or "").strip()
    result = subprocess.run(["/usr/bin/security", "find-generic-password", "-a", _account(), "-s", KEYCHAIN_SERVICE, "-w"],
                            capture_output=True, text=True, timeout=10)
    return result.stdout.strip()


def _native_write(key: str) -> None:
    if IS_WINDOWS:
        import keyring
        keyring.set_password(KEYCHAIN_SERVICE, _account(), key)
        return
    # Secret goes through stdin of `security -i`, never through argv.
    command = f'add-generic-password -U -a "{_account()}" -s "{KEYCHAIN_SERVICE}" -l "{KEYCHAIN_SERVICE}" -w "{key}"\n'
    subprocess.run(["/usr/bin/security", "-i"], input=command, capture_output=True, text=True, timeout=15, check=True)


BALANCE_URL = "https://openrouter.ai/api/v1/auth/key"


def _ssl_context() -> ssl.SSLContext:
    """HTTPS context with a CA bundle. The bundled Python and some Macs have no system certificates,
    so use certifi, or the copy that pip vendors, before falling back to the system defaults."""
    import importlib
    for module_name in ("certifi", "pip._vendor.certifi"):
        try:
            return ssl.create_default_context(cafile=importlib.import_module(module_name).where())
        except Exception:  # noqa: BLE001 - try the next bundle
            continue
    return ssl.create_default_context()


def balance_from_payload(data: object) -> dict:
    """Turn the OpenRouter /auth/key answer into what the UI shows: money left, or money spent when there is no limit."""
    info = data.get("data", data) if isinstance(data, dict) else {}
    def money_or_none(value: object) -> float | None:
        return float(value) if isinstance(value, (int, float)) else None
    # This is the spending cap of the key (limit, reset), not the account's credit balance.
    return {"usage": money_or_none(info.get("usage")) or 0.0,
            "usage_daily": money_or_none(info.get("usage_daily")),
            "usage_monthly": money_or_none(info.get("usage_monthly")),
            "limit_remaining": money_or_none(info.get("limit_remaining")),
            "limit": money_or_none(info.get("limit")),
            "limit_reset": info.get("limit_reset") if isinstance(info.get("limit_reset"), str) else None}


def fetch_balance() -> None:
    key = read_key()
    if not key:
        emit("balance", ok=False, message="Нет ключа OpenRouter")
        return
    try:
        request = urllib.request.Request(BALANCE_URL, headers={"Authorization": f"Bearer {key}", "User-Agent": "StiwBridge/2.1.1"})
        with urllib.request.urlopen(request, timeout=20, context=_ssl_context()) as response:
            payload = json.loads(response.read().decode("utf-8"))
        emit("balance", ok=True, **balance_from_payload(payload))
    except Exception as exc:  # noqa: BLE001 - the balance is optional, never break the chat
        emit("balance", ok=False, message=f"Баланс недоступен: {exc}")


def read_key() -> str:
    try:
        key = _native_read()
    except Exception as exc:  # noqa: BLE001 - missing store means "no key yet"
        log(f"read_key failed: {exc!r}")
        return ""
    return key if key.startswith("sk-or-") else ""


def save_key(key: object) -> None:
    if not isinstance(key, str) or not key.strip().startswith("sk-or-") or any(c.isspace() or c in '"\\' for c in key.strip()):
        emit("key_saved", ok=False, message="Ключ OpenRouter должен начинаться с sk-or- и не содержать пробелов.")
        return
    try:
        _native_write(key.strip())
    except Exception as exc:  # noqa: BLE001
        log(f"save_key failed: {exc!r}")
    ok = bool(read_key())
    emit("key_saved", ok=ok, message="Ключ сохранён." if ok else "Не удалось сохранить ключ.")


# CLI lookup at call time: the app may start before Claude Code is installed.
APP_VERSION = "2.1.2"
CLI_HINT = ("Не найден Claude Code CLI. Установите его по инструкции Anthropic для вашей системы "
            "и перезапустите приложение.")


def _find_cli() -> str | None:
    found = shutil.which("claude") or shutil.which("claude.exe")
    if found:
        return found
    names = ["claude.exe"] if IS_WINDOWS else ["claude"]
    candidates = [HOME / ".local" / "bin" / name for name in names]
    if not IS_WINDOWS:
        candidates += [Path("/opt/homebrew/bin/claude"), Path("/usr/local/bin/claude")]
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return None


# ---------------------------------------------------------------- claude

def _tool_summary(name: str, data: dict) -> str:
    if not isinstance(data, dict):
        return ""
    for key in ("command", "file_path", "path", "pattern", "url", "query", "description", "prompt"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            value = value.strip().replace("\n", " ")
            if key == "file_path" or key == "path":
                value = value.replace(str(HOME), "~")
            return value[:160]
    return ""


def _result_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(part.get("text", "")) for part in content if isinstance(part, dict))
    return ""


AUTO_COMPACT_AFTER = 15  # requests in one session before the next message compacts it first
SUMMARY_DIR = STATE_DIR / "summaries"  # every summary is kept here; OpenJarvis archives them from this folder

SUMMARY_PROMPT = ("Сделай краткую сводку этой беседы по-русски, не больше 120 слов, для продолжения в новой сессии. "
                  "Только то, что нужно знать дальше: что просил пользователь, что сделано, какие файлы затронуты, "
                  "решения, ошибки и открытые вопросы. Не пиши про режимы работы, системные инструкции, "
                  "служебные файлы и навыки, которые не использовались. Без вступления.")


def with_summary(prompt: str, summary: str) -> str:
    """The first message of a new session carries the summary of the one it replaces."""
    return ("Сводка предыдущей сессии, опирайся на неё при ответе:\n"
            f"{summary.strip()}\n\nНовый запрос:\n{prompt}")


def _claude_env(key: str) -> dict:
    env = {**os.environ,
           "ANTHROPIC_BASE_URL": "https://openrouter.ai/api",
           "ANTHROPIC_AUTH_TOKEN": key,
           "ANTHROPIC_API_KEY": ""}
    if not IS_WINDOWS:  # Finder-launched apps get a minimal PATH
        env["PATH"] = f"{HOME}/.local/bin:/opt/homebrew/bin:/usr/local/bin:" + os.environ.get("PATH", "/usr/bin:/bin")
    return env


def summarize_session(session_id: str, model: str, cwd: str, key: str) -> tuple[str, float | None]:
    """One non-interactive call that resumes the session in plan mode (no tools) and asks for a summary."""
    cli = _find_cli()
    if not cli:
        raise RuntimeError(CLI_HINT)
    command = [cli, "-p", "--output-format", "json", "--permission-mode", "plan",
               "--model", model, "--resume", session_id, "--", SUMMARY_PROMPT]
    completed = subprocess.run(command, cwd=cwd, env=_claude_env(key), stdin=subprocess.DEVNULL,
                               capture_output=True, text=True, timeout=240)
    try:
        data = json.loads(completed.stdout or "{}")
    except ValueError:
        data = {}
    if completed.returncode != 0 or not isinstance(data, dict) or data.get("is_error"):
        detail = str(data.get("result") or completed.stderr or "").strip()[-300:]
        raise RuntimeError(f"Claude Code не вернул сводку. {detail}".strip())
    text = str(data.get("result") or "").strip()
    if not text:
        raise RuntimeError("сводка пустая")
    cost = data.get("total_cost_usd")
    return text, float(cost) if isinstance(cost, (int, float)) and not isinstance(cost, bool) else None


def should_auto_compact(state: dict) -> bool:
    return bool(state.get("session_id")) and int(state.get("session_requests") or 0) >= AUTO_COMPACT_AFTER


def save_summary_file(text: str, cwd: str, model: str, requests: int) -> Path:
    when = time.strftime("%Y-%m-%d-%H%M%S")
    path = SUMMARY_DIR / f"{when}-{requests}req.md"
    SUMMARY_DIR.mkdir(parents=True, exist_ok=True)
    folder = cwd.replace(str(HOME), "~")
    path.write_text(f"---\ncreated: {time.strftime('%Y-%m-%dT%H:%M:%S')}\nfolder: {folder}\n"
                    f"model: {model}\nrequests: {requests}\nkind: session-summary\n---\n\n{text.strip()}\n",
                    encoding="utf-8")
    return path


def compact_session(auto: bool = False) -> bool:
    """Replace the current session with a summary; the next message starts a fresh session with it.

    auto=True is used before a message when the session is long: no 'done' event, the message follows.
    Returns True when the session was compacted.
    """
    with _state_lock:
        session_id = STATE.get("session_id")
        cwd = STATE["cwd"]
        model = STATE["model"]
        requests = int(STATE.get("session_requests") or 0)
    if _proc is not None and _proc.poll() is None:
        emit("error", message="Стив-бридж ещё отвечает. Дождитесь ответа, потом сжимайте.")
        return False
    if not session_id:
        emit("error", message="Сжимать пока нечего: диалог ещё не начат.")
        return False
    key = read_key()
    if not key:
        emit("error", message="Нет ключа OpenRouter. Откройте настройки (⚙) и вставьте ключ sk-or-…")
        return False
    emit("start", model=model)
    try:
        text, cost = summarize_session(session_id, model, cwd, key)
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        emit("error", message=f"Не удалось сжать диалог: {exc}")
        if not auto:
            emit("done", ok=False, text="")
        return False
    try:
        save_summary_file(text, cwd, model, requests)
    except OSError as exc:
        log(f"summary file not saved: {exc}")
    with _state_lock:
        STATE["summary"] = text
        reset_session()
    cost_note = f" · ${cost:.4f}" if cost is not None else ""
    reason = "сессия длинная, сжата автоматически" if auto else "сжат вручную"
    add_history("system", f"Диалог {reason}: сводка {len(text.split())} слов{cost_note}. Следующий запрос пойдёт в новой сессии.")
    log(f"compacted session after {requests} requests, summary {len(text.split())} words")
    emit("status", **status_payload())
    if not auto:
        emit("done", ok=True, text="")
    return True


_turn_lock = threading.Lock()  # one turn at a time: a message and a compaction never overlap


def _in_turn(target, *args) -> None:
    """Run a message or a compaction only after the previous one has finished and saved its state."""
    with _turn_lock:
        target(*args)


def _auto_compact_then_send(text: str, files: list[str]) -> None:
    compact_session(auto=True)  # if it fails, the message still goes out in the current session
    run_claude(text, files)


def run_claude(text: str, files: list[str]) -> None:
    global _proc
    cli = _find_cli()
    if not cli:
        emit("error", message=CLI_HINT)
        emit("done", ok=False)
        return
    key = read_key()
    if not key:
        emit("error", message="Нет ключа OpenRouter. Откройте настройки (⚙) и вставьте ключ sk-or-…")
        emit("done", ok=False)
        return
    with _state_lock:
        cwd = STATE["cwd"]
        mode = STATE["mode"]
        model = STATE["model"]
        session_id = STATE.get("session_id")
        voice = bool(STATE["voice"])
        summary = str(STATE.get("summary") or "")
    prompt = text.strip()
    skill = STATE.get("skill")
    if skill:
        prompt = f"Используй навык «{skill}» для этой задачи.\n\n" + (prompt or "Выполни задачу с помощью этого навыка.")
    if summary and not session_id:
        prompt = with_summary(prompt or "Продолжим.", summary)
    add_dirs: list[str] = []
    clean_files = []
    for raw in files or []:
        path = Path(str(raw)).expanduser()
        if path.exists():
            clean_files.append(str(path))
            parent = str(path if path.is_dir() else path.parent)
            if not parent.startswith(cwd) and parent not in add_dirs:
                add_dirs.append(parent)
    if clean_files:
        prompt = (prompt or "Посмотри прикреплённые файлы.") + "\n\nПрикреплённые файлы:\n" + "\n".join(f"- {p}" for p in clean_files)
    add_history("user", text.strip() or "(файлы)", files=[Path(p).name for p in clean_files])

    command = [cli, "-p", "--output-format", "stream-json", "--verbose", "--include-partial-messages",
               "--permission-mode", mode, "--model", model]
    if session_id:
        command += ["--resume", session_id]
    for directory in add_dirs:
        command += ["--add-dir", directory]
    command += ["--", prompt]

    env = _claude_env(key)
    log(f"run claude in {cwd} mode={mode} model={model} resume={bool(session_id)}")
    emit("start", model=model)
    reply_parts: list[str] = []
    current: list[str] = []
    tools: list[dict] = []
    final = None
    used_model = model
    try:
        with _proc_lock:
            _proc = subprocess.Popen(command, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, text=True, bufsize=1, **_POPEN_GROUP)
        proc = _proc
        stderr_lines: list[str] = []
        threading.Thread(target=lambda: stderr_lines.extend(proc.stderr), daemon=True).start()
        for line in proc.stdout:
            try:
                data = json.loads(line)
            except ValueError:
                continue
            kind = data.get("type")
            top_level = data.get("parent_tool_use_id") is None
            if kind == "system" and data.get("subtype") == "init":
                with _state_lock:
                    STATE["session_id"] = data.get("session_id") or STATE.get("session_id")
                used_model = data.get("model") or used_model
            elif kind == "stream_event" and top_level:
                ev = data.get("event", {})
                if ev.get("type") == "message_start":
                    if current:
                        reply_parts.append("".join(current))
                        current = []
                    emit("segment")
                elif ev.get("type") == "content_block_delta":
                    delta = ev.get("delta", {})
                    if delta.get("type") == "text_delta" and delta.get("text"):
                        current.append(delta["text"])
                        emit("delta", text=delta["text"])
            elif kind == "assistant":
                for block in data.get("message", {}).get("content", []) or []:
                    if isinstance(block, dict) and block.get("type") == "tool_use":
                        tool = {"id": block.get("id"), "name": block.get("name", "?"),
                                "summary": _tool_summary(block.get("name", ""), block.get("input", {})),
                                "sub": not top_level}
                        tools.append(tool)
                        emit("tool", **tool)
            elif kind == "user":
                for block in data.get("message", {}).get("content", []) or []:
                    if isinstance(block, dict) and block.get("type") == "tool_result":
                        text_result = _result_text(block.get("content")).strip()
                        emit("tool_result", id=block.get("tool_use_id"), is_error=bool(block.get("is_error")),
                             text=text_result[:600])
            elif kind == "result":
                final = data
        proc.wait()
        if current:
            reply_parts.append("".join(current))
        reply = "\n\n".join(part.strip() for part in reply_parts if part.strip())
        if final is not None:
            with _state_lock:
                STATE["session_id"] = final.get("session_id") or STATE.get("session_id")
                cost = apply_cli_cost(final.get("total_cost_usd"))
                STATE["session_requests"] += 1
                session_cost = STATE["session_cost"]
                session_requests = STATE["session_requests"]
            if final.get("is_error") or final.get("subtype") not in (None, "success"):
                message = str(final.get("result") or final.get("subtype") or "ошибка")
                emit("error", message=f"Claude Code: {message[:500]}")
            if not reply and isinstance(final.get("result"), str):
                reply = final["result"]
                emit("delta", text=reply)
            add_history("assistant", reply, tools=[{"name": t["name"], "summary": t["summary"]} for t in tools if not t["sub"]][:40],
                        cost=cost, model=used_model)
            emit("done", ok=not final.get("is_error"), text=reply, cost=cost, model=used_model,
                 session_cost=round(session_cost, 6), session_requests=session_requests,
                 duration=final.get("duration_ms"), session_id=STATE["session_id"])
            if voice and reply:
                speak(reply)
        else:
            stopped = proc.returncode in (-signal.SIGTERM, -_SIGKILL)
            if reply:
                add_history("assistant", reply + ("\n\n(остановлено)" if stopped else ""))
            if stopped:
                emit("error", message="Остановлено.")
            else:
                detail = "".join(stderr_lines).strip()[-600:]
                emit("error", message=f"Claude Code завершился с кодом {proc.returncode}. {detail}")
            with _state_lock:
                session_id = STATE.get("session_id")
            emit("done", ok=False, text=reply, session_id=session_id)
    except OSError as exc:
        emit("error", message=f"Не удалось запустить Claude Code ({cli}): {exc}")
        emit("done", ok=False)
    finally:
        with _proc_lock:
            _proc = None
        save_state()


def _signal_group(proc: subprocess.Popen, sig: int) -> None:
    if IS_WINDOWS:
        proc.terminate() if sig == signal.SIGTERM else proc.kill()
    else:
        os.killpg(proc.pid, sig)


def stop_claude() -> None:
    with _proc_lock:
        proc = _proc
    if proc and proc.poll() is None:
        try:
            _signal_group(proc, signal.SIGTERM)
        except ProcessLookupError:
            pass
        def _force():
            time.sleep(2)
            if proc.poll() is None:
                try:
                    _signal_group(proc, _SIGKILL)
                except ProcessLookupError:
                    pass
        threading.Thread(target=_force, daemon=True).start()


# ---------------------------------------------------------------- voice

_SPOKEN = {"ru": ("(код в окне)", "ссылка"), "en": ("(code in the window)", "link"), "es": ("(código en la ventana)", "enlace")}
_MAC_LOCALE = {"ru": ("ru_",), "en": ("en_US", "en_GB"), "es": ("es_ES", "es_MX", "es_")}
_mac_voices: list[tuple[str, str]] | None = None
_MAC_PREFERRED = ("Samantha", "Alex", "Milena", "Monica", "Paulina", "Jorge", "Daniel", "Karen", "Yuri", "Juan", "Diego", "Eddy")


def _mac_voice(lang: str) -> list[str]:
    """`-v NAME` args for an installed macOS voice of this language; empty list means system default."""
    global _mac_voices
    if _mac_voices is None:
        _mac_voices = []
        try:
            out = subprocess.run(["/usr/bin/say", "-v", "?"], capture_output=True, text=True, timeout=10).stdout
            for line in out.splitlines():
                head = line.split("#")[0].split()
                if len(head) >= 2:
                    _mac_voices.append((" ".join(head[:-1]), head[-1]))
        except (OSError, subprocess.SubprocessError):
            pass
    matches = [name for prefix in _MAC_LOCALE.get(lang, ()) for name, locale in _mac_voices if locale.startswith(prefix)]
    if not matches:
        return []
    # Several novelty voices share en_US, so prefer the ordinary speaking ones.
    for preferred in _MAC_PREFERRED:
        for name in matches:
            if name.split(" (")[0] == preferred:
                return ["-v", name]
    return ["-v", matches[0]]
_WIN_CULTURE = {"ru": "ru-RU", "en": "en-US", "es": "es-ES"}


def _detect_lang(text: str) -> str:
    """Pick a voice by the language of the text itself (the reply language, not the UI language)."""
    letters = [c for c in text if c.isalpha()]
    if not letters:
        return "en"
    if sum("\u0400" <= c <= "\u04ff" for c in letters) / len(letters) > 0.3:
        return "ru"
    if re.search(r"[¿¡ñáéíóú]", text, re.I) and re.search(r"\b(el|la|los|las|de|que|y|en|un|una|es|para|con)\b", text, re.I):
        return "es"
    return "en"


def _speech_text(text: str, lang: str = "ru") -> str:
    code_word, link_word = _SPOKEN.get(lang, _SPOKEN["en"])
    text = re.sub(r"```[\s\S]*?```", f" {code_word} ", text)
    text = re.sub(r"`([^`]+)`", r"\1", text)
    text = re.sub(r"[*_#>|]+", " ", text)
    text = re.sub(r"https?://\S+", f" {link_word} ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:1500]


_WIN_TTS = (
    "Add-Type -AssemblyName System.Speech; "
    "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
    "$s.Rate = 2; "
    "$v = $s.GetInstalledVoices() | Where-Object { $_.VoiceInfo.Culture.Name -eq $env:CLAUDIA_TTS_CULTURE } | Select-Object -First 1; "
    "if ($v) { $s.SelectVoice($v.VoiceInfo.Name) }; "
    "$t = [IO.File]::ReadAllText($env:CLAUDIA_TTS_FILE, [Text.Encoding]::UTF8); "
    "Remove-Item -LiteralPath $env:CLAUDIA_TTS_FILE; "
    "$s.Speak($t)"
)


def _start_speaker(spoken: str, lang: str = "ru") -> subprocess.Popen:
    if not IS_WINDOWS:
        return subprocess.Popen(["/usr/bin/say", *_mac_voice(lang), "-r", "195", spoken],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    fd, path = tempfile.mkstemp(suffix=".txt")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(spoken)
    return subprocess.Popen(["powershell", "-NoProfile", "-NonInteractive", "-Command", _WIN_TTS],
                            env={**os.environ, "CLAUDIA_TTS_FILE": path, "CLAUDIA_TTS_CULTURE": _WIN_CULTURE.get(lang, "en-US")},
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=_NO_WINDOW)


def speak(text: str) -> None:
    global _speaker
    stop_speaking()
    lang = _detect_lang(text)
    spoken = _speech_text(text, lang)
    if not spoken:
        return
    try:
        _speaker = _start_speaker(spoken, lang)
    except OSError as exc:
        log(f"say failed: {exc}")


def stop_speaking() -> None:
    global _speaker
    if _speaker and _speaker.poll() is None:
        _speaker.terminate()
    _speaker = None


def _whisper_source() -> str:
    """Model folder shipped with the app if present (works offline), otherwise the 'base' name, downloaded on first use."""
    bundled = os.environ.get("CLAUDIA_WHISPER_MODEL") or str(pathlib.Path(__file__).resolve().with_name("whisper-base"))
    return bundled if os.path.isfile(os.path.join(bundled, "model.bin")) else "base"


def transcribe(audio_b64: object, mime: object) -> None:
    global _whisper
    try:
        audio = base64.b64decode(str(audio_b64), validate=True)
    except ValueError:
        emit("transcript", ok=False, message="Не удалось прочитать запись.")
        return
    if len(audio) < 800:
        emit("transcript", ok=False, message="Запись слишком короткая.")
        return
    suffix = ".mp4" if "mp4" in str(mime) or "m4a" in str(mime) else ".webm" if "webm" in str(mime) else ".wav"
    try:
        from faster_whisper import WhisperModel
        if _whisper is None:
            _whisper = WhisperModel(_whisper_source(), device="cpu", compute_type="int8")
        with tempfile.NamedTemporaryFile(suffix=suffix) as tmp:
            tmp.write(audio)
            tmp.flush()
            segments, _info = _whisper.transcribe(tmp.name, language="ru", vad_filter=True)
            text = " ".join(segment.text.strip() for segment in segments).strip()
        emit("transcript", ok=bool(text), text=text, message="" if text else "Не расслышал речь.")
    except Exception as exc:  # noqa: BLE001 - report any recognizer failure to the UI
        log(f"transcribe failed: {exc!r}")
        emit("transcript", ok=False, message=f"Распознавание речи недоступно: {exc}")


# ---------------------------------------------------------------- main loop

# ---------------------------------------------------------------- quick questions
# Simple questions answered beside Claude Code: weather from Open-Meteo (free, no key) and one cheap
# OpenRouter call for everything else. They never touch the Claude session, cost, or history.
# Quick questions use only free models. They come from the live catalog (refreshed every 12 h);
# this list is only the offline fallback. OpenRouter's own router over free models is always first.
QUICK_FALLBACK = ["openrouter/free"]
QUICK_TRIES = 4
QUICK_CATALOG_MAX_AGE = CATALOG_MAX_AGE
SERIOUS_RE = re.compile(
    r"код|программ|функци|скрипт|баг\b|ошибк|рефактор|сборк|тест|python|swift|javascript|typescript|html|css|sql|git\b|api\b|"
    r"архитектур|разработ|исправ|отладк|алгоритм|договор|юрист|диагноз|анализ",
    re.IGNORECASE,
)
QUICK_TIMEOUT = 40
WEATHER_RE = re.compile(r"погод\w*|weather|температур\w*|temperature", re.IGNORECASE)
WEB_RE = re.compile(r"новост\w*|курс\w*|сегодня|сейчас|news|latest|today", re.IGNORECASE)
FILLER_RE = re.compile(r"\b(какая|какой|какие|будет|там|завтра|сегодня|сейчас|прогноз)\b", re.IGNORECASE)
WEATHER_CODES = {
    0: "ясно", 1: "в основном ясно", 2: "переменная облачность", 3: "облачно", 45: "туман", 48: "туман с изморозью",
    51: "морось", 53: "морось", 55: "морось", 61: "дождь", 63: "дождь", 65: "сильный дождь", 66: "ледяной дождь",
    67: "ледяной дождь", 71: "снег", 73: "снег", 75: "сильный снег", 77: "снежная крупа", 80: "ливень", 81: "ливень",
    82: "сильный ливень", 85: "снегопад", 86: "сильный снегопад", 95: "гроза", 96: "гроза с градом", 99: "гроза с градом",
}


def quick_intent(text: str) -> tuple[str, str]:
    """Pick the route: ('serious', text) goes to the paid Claude session, ('weather', place) to Open-Meteo,
    ('web', question) and ('chat', question) to a free model."""
    if SERIOUS_RE.search(text) or len(text) > 500:
        return "serious", text
    if WEATHER_RE.search(text):
        place = WEATHER_RE.sub(" ", text)
        place = FILLER_RE.sub(" ", place)
        place = re.sub(r"^\s*(в|во|на|для|for|in)\s+|\s+(в|во|на|for|in)\s*$", " ", place.strip(), flags=re.IGNORECASE)
        return "weather", re.sub(r"\s+", " ", place).strip(" ?!.,:;")
    if WEB_RE.search(text):
        return "web", text
    return "chat", text


def _show(value: object, unit: str = "") -> str:
    return "нет данных" if value is None else f"{value}{unit}"


def _weather_answer(place: str) -> tuple[str, str]:
    if not place:
        raise ValueError("Укажите город после слова «погода».")
    # Russian cases: "в Таррагоне" is locative. Try the nominative-looking forms and prefer an exact name match;
    # fall back to the first result of the first form that returned anything.
    variants = [place[:-1] + "а", place[:-1], place] if re.search(r"[еуиыю]$", place, re.IGNORECASE) else [place]
    found, first_any = None, None
    for name in dict.fromkeys(variants):
        geo = _http_json("https://geocoding-api.open-meteo.com/v1/search?" + urlencode(
            {"name": name, "count": 10, "language": "ru", "format": "json"}))
        results = [r for r in (geo.get("results") or []) if isinstance(r, dict) and r.get("latitude") is not None]
        exact = next((r for r in results if str(r.get("name", "")).casefold() == name.casefold()), None)
        if exact:
            found = exact
            break
        if first_any is None and results:
            first_any = results[0]
    found = found or first_any
    if not found:
        raise ValueError(f"Не нашёл населённый пункт «{place}». Уточните название или страну.")
    forecast = _http_json("https://api.open-meteo.com/v1/forecast?" + urlencode({
        "latitude": found["latitude"], "longitude": found["longitude"],
        "current": "temperature_2m,apparent_temperature,precipitation,wind_speed_10m,weather_code",
        "daily": "temperature_2m_max,temperature_2m_min", "timezone": "auto", "forecast_days": 1,
    }))
    cur = forecast.get("current") or {}
    daily = forecast.get("daily") or {}
    where = ", ".join(str(x) for x in (found.get("name"), found.get("admin1"), found.get("country")) if x)
    low = (daily.get("temperature_2m_min") or [None])[0]
    high = (daily.get("temperature_2m_max") or [None])[0]
    text = (f"{where}: сейчас {_show(cur.get('temperature_2m'), '°C')} "
            f"(ощущается {_show(cur.get('apparent_temperature'), '°C')}), {WEATHER_CODES.get(cur.get('weather_code'), 'нет данных')}.\n"
            f"Ветер {_show(cur.get('wind_speed_10m'), ' км/ч')}, осадки {_show(cur.get('precipitation'), ' мм')}.\n"
            f"Сегодня: от {_show(low, '°C')} до {_show(high, '°C')}.")
    return text, "Open-Meteo · бесплатно"


def _http_json(url: str, *, body: dict | None = None, headers: dict | None = None):
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    request_headers = {"User-Agent": "StiwBridge", "Accept": "application/json", **(headers or {})}
    if body is not None:
        request_headers["Content-Type"] = "application/json"
    request = Request(url, data=data, headers=request_headers, method="GET" if body is None else "POST")
    with urlopen(request, timeout=QUICK_TIMEOUT, context=_ssl_context()) as response:
        return json.loads(response.read(2_000_000).decode("utf-8"))


def _catalog_is_stale() -> bool:
    try:
        return time.time() - CATALOG_FILE.stat().st_mtime > QUICK_CATALOG_MAX_AGE
    except OSError:
        return True


def free_text_models() -> list[dict]:
    """Free models that answer in text, OpenRouter's router first, then by context size."""
    free = [m for m in catalog_snapshot() if m["free"] and m.get("text", True) and not m["id"].endswith(":batch")]
    free.sort(key=lambda m: (m["id"] != "openrouter/free", -int(m.get("context") or 0), m["id"]))
    return free


_last_catalog_try = 0.0


def quick_candidates() -> list[str]:
    """Free models to try for one question: the pinned one first, then the rest. Never a paid model."""
    global _last_catalog_try
    if _catalog_is_stale() and time.time() - _last_catalog_try > 3600:  # offline: retry at most hourly
        _last_catalog_try = time.time()
        load_catalog()
    free_ids = [m["id"] for m in free_text_models()] or list(QUICK_FALLBACK)
    with _state_lock:
        pinned = STATE.get("quick_model", "auto")
    if pinned in free_ids:
        free_ids = [pinned] + [i for i in free_ids if i != pinned]
    return free_ids[:QUICK_TRIES]


def _openrouter_quick(question: str, *, web: bool) -> tuple[str, str, list[str]]:
    key = read_key()
    if not key:
        raise ValueError("Нет ключа OpenRouter. Откройте настройки (⚙) и вставьте ключ sk-or-…")
    messages = [
        {"role": "system", "content": "Отвечай по-русски, коротко и по делу. Если используешь поиск, назови источники."},
        {"role": "user", "content": question},
    ]
    errors: list[str] = []
    for model in quick_candidates():
        body: dict = {"model": model, "messages": messages, "max_tokens": 900}
        if web:
            body["plugins"] = [{"id": "web", "max_results": 3}]
        try:
            data = _http_json("https://openrouter.ai/api/v1/chat/completions", body=body,
                              headers={"Authorization": f"Bearer {key}"})
            message = ((data.get("choices") or [{}])[0]).get("message") or {}
            text = str(message.get("content") or "").strip()
            if not text:
                raise RuntimeError("пустой ответ")
        except Exception as exc:  # noqa: BLE001 - any failure moves to the next free model
            log(f"quick model {model} failed: {exc!r}")
            errors.append(f"{model}: {type(exc).__name__}")
            continue
        sources = []
        for note in message.get("annotations") or []:
            url = (note.get("url_citation") or {}).get("url") if isinstance(note, dict) else None
            if isinstance(url, str) and url.startswith("https://"):
                sources.append(url)
        cost = (data.get("usage") or {}).get("cost")
        if isinstance(cost, (int, float)) and cost > 0:
            cost_label = f"${float(cost):.4f}"
        else:
            cost_label = "бесплатно"
        hosts = sorted({urlparse(u).hostname or "" for u in sources} - {""})
        meta = f"{data.get('model') or model} · {cost_label}" + (f" · источники: {', '.join(hosts)}" if hosts else "")
        return text, meta, sources
    raise RuntimeError("Бесплатные модели сейчас не ответили. Попробуйте через минуту. (" + "; ".join(errors) + ")")


def run_quick(text: str) -> None:
    kind, payload = quick_intent(text)
    if kind == "serious":
        emit("quick_result", ok=True, escalate=True, text=payload, meta="задача для Claude · платная модель")
        return
    try:
        if kind == "weather":
            answer, meta = _weather_answer(payload)
        else:
            answer, meta, _sources = _openrouter_quick(payload, web=kind == "web")
        emit("quick_result", ok=True, text=answer, meta=meta)
    except (ValueError, RuntimeError) as exc:
        emit("quick_result", ok=False, text=str(exc), meta="")
    except Exception as exc:  # noqa: BLE001 - network and parsing errors shown as one line
        log(f"quick failed: {exc!r}")
        emit("quick_result", ok=False, text="Не получилось ответить: проверьте интернет и ключ OpenRouter.", meta="")
    if kind != "weather":
        fetch_balance()


def handle(request: dict) -> None:
    kind = request.get("type")
    if kind == "status":
        emit("status", **status_payload())
    elif kind == "send":
        if _proc is not None and _proc.poll() is None:
            emit("error", message="Стив-бридж ещё отвечает. Дождитесь ответа или нажмите «Стоп».")
            return
        files = request.get("files") if isinstance(request.get("files"), list) else []
        text = str(request.get("text", ""))
        if not text.strip() and not files:
            return
        stop_speaking()
        if text.strip() == "/сжать" and not files:
            threading.Thread(target=_in_turn, args=(compact_session,), daemon=True).start()
            return
        with _state_lock:
            long_session = should_auto_compact(STATE)
        target = _auto_compact_then_send if long_session else run_claude
        threading.Thread(target=_in_turn, args=(target, text, files), daemon=True).start()
    elif kind == "quick_model":
        choice = request.get("id")
        free_ids = {m["id"] for m in free_text_models()}
        if choice == "auto" or (isinstance(choice, str) and choice in free_ids):
            with _state_lock:
                STATE["quick_model"] = choice
                save_state()
        emit("status", **status_payload())
    elif kind == "quick":
        # Runs beside any Claude turn: no _turn_lock, no session, no history.
        text = str(request.get("text", "")).strip()[:2000]
        if text:
            threading.Thread(target=run_quick, args=(text,), daemon=True).start()
    elif kind == "stop":
        stop_claude()
        stop_speaking()
    elif kind == "compact":
        if _proc is not None and _proc.poll() is None:
            emit("error", message="Стив-бридж ещё отвечает. Дождитесь ответа, потом сжимайте.")
            return
        threading.Thread(target=_in_turn, args=(compact_session,), daemon=True).start()
    elif kind == "new":
        stop_claude()
        reset_session()
        STATE["summary"] = ""
        STATE["history"] = []
        save_state()
        emit("status", **status_payload())
    elif kind == "set":
        cwd = request.get("cwd")
        if isinstance(cwd, str) and Path(cwd).expanduser().is_dir():
            new_cwd = str(Path(cwd).expanduser().resolve())
            if new_cwd != STATE["cwd"]:
                STATE["cwd"] = new_cwd
                reset_session()  # sessions are tied to a folder
                STATE["summary"] = ""
                add_history("system", f"Рабочая папка: {new_cwd.replace(str(HOME), '~')} · новая сессия")
        if "skill" in request:
            wanted = request.get("skill")
            if wanted in (None, ""):
                STATE["skill"] = None
            elif wanted in {skill["name"] for skill in list_skills()}:
                STATE["skill"] = wanted
            else:
                emit("error", message=f"Навык «{wanted}» не найден в ~/.claude/skills.")
        if request.get("mode") in MODES:
            STATE["mode"] = request["mode"]
        model = request.get("model")
        if model is not None and model != STATE["model"]:
            # The catalog downloads in the background; let a startup model pick wait for it
            # instead of being rejected as unknown.
            if model not in MODEL_IDS and not _CATALOG_READY.wait(timeout=25):
                log("catalog still unavailable while checking model")
            if is_known_model(model):
                STATE["model"] = model
                info = model_info(model)
                warn = "" if info.get("tools", True) else " · ⚠ модель не поддерживает инструменты, Claude Code с ней работать не сможет"
                add_history("system", f"Модель: {info.get('name', model)} · ${info.get('price', '?')} за 1 млн токенов{warn}")
            else:
                emit("error", message=f"Модель «{model}» не найдена в каталоге OpenRouter.")
        hue = request.get("hue")
        if isinstance(hue, (int, float)) and not isinstance(hue, bool):
            STATE["hue"] = int(hue) % 360
        if isinstance(request.get("voice"), bool):
            STATE["voice"] = request["voice"]
            if not STATE["voice"]:
                stop_speaking()
        save_state()
        emit("status", **status_payload())
    elif kind == "transcribe":
        threading.Thread(target=transcribe, args=(request.get("audio"), request.get("mime")), daemon=True).start()
    elif kind == "balance":
        threading.Thread(target=fetch_balance, daemon=True).start()
    elif kind == "catalog":
        if request.get("refresh"):
            threading.Thread(target=load_catalog, kwargs={"force": True}, daemon=True).start()
        else:
            emit("catalog", models=catalog_snapshot(), updated_ago=None, error=None)
    elif kind == "save_key":
        save_key(request.get("key"))
        emit("status", **status_payload())
    elif kind == "speak":
        speak(str(request.get("text", "")))
    elif kind == "skill_preview":
        threading.Thread(target=skill_preview, args=(str(request.get("name", "")),), daemon=True).start()
    elif kind == "skill_install":
        threading.Thread(target=install_skill, args=(str(request.get("name", "")),), daemon=True).start()
    elif kind == "skill_remove":
        remove_skill(str(request.get("name", "")))
    elif kind == "stop_speak":
        stop_speaking()


def _shutdown(_signum, _frame) -> None:
    stop_claude()
    stop_speaking()
    os._exit(0)


def main() -> None:
    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)
    heal_state()
    emit("ready")
    threading.Thread(target=load_catalog, daemon=True).start()
    for line in sys.stdin:
        try:
            request = json.loads(line)
            if isinstance(request, dict):
                handle(request)
        except Exception as exc:  # noqa: BLE001 - keep the bridge alive
            log(f"request failed: {exc!r}")
            emit("error", message=f"Ошибка моста: {exc}")
    stop_claude()


if __name__ == "__main__":
    main()
