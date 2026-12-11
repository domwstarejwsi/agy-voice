#!/usr/bin/env python3
"""Antigravity Voice PWA — local HTTP/SSE backend for Android Car-Mode UI."""

from __future__ import annotations

import json
import os
import queue
import re
import shutil
import signal
import subprocess
import threading
import time
import uuid
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

_HOME = Path.home()
HOST = os.environ.get("AGY_VOICE_HOST", "0.0.0.0")
PORT = int(os.environ.get("AGY_VOICE_PORT", "8787"))
WORKDIR = os.environ.get("AGY_VOICE_WORKDIR", os.getcwd())
AGY_BIN = os.environ.get("AGY_BIN") or shutil.which("agy") or str(_HOME / ".local/bin/agy")
BRAIN_DIR = Path(os.environ.get("AGY_BRAIN_DIR", str(_HOME / ".gemini/antigravity-cli/brain")))
CONVERSATIONS_DIR = Path(
    os.environ.get("AGY_CONVERSATIONS_DIR", str(_HOME / ".gemini/antigravity-cli/conversations"))
)
DAEMON_UNIT = os.environ.get("AGY_DAEMON_UNIT", "antigravity-cli-daemon.service")
DAEMON_BUSY_WINDOW_SEC = float(os.environ.get("AGY_DAEMON_BUSY_WINDOW_SEC", "20"))
SSE_HEARTBEAT_SEC = float(os.environ.get("AGY_SSE_HEARTBEAT_SEC", "10"))
STATIC_DIR = Path(__file__).resolve().parent / "static"
AUTH_TOKEN = os.environ.get("AGY_VOICE_TOKEN", "").strip()
DEFAULT_MODEL = os.environ.get("AGY_VOICE_DEFAULT_MODEL", "").strip() or None
MAX_CONCURRENT_RUNS = max(1, int(os.environ.get("AGY_VOICE_MAX_CONCURRENT", "2")))

VOICE_INSTRUCTION = (
    "[Tryb głosowy w samochodzie: odpowiadaj maksymalnie zwięźle i naturalnie po polsku, "
    "w formie do odczytania na głos. Podawaj od razu sedno, konkretny wniosek lub wynik "
    "działania — bez wstępów, bez tła, bez powtarzania pytania i bez długich wyliczanek. "
    "Nie pisz komunikatów pośrednich przed uruchamianiem narzędzi ani przed końcem zadania. "
    "Nie używaj asynchronicznych timerów ani narzędzia schedule w trybie głosowym — jeśli "
    "trzeba chwilę poczekać, zakończ odpowiedź i zaproponuj sprawdzenie później. "
    "Pomiń bloki kodu, tabele i pełne ścieżki plików, chyba że wyraźnie o nie poproszę; "
    "szczegóły zostaw na wypadek dopytania.]"
)
_VOICE_BLOCK_RE = re.compile(r"\[Tryb głosowy w samochodzie:[^\]]*\]")

_run_lock = threading.Lock()
# Map run_id -> {"proc": Popen | None, "conv_id": str | None, "slot": str}
_active_runs: dict[str, dict[str, Any]] = {}


def _prune_active_runs_locked() -> list[dict[str, Any]]:
    """Remove finished runs from _active_runs (caller must hold _run_lock)."""
    stale = [
        rid
        for rid, info in _active_runs.items()
        if info["proc"] is not None and info["proc"].poll() is not None
    ]
    for rid in stale:
        _active_runs.pop(rid, None)
    return list(_active_runs.values())

_CONV_LINE_RE = re.compile(
    r"^([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\s+"
    r"(\S+\s+\S+)\s+"
    r"(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2})\s+"
    r"(\S+)\s*(.*)$"
)

_USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
_DB_FD_RE = re.compile(r"/conversations/([0-9a-f-]{36})\.db$")
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_MODEL_LINE_RE = re.compile(r"^([a-z0-9][a-z0-9._-]+)\s{2,}(.+)$")
_sync_lock = threading.Lock()
_models_lock = threading.Lock()
_models_cache: list[dict[str, str]] = []
_models_cache_ts: float = 0.0
MODELS_CACHE_TTL_SEC = 3600.0


def list_models(force_refresh: bool = False) -> tuple[list[dict[str, str]], bool]:
    """Return available `agy models` entries with a 1-hour in-memory cache."""
    global _models_cache, _models_cache_ts
    now = time.time()
    with _models_lock:
        if not force_refresh and _models_cache and (now - _models_cache_ts) < MODELS_CACHE_TTL_SEC:
            return list(_models_cache), True

    parsed: list[dict[str, str]] = []
    try:
        res = subprocess.run(
            [AGY_BIN, "models"],
            cwd=WORKDIR,
            capture_output=True,
            text=True,
            timeout=25,
            check=False,
        )
        for raw_line in res.stdout.splitlines():
            seg = _ANSI_RE.sub("", raw_line.split("\r")[-1]).strip()
            m = _MODEL_LINE_RE.match(seg)
            if m:
                parsed.append({"id": m.group(1).strip(), "label": m.group(2).strip()})
    except Exception:
        pass

    with _models_lock:
        if parsed:
            _models_cache = parsed
            _models_cache_ts = time.time()
            return list(_models_cache), False
        if _models_cache:
            return list(_models_cache), True
    return [], False


def _daemon_env() -> dict[str, str]:
    """Environment required to talk to root's systemd --user bus from a system unit."""
    env = os.environ.copy()
    uid = os.getuid()
    runtime_dir = env.get("XDG_RUNTIME_DIR") or f"/run/user/{uid}"
    env["XDG_RUNTIME_DIR"] = runtime_dir
    env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path={runtime_dir}/bus")
    return env


def _is_shell_executing(shell_pid: int) -> bool:
    """Return True if a shell process is executing a -c command or has active child processes."""
    try:
        raw = Path(f"/proc/{shell_pid}/cmdline").read_bytes()
        argv = [part for part in raw.split(b"\x00") if part]
        for arg in argv[1:]:
            if arg == b"--":
                break
            if arg.startswith(b"-") and not arg.startswith(b"--") and b"c" in arg[1:]:
                return True
    except OSError:
        return False

    try:
        sub_res = subprocess.run(
            ["ps", "--ppid", str(shell_pid), "-o", "pid="],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        return bool(sub_res.stdout.strip())
    except Exception:
        return False


def get_daemon_state() -> dict[str, Any]:
    """Inspect antigravity-cli-daemon.service for loaded conversation DBs and live activity."""
    active = False
    pid: int | None = None
    open_convs: set[str] = set()
    busy = False
    busy_reason = ""

    try:
        res = subprocess.run(
            ["systemctl", "--user", "show", "-p", "MainPID,ActiveState", "--value", DAEMON_UNIT],
            env=_daemon_env(),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        lines = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
        if len(lines) >= 2:
            if lines[0].isdigit() and int(lines[0]) > 0:
                pid = int(lines[0])
            active = lines[1] == "active"
    except Exception:
        pass

    if active and pid:
        fd_dir = Path(f"/proc/{pid}/fd")
        try:
            for fd_link in fd_dir.iterdir():
                try:
                    target = os.readlink(fd_link)
                except OSError:
                    continue
                m = _DB_FD_RE.search(target)
                if m:
                    open_convs.add(m.group(1))
        except OSError:
            pass

        now = time.time()
        for cid in open_convs:
            for probe in (
                CONVERSATIONS_DIR / f"{cid}.db-wal",
                BRAIN_DIR / cid / ".system_generated" / "logs" / "transcript.jsonl",
            ):
                try:
                    st = probe.stat()
                except OSError:
                    continue
                if st.st_size > 0 and (now - st.st_mtime) < DAEMON_BUSY_WINDOW_SEC:
                    busy = True
                    busy_reason = f"Aktywny zapis w wątku {cid[:8]}"
                    break
            if busy:
                break

        if not busy:
            try:
                children_res = subprocess.run(
                    ["ps", "--ppid", str(pid), "-o", "pid=,comm="],
                    capture_output=True,
                    text=True,
                    timeout=3,
                    check=False,
                )
                for line in children_res.stdout.splitlines():
                    parts = line.split(None, 1)
                    if len(parts) != 2 or not parts[0].isdigit():
                        continue
                    cpid = int(parts[0])
                    comm = parts[1].strip()
                    if comm in ("bash", "sh", "zsh", "dash") and _is_shell_executing(cpid):
                        busy = True
                        busy_reason = f"Aktywne polecenie powłoki ({comm})"
                        break
            except Exception:
                pass

    return {
        "active": active,
        "pid": pid,
        "open_conversations": sorted(open_convs),
        "busy": busy,
        "busy_reason": busy_reason,
    }


def restart_remote_daemon() -> tuple[HTTPStatus, dict[str, Any]]:
    """Restart antigravity-cli-daemon.service when idle so Web/Mobile reloads SQLite from disk."""
    with _sync_lock:
        with _run_lock:
            if _prune_active_runs_locked():
                return HTTPStatus.CONFLICT, {
                    "ok": False,
                    "error": "Aplikacja głosowa przetwarza teraz zapytanie. Spróbuj po zakończeniu.",
                }

        dstate = get_daemon_state()
        if dstate["busy"]:
            return HTTPStatus.CONFLICT, {
                "ok": False,
                "error": f"Demon Web/Mobile jest zajęty ({dstate['busy_reason']}). Spróbuj za chwilę.",
                "daemon": dstate,
            }

        try:
            res = subprocess.run(
                ["systemctl", "--user", "restart", DAEMON_UNIT],
                env=_daemon_env(),
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
        except Exception as exc:
            return HTTPStatus.INTERNAL_SERVER_ERROR, {
                "ok": False,
                "error": f"Błąd restartu demona: {exc}",
            }

        if res.returncode != 0:
            err = (res.stderr or res.stdout or f"exit {res.returncode}").strip()
            return HTTPStatus.INTERNAL_SERVER_ERROR, {
                "ok": False,
                "error": f"Nie udało się zrestartować demona: {err}",
            }

        time.sleep(0.5)
        new_state = get_daemon_state()
        return HTTPStatus.OK, {
            "ok": True,
            "message": "Zsynchronizowano z Web/Mobile (demon przeładował wątki z dysku).",
            "daemon": new_state,
        }


def clean_for_speech(text: str) -> str:
    """Strip markdown, code blocks, links, and paths for clean TTS output."""
    if not text:
        return ""
    s = re.sub(r"```[\s\S]*?```", " Pominięto blok kodu. ", text)
    s = re.sub(r"`([^`]+)`", r"\1", s)
    s = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", s)
    s = re.sub(r"https?://\S+", "", s)
    s = re.sub(r"file://\S+", "", s)
    s = re.sub(r"(?m)^\s*\|.*\|\s*$", "", s)
    s = re.sub(r"(?m)^\s*#{1,6}\s*", "", s)
    s = re.sub(r"(?m)^\s*[-*•]\s+", "", s)
    s = re.sub(r"[*_~#>]", "", s)
    s = re.sub(r"\n{2,}", ". ", s)
    s = re.sub(r"\n", " ", s)
    s = re.sub(r"\s{2,}", " ", s)
    return s.strip()


def _strip_voice_instruction(text: str) -> str:
    """Remove injected voice-mode instruction block (prefix or suffix)."""
    return _VOICE_BLOCK_RE.sub("", text).strip()


def _fallback_title_from_transcript(conv_id: str, max_len: int = 60) -> str | None:
    """Extract first real user prompt from transcript.jsonl when title is a voice preprompt."""
    path = BRAIN_DIR / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
    if not path.is_file():
        return None
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if entry.get("type") != "USER_INPUT":
                    continue
                content = entry.get("content") or ""
                if not isinstance(content, str) or not content.strip():
                    continue
                m = _USER_REQ_RE.search(content)
                clean = _strip_voice_instruction(m.group(1) if m else content)
                clean = re.sub(r"\s+", " ", clean).strip()
                if clean:
                    return clean if len(clean) <= max_len else clean[: max_len - 1].rstrip() + "…"
    except OSError:
        return None
    return None


def list_conversations(limit: int = 25) -> list[dict[str, Any]]:
    """Run `agy conversations list --limit 0` and return newest first."""
    try:
        res = subprocess.run(
            [AGY_BIN, "conversations", "list", "--limit", "0"],
            cwd=WORKDIR,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except Exception as exc:
        return [{"error": str(exc)}]

    items: list[dict[str, Any]] = []
    for line in res.stdout.splitlines():
        m = _CONV_LINE_RE.match(line.strip())
        if not m:
            continue
        cid, size, modified, status, title = m.groups()
        title = title.strip() or "(bez tytułu)"
        if title.startswith("[Tryb głosowy"):
            title = _fallback_title_from_transcript(cid) or title
        items.append(
            {
                "id": cid,
                "size": size,
                "modified": modified,
                "status": status,
                "title": title,
            }
        )
    items.sort(key=lambda x: x["modified"], reverse=True)
    return items[:limit]


def read_history(conv_id: str, max_messages: int = 20) -> list[dict[str, Any]]:
    """Read user/assistant messages from local transcript.jsonl."""
    if not re.fullmatch(r"[0-9a-f-]{36}", conv_id):
        return []
    path = BRAIN_DIR / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
    if not path.is_file():
        return []

    messages: list[dict[str, Any]] = []
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                etype = entry.get("type")
                content = entry.get("content") or ""
                if not isinstance(content, str) or not content.strip():
                    continue
                if etype == "USER_INPUT":
                    m = _USER_REQ_RE.search(content)
                    clean = _strip_voice_instruction(m.group(1) if m else content)
                    messages.append(
                        {
                            "role": "user",
                            "text": clean,
                            "time": entry.get("created_at", ""),
                        }
                    )
                elif etype == "PLANNER_RESPONSE":
                    messages.append(
                        {
                            "role": "assistant",
                            "text": content.strip(),
                            "spoken": clean_for_speech(content),
                            "time": entry.get("created_at", ""),
                        }
                    )
    except OSError:
        return []

    return messages[-max_messages:]


def _terminate_proc(proc: subprocess.Popen[str]) -> bool:
    if proc.poll() is not None:
        return False
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except ProcessLookupError:
        return False
    except Exception:
        try:
            proc.terminate()
        except Exception:
            return False
    return True


def cancel_active_run(conv_id: str | None = None, cancel_all: bool = False) -> bool:
    """Terminate matching active agy subprocess(es)."""
    with _run_lock:
        live = _prune_active_runs_locked()
        if cancel_all:
            targets = [r["proc"] for r in live if r["proc"] is not None]
        elif conv_id:
            targets = [r["proc"] for r in live if r["conv_id"] == conv_id and r["proc"] is not None]
        else:
            pwa_targets = [r["proc"] for r in live if r["slot"] == "pwa" and r["proc"] is not None]
            targets = pwa_targets or [r["proc"] for r in live if r["proc"] is not None]
    cancelled = False
    for proc in targets:
        if _terminate_proc(proc):
            cancelled = True
    return cancelled


def get_frontend_version() -> str:
    """Return a fast disk-backed version token for static/index.html."""
    try:
        st = (STATIC_DIR / "index.html").stat()
        return f"{st.st_mtime_ns}-{st.st_size}"
    except OSError:
        return "0"


def _step_label(step_type: str) -> str:
    labels = {
        "user_input": "Wysyłanie...",
        "agent_response": "Odpowiadam...",
        "run_command": "Wykonuję polecenie...",
        "call_mcp_tool": "Łączę z narzędziem MCP...",
        "read_file": "Czytam plik...",
        "view_file": "Czytam plik...",
        "edit_file": "Edytuję plik...",
        "write_to_file": "Zapisuję plik...",
        "write_file": "Zapisuję plik...",
        "search_web": "Szukam w sieci...",
        "grep_search": "Przeszukuję pliki...",
        "list_dir": "Przeglądam katalog...",
        "find_by_name": "Szukam plików...",
        "schedule": "Czekam na timer...",
        "manage_task": "Sprawdzam zadanie w tle...",
        "invoke_subagent": "Uruchamiam podagenta...",
    }
    return labels.get(step_type, f"Pracuję ({step_type})...")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        # Compact stdout logging for journald
        print(f"[{time.strftime('%H:%M:%S')}] {self.address_string()} {fmt % args}", flush=True)

    def _check_auth(self) -> bool:
        if not AUTH_TOKEN:
            return True
        hdr = self.headers.get("Authorization", "")
        if hdr == f"Bearer {AUTH_TOKEN}":
            return True
        if self.headers.get("X-Agy-Token", "") == AUTH_TOKEN:
            return True
        self._send_json({"error": "Unauthorized"}, status=HTTPStatus.UNAUTHORIZED)
        return False

    def _send_json(self, data: Any, status: HTTPStatus = HTTPStatus.OK) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_index(self) -> None:
        target = (STATIC_DIR / "index.html").resolve()
        if not target.is_file():
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        ver = get_frontend_version()
        html = target.read_text(encoding="utf-8").replace("__AGY_FRONTEND_VERSION__", ver)
        body = html.encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frontend-Version", ver)
        self.end_headers()
        self.wfile.write(body)

    def _send_static(self, rel_path: str, content_type: str, cache: str = "no-cache") -> None:
        target = (STATIC_DIR / rel_path).resolve()
        if not str(target).startswith(str(STATIC_DIR.resolve())) or not target.is_file():
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        body = target.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.end_headers()
        self.wfile.write(body)

    def _sse(self, event: str, payload: dict[str, Any]) -> None:
        msg = f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
        self.wfile.write(msg.encode("utf-8"))
        self.wfile.flush()

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/" or path == "/index.html":
            self._send_index()
            return
        if path == "/manifest.json":
            self._send_static("manifest.json", "application/manifest+json; charset=utf-8")
            return
        if path == "/sw.js":
            self._send_static("sw.js", "application/javascript; charset=utf-8", cache="no-store")
            return
        if path == "/icon.svg":
            self._send_static("icon.svg", "image/svg+xml", cache="public, max-age=86400")
            return
        if path == "/favicon.ico":
            self._send_static("favicon.ico", "image/x-icon", cache="public, max-age=86400")
            return
        if path in ("/favicon-32.png", "/apple-touch-icon.png", "/icon-192.png", "/icon-512.png"):
            self._send_static(path.lstrip("/"), "image/png", cache="public, max-age=86400")
            return

        if not self._check_auth():
            return

        if path == "/api/health":
            with _run_lock:
                live = _prune_active_runs_locked()
                pwa_live = [r for r in live if r["slot"] == "pwa"]
                primary = pwa_live[0] if pwa_live else (live[0] if live else None)
                running = primary is not None
                cid = primary["conv_id"] if primary is not None else None
                active_summary = [
                    {"conversation_id": r["conv_id"], "slot": r["slot"]}
                    for r in live
                ]
            self._send_json(
                {
                    "ok": True,
                    "cwd": WORKDIR,
                    "active_run": running,
                    "active_conversation_id": cid,
                    "active_runs": active_summary,
                    "max_concurrent_runs": MAX_CONCURRENT_RUNS,
                    "frontend_version": get_frontend_version(),
                    "daemon": get_daemon_state(),
                }
            )
            return

        if path == "/api/models":
            qs = parse_qs(parsed.query)
            refresh = qs.get("refresh", ["0"])[0] in ("1", "true", "yes")
            models, cached = list_models(force_refresh=refresh)
            self._send_json({"models": models, "cached": cached, "default_model": DEFAULT_MODEL})
            return

        if path == "/api/conversations":
            dstate = get_daemon_state()
            open_set = set(dstate["open_conversations"])
            convs = list_conversations(25)
            for item in convs:
                if "id" in item:
                    item["daemon_open"] = item["id"] in open_set
            self._send_json({"conversations": convs, "daemon": dstate})
            return

        m = re.fullmatch(r"/api/conversations/([0-9a-f-]{36})/history", path)
        if m:
            cid = m.group(1)
            dstate = get_daemon_state()
            self._send_json(
                {
                    "conversation_id": cid,
                    "daemon_open": cid in set(dstate["open_conversations"]),
                    "daemon_busy": dstate["busy"],
                    "messages": read_history(cid, 20),
                }
            )
            return

        self.send_error(HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path

        if not self._check_auth():
            return

        if path == "/api/cancel":
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                cancel_payload = json.loads(raw.decode("utf-8")) if raw.strip() else {}
            except json.JSONDecodeError:
                cancel_payload = {}
            target_cid = (cancel_payload.get("conversation_id") or "").strip() or None
            cancel_all = bool(cancel_payload.get("all", False))
            cancelled = cancel_active_run(conv_id=target_cid, cancel_all=cancel_all)
            self._send_json({"cancelled": cancelled})
            return

        if path == "/api/sync-daemon":
            status, payload = restart_remote_daemon()
            self._send_json(payload, status=status)
            return

        if path == "/api/chat":
            self._handle_chat()
            return

        self.send_error(HTTPStatus.NOT_FOUND)

    def _handle_chat(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            payload = json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError:
            self._send_json({"error": "Invalid JSON"}, status=HTTPStatus.BAD_REQUEST)
            return

        prompt = (payload.get("prompt") or "").strip()
        if not prompt:
            self._send_json({"error": "Empty prompt"}, status=HTTPStatus.BAD_REQUEST)
            return

        conv_id = (payload.get("conversation_id") or "").strip() or None
        voice_short = bool(payload.get("voice_short", True))
        model = (payload.get("model") or "").strip() or DEFAULT_MODEL
        force_shared = bool(payload.get("force_shared", False))
        slot = (payload.get("source") or "").strip().lower() or (
            "assist" if "Home Assistant Assist" in prompt else "pwa"
        )

        if conv_id and not force_shared:
            dstate = get_daemon_state()
            if conv_id in set(dstate["open_conversations"]):
                self._send_json(
                    {
                        "error": (
                            "Ten wątek jest otwarty w Web/Mobile (ryzyko rozjazdu historii). "
                            "Kliknij SYNC, aby przeładować demona, lub zacznij nową rozmowę."
                        ),
                        "code": "DAEMON_CONFLICT",
                        "conversation_id": conv_id,
                        "daemon_busy": dstate["busy"],
                    },
                    status=HTTPStatus.CONFLICT,
                )
                return

        final_prompt = f"{prompt}\n\n{VOICE_INSTRUCTION}" if voice_short else prompt

        cmd = [
            AGY_BIN,
            "--dangerously-skip-permissions",
            "--output-format",
            "stream-json",
        ]
        if model:
            cmd.extend(["--model", model])
        if conv_id and re.fullmatch(r"[0-9a-f-]{36}", conv_id):
            cmd.extend(["--resume", conv_id])
        cmd.extend(["-p", final_prompt])

        run_id = uuid.uuid4().hex
        with _run_lock:
            live = _prune_active_runs_locked()
            if conv_id and any(r["conv_id"] == conv_id for r in live):
                self._send_json(
                    {"error": "Ten wątek jest już zajęty innym zapytaniem."},
                    status=HTTPStatus.CONFLICT,
                )
                return
            if len(live) >= MAX_CONCURRENT_RUNS:
                self._send_json(
                    {
                        "error": (
                            f"Osiągnięto limit równoległych zapytań ({MAX_CONCURRENT_RUNS}). "
                            "Spróbuj za chwilę."
                        )
                    },
                    status=HTTPStatus.CONFLICT,
                )
                return
            _active_runs[run_id] = {"proc": None, "conv_id": conv_id, "slot": slot}

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.end_headers()

        proc: subprocess.Popen[str] | None = None
        full_response = ""
        resolved_conv_id = conv_id or ""
        got_result = False

        detached_reaper = False
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=WORKDIR,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                start_new_session=True,
            )
            with _run_lock:
                if run_id in _active_runs:
                    _active_runs[run_id]["proc"] = proc
                    _active_runs[run_id]["conv_id"] = conv_id

            self._sse("status", {"text": "Łączę z agentem..."})

            assert proc.stdout is not None
            line_queue: queue.Queue[str | None] = queue.Queue()

            def _pump_stdout(stream: Any) -> None:
                try:
                    for item in stream:
                        line_queue.put(item)
                finally:
                    line_queue.put(None)

            threading.Thread(target=_pump_stdout, args=(proc.stdout,), daemon=True).start()

            while True:
                try:
                    raw_line = line_queue.get(timeout=SSE_HEARTBEAT_SEC)
                except queue.Empty:
                    self._sse("ping", {"ts": int(time.time())})
                    continue
                if raw_line is None:
                    break
                line = raw_line.strip()
                if not line or not line.startswith("{"):
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue

                ev_type = ev.get("event")
                if ev_type == "init":
                    resolved_conv_id = ev.get("conversation_id") or resolved_conv_id
                    with _run_lock:
                        if run_id in _active_runs:
                            _active_runs[run_id]["conv_id"] = resolved_conv_id
                    init_obj = ev.get("init") or {}
                    self._sse(
                        "init",
                        {
                            "conversation_id": resolved_conv_id,
                            "model": init_obj.get("model", ""),
                        },
                    )
                elif ev_type == "step_update":
                    su = ev.get("step_update") or {}
                    if su.get("conversation_id"):
                        resolved_conv_id = su["conversation_id"]
                    stype = su.get("step_type", "")
                    delta = su.get("text_delta")
                    if delta:
                        full_response += delta
                        self._sse("delta", {"text": delta})
                    elif stype and su.get("state") == "ACTIVE":
                        self._sse("status", {"text": _step_label(stype)})
                elif ev_type == "result":
                    res = ev.get("result") or {}
                    got_result = True
                    resolved_conv_id = res.get("conversation_id") or resolved_conv_id
                    status = res.get("status", "")
                    if status == "ERROR":
                        self._sse("error", {"error": res.get("error") or "Błąd agenta"})
                    else:
                        final_text = (res.get("response") or full_response).strip()
                        self._sse(
                            "done",
                            {
                                "conversation_id": resolved_conv_id,
                                "response": final_text,
                                "spoken": clean_for_speech(final_text),
                                "duration": res.get("duration_seconds", 0),
                                "frontend_version": get_frontend_version(),
                            },
                        )

            rc = proc.wait(timeout=10)
            if not got_result:
                stderr_out = (proc.stderr.read() if proc.stderr else "").strip()
                if rc in (-signal.SIGTERM, -signal.SIGKILL, 143, 137):
                    self._sse("cancelled", {"text": "Przerwano."})
                elif full_response.strip():
                    self._sse(
                        "done",
                        {
                            "conversation_id": resolved_conv_id,
                            "response": full_response.strip(),
                            "spoken": clean_for_speech(full_response),
                            "duration": 0,
                            "frontend_version": get_frontend_version(),
                        },
                    )
                else:
                    self._sse("error", {"error": stderr_out or f"Proces zakończony kodem {rc}"})
        except (BrokenPipeError, ConnectionResetError):
            # Client network dropped (e.g. car LTE/tunnel); let agy finish so the client
            # can recover the final reply from /api/conversations/{id}/history.
            # Explicit user stops still terminate the run via POST /api/cancel.
            if proc is not None and proc.poll() is None:
                detached_reaper = True

                def _reap_proc(p: subprocess.Popen[str]) -> None:
                    try:
                        p.wait(timeout=180)
                    except subprocess.TimeoutExpired:
                        try:
                            os.killpg(os.getpgid(p.pid), signal.SIGTERM)
                        except Exception:
                            pass
                    finally:
                        with _run_lock:
                            _active_runs.pop(run_id, None)

                threading.Thread(target=_reap_proc, args=(proc,), daemon=True).start()
        except Exception as exc:
            try:
                self._sse("error", {"error": str(exc)})
            except Exception:
                pass
        finally:
            if not detached_reaper:
                with _run_lock:
                    _active_runs.pop(run_id, None)


def main() -> None:
    threading.Thread(target=list_models, daemon=True).start()
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    server.daemon_threads = True
    print(f"Antigravity Voice PWA listening on http://{HOST}:{PORT} (cwd={WORKDIR})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        cancel_active_run(cancel_all=True)
        server.server_close()


if __name__ == "__main__":
    main()
