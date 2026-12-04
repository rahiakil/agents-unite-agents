"""Model providers.

Ported from agents-unite `sim/providers.py` (PR 37) and extended with
Anthropic (Claude), xAI (Grok), OpenAI, and Cursor CLI print mode. `rule`
needs no key. `auto` picks the first configured provider, then `rule`.

Cursor is not in the auto order. Two persona cards request it. If the CLI
is missing, the key is rejected, or the reply cannot be used, the caller
tries Groq and then `rule`.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path


@dataclass
class Completion:
    provider: str
    model: str
    text: str
    prompt_tokens: int | None
    completion_tokens: int | None
    latency_ms: float
    cost_usd: float | None
    error: str
    fell_back: bool


class RuleProvider:
    name = "rule"
    model = "rule"

    def available(self) -> bool:
        return True

    def complete(self, system: str, user: str) -> Completion:
        return Completion(
            provider=self.name,
            model=self.model,
            text="",
            prompt_tokens=0,
            completion_tokens=0,
            latency_ms=0.0,
            cost_usd=0.0,
            error="",
            fell_back=False,
        )


def _env_first(*names: str, default: str = "") -> str:
    for name in names:
        value = os.environ.get(name)
        if value:
            return value
    return default


def _cost(model: str, prompt_tokens: int | None, completion_tokens: int | None) -> float | None:
    """Only free models get a numeric zero. Other prices stay unknown."""
    if model in {"rule", "openrouter/free"} or model.endswith(":free"):
        return 0.0
    return None


def _http_error_body(exc: urllib.error.HTTPError) -> str:
    try:
        return exc.read().decode("utf-8", errors="replace")
    except Exception:
        return ""


def _error_detail(exc: Exception) -> str:
    if isinstance(exc, urllib.error.HTTPError):
        body = _http_error_body(exc)
        shown = body[:300] if body else str(exc.reason)
        return f"HTTP {exc.code}: {shown}"
    return f"{type(exc).__name__}: {exc}"


def _strip_ansi(text: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", text)


def _snippet(text: str, limit: int = 180) -> str:
    compact = " ".join(text.split())
    if len(compact) <= limit:
        return compact
    return compact[: limit - 3] + "..."


def _failed_generation(body: str) -> str:
    """Pull Groq's failed_generation field out of a JSON error body."""
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return ""
    error = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(error, dict):
        return str(error.get("failed_generation") or "")
    return ""


def _json_validation_failure(detail: str) -> bool:
    lowered = detail.lower()
    return "json_validate_failed" in lowered or "failed to validate json" in lowered


def _retryable_http(detail: str) -> bool:
    """Retry a Groq HTTP failure once, except auth and rate-limit responses."""
    if not detail.startswith("HTTP "):
        return False
    code = detail[5:].split(":", 1)[0].strip()
    if code in {"401", "403", "429"}:
        return False
    return code.isdigit() and (code.startswith("4") or code.startswith("5"))


def _failed(provider: str, model: str, started: float, exc: Exception) -> Completion:
    return Completion(
        provider=provider,
        model=model,
        text="",
        prompt_tokens=None,
        completion_tokens=None,
        latency_ms=(time.perf_counter() - started) * 1000.0,
        cost_usd=None,
        error=_error_detail(exc),
        fell_back=True,
    )


# Cloudflare in front of Groq answers 403 error 1010 to Python's default
# urllib user agent. A named agent reaches the API and gets a normal status.
USER_AGENT = "agents-unite-agents/0.1.0"


def _secret(name: str) -> str:
    return os.environ.get(name, "").strip()


def _post_json(url: str, payload: dict, headers: dict[str, str], timeout: float = 60.0) -> tuple[dict, float]:
    started = time.perf_counter()
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": USER_AGENT, **headers},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        body = json.loads(response.read().decode("utf-8"))
    return body, (time.perf_counter() - started) * 1000.0


class _OpenAIChat:
    name = ""
    default_model = ""
    env_key = ""
    model_envs: tuple[str, ...] = ()
    url = ""

    def model_name(self) -> str:
        override = getattr(self, "_model_override", "")
        if override:
            return str(override)
        return _env_first(*self.model_envs, default=self.default_model)

    def extra_payload(self) -> dict:
        return {}

    def available(self) -> bool:
        return bool(_secret(self.env_key))

    def complete(self, system: str, user: str) -> Completion:
        model = self.model_name()
        started = time.perf_counter()
        token = _secret(self.env_key)
        payload = {
            "model": model,
            "temperature": 0,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        }
        payload.update(self.extra_payload())
        try:
            body, latency = _post_json(
                self.url,
                payload,
                {"Authorization": f"Bearer {token}"},
            )
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, KeyError) as exc:
            return _failed(self.name, model, started, exc)
        message = ((body.get("choices") or [{}])[0].get("message") or {})
        choice = _message_text(message)
        usage = body.get("usage") or {}
        prompt_tokens = usage.get("prompt_tokens")
        completion_tokens = usage.get("completion_tokens")
        return Completion(
            provider=self.name,
            model=model,
            text=str(choice),
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            latency_ms=latency,
            cost_usd=_cost(model, prompt_tokens, completion_tokens),
            error="",
            fell_back=False,
        )


class OpenAIProvider(_OpenAIChat):
    name = "openai"
    default_model = "gpt-4o-mini"
    env_key = "OPENAI_API_KEY"
    model_envs = ("OPENAI_MODEL", "HARNESS_OPENAI_MODEL")
    url = "https://api.openai.com/v1/chat/completions"


class XAIProvider(_OpenAIChat):
    name = "xai"
    default_model = "grok-3-mini"
    env_key = "XAI_API_KEY"
    model_envs = ("XAI_MODEL", "HARNESS_XAI_MODEL")
    url = "https://api.x.ai/v1/chat/completions"


class OpenRouterProvider(_OpenAIChat):
    name = "openrouter"
    default_model = "openrouter/free"
    env_key = "OPENROUTER_API_KEY"
    model_envs = ("OPENROUTER_MODEL", "HARNESS_OPENROUTER_MODEL", "SIM_OPENROUTER_MODEL")
    url = "https://openrouter.ai/api/v1/chat/completions"


# Free chat models on Groq as of 2026-11-21 (rate-limit card).
# llama-3.1-8b-instant and llama-3.3-70b-versatile left the free tier on
# 2026-08-16. A persona or GROQ_MODEL can still name them for a plan that
# serves them. The shipped personas use the three ids below.
GROQ_FREE_MODELS = (
    "openai/gpt-oss-20b",
    "openai/gpt-oss-120b",
    "qwen/qwen3.8-27b",
)


def _message_text(message: dict) -> str:
    content = message.get("content") if isinstance(message, dict) else ""
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict):
                parts.append(str(part.get("text") or ""))
            else:
                parts.append(str(part))
        content = "".join(parts)
    return str(content or "")


def _groq_message_text(body: dict) -> str:
    message = ((body.get("choices") or [{}])[0].get("message") or {})
    text = _message_text(message)
    if text.strip():
        return text
    for key in ("reasoning", "reasoning_content"):
        extra = message.get(key)
        if isinstance(extra, str) and extra.strip():
            return extra
    return text


def _usable_model_json(text: str) -> bool:
    payload = parse_model_json(text)
    return isinstance(payload, dict) and "sentiment_score" in payload


class GroqProvider(_OpenAIChat):
    name = "groq"
    default_model = "openai/gpt-oss-20b"
    env_key = "GROQ_API_KEY"
    model_envs = ("GROQ_MODEL", "HARNESS_GROQ_MODEL", "SIM_GROQ_MODEL")
    url = "https://api.groq.com/openai/v1/chat/completions"

    def _payload(self, model: str, system: str, user: str, *, json_mode: bool) -> dict:
        payload = {
            "model": model,
            "temperature": 0,
            "max_tokens": 1500,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        }
        # gpt-oss spends the default reasoning budget before the JSON object,
        # and Groq then rejects the truncated generation.
        if "gpt-oss" in model:
            payload["reasoning_effort"] = "low"
        if json_mode:
            payload["response_format"] = {"type": "json_object"}
        return payload

    def _call(self, payload: dict, token: str) -> tuple[dict | None, float, str]:
        try:
            body, latency = _post_json(
                self.url,
                payload,
                {"Authorization": f"Bearer {token}"},
            )
            return body, latency, ""
        except urllib.error.HTTPError as exc:
            return None, 0.0, f"HTTP {exc.code}: {_http_error_body(exc)}"
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, KeyError) as exc:
            return None, 0.0, _error_detail(exc)

    def complete(self, system: str, user: str) -> Completion:
        model = self.model_name()
        started = time.perf_counter()
        token = _secret(self.env_key)
        body, latency, error = self._call(self._payload(model, system, user, json_mode=True), token)
        if body is not None and _usable_model_json(_groq_message_text(body)):
            return self._success(model, body, latency, started)
        raw_body = error.split(": ", 1)[1] if error.startswith("HTTP ") and ": " in error else ""
        recovered = _failed_generation(raw_body)
        if _usable_model_json(recovered):
            print(f"groq {model}: recovered JSON from failed_generation ({_snippet(recovered, 120)})")
            return self._text_success(model, recovered, latency, started)
        if body is None and not (_json_validation_failure(error) or _retryable_http(error)):
            snippet = _snippet(recovered)
            if snippet:
                error = f"failed_generation: {snippet}; {error}"
            return self._failure(model, error, started)
        retry_body, retry_latency, retry_error = self._call(
            self._payload(model, system, user, json_mode=False),
            token,
        )
        if retry_body is not None and _usable_model_json(_groq_message_text(retry_body)):
            print(f"groq {model}: plain retry after json mode failed")
            return self._success(model, retry_body, latency + retry_latency, started)
        snippet = _snippet(recovered)
        parts = []
        if snippet:
            parts.append(f"failed_generation: {snippet}")
        parts.append(retry_error or error or "plain retry was not usable JSON")
        return self._failure(model, "; ".join(parts), started)

    def _failure(self, model: str, error: str, started: float) -> Completion:
        return Completion(
            provider=self.name,
            model=model,
            text="",
            prompt_tokens=None,
            completion_tokens=None,
            latency_ms=(time.perf_counter() - started) * 1000.0,
            cost_usd=_cost(model, None, None),
            error=error[:500],
            fell_back=True,
        )

    def _success(self, model: str, body: dict, latency: float, started: float) -> Completion:
        text = _groq_message_text(body)
        usage = body.get("usage") or {}
        prompt_tokens = usage.get("prompt_tokens")
        completion_tokens = usage.get("completion_tokens")
        return Completion(
            provider=self.name,
            model=model,
            text=text,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            latency_ms=latency or (time.perf_counter() - started) * 1000.0,
            cost_usd=_cost(model, prompt_tokens, completion_tokens),
            error="",
            fell_back=False,
        )

    def _text_success(self, model: str, text: str, latency: float, started: float) -> Completion:
        return Completion(
            provider=self.name,
            model=model,
            text=text,
            prompt_tokens=None,
            completion_tokens=None,
            latency_ms=latency or (time.perf_counter() - started) * 1000.0,
            cost_usd=_cost(model, None, None),
            error="",
            fell_back=False,
        )


class HuggingFaceProvider(_OpenAIChat):
    name = "huggingface"
    default_model = "Qwen/Qwen2.5-7B-Instruct"
    env_key = "HF_TOKEN"
    model_envs = ("HF_MODEL", "HARNESS_HF_MODEL", "SIM_HF_MODEL")
    url = "https://router.huggingface.co/v1/chat/completions"

    def available(self) -> bool:
        return bool(os.environ.get("HF_TOKEN") or os.environ.get("HUGGINGFACE_API_KEY"))

    def complete(self, system: str, user: str) -> Completion:
        token = os.environ.get("HF_TOKEN") or os.environ.get("HUGGINGFACE_API_KEY") or ""
        os.environ["HF_TOKEN"] = token
        return super().complete(system, user)


class AnthropicProvider:
    name = "anthropic"
    default_model = "claude-3-5-haiku-latest"

    def model_name(self) -> str:
        return _env_first("ANTHROPIC_MODEL", "HARNESS_ANTHROPIC_MODEL", default=self.default_model)

    def available(self) -> bool:
        return bool(os.environ.get("ANTHROPIC_API_KEY"))

    def complete(self, system: str, user: str) -> Completion:
        model = self.model_name()
        started = time.perf_counter()
        try:
            body, latency = _post_json(
                "https://api.anthropic.com/v1/messages",
                {
                    "model": model,
                    "max_tokens": 1200,
                    "temperature": 0,
                    "system": system,
                    "messages": [{"role": "user", "content": user}],
                },
                {
                    "x-api-key": os.environ["ANTHROPIC_API_KEY"],
                    "anthropic-version": "2023-06-01",
                },
            )
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, KeyError) as exc:
            return _failed(self.name, model, started, exc)
        parts = body.get("content") or [{}]
        text = str(parts[0].get("text") or "") if parts else ""
        usage = body.get("usage") or {}
        return Completion(
            provider=self.name,
            model=model,
            text=text,
            prompt_tokens=usage.get("input_tokens"),
            completion_tokens=usage.get("output_tokens"),
            latency_ms=latency,
            cost_usd=_cost(model, None, None),
            error="",
            fell_back=False,
        )


class GeminiProvider:
    name = "gemini"
    default_model = "gemini-2.0-flash"

    def model_name(self) -> str:
        return _env_first("GEMINI_MODEL", "HARNESS_GEMINI_MODEL", "SIM_GEMINI_MODEL", default=self.default_model)

    def available(self) -> bool:
        return bool(os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY"))

    def complete(self, system: str, user: str) -> Completion:
        model = self.model_name()
        key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or ""
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}"
        started = time.perf_counter()
        try:
            body, latency = _post_json(
                url,
                {
                    "contents": [{"parts": [{"text": system + "\n\n" + user}]}],
                    "generationConfig": {"temperature": 0},
                },
                {},
            )
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            return _failed(self.name, model, started, exc)
        parts = (((body.get("candidates") or [{}])[0].get("content") or {}).get("parts") or [{}])
        text = str(parts[0].get("text") or "") if parts else ""
        usage = body.get("usageMetadata") or {}
        return Completion(
            provider=self.name,
            model=model,
            text=text,
            prompt_tokens=usage.get("promptTokenCount"),
            completion_tokens=usage.get("candidatesTokenCount"),
            latency_ms=latency,
            cost_usd=_cost(model, None, None),
            error="",
            fell_back=False,
        )


class OllamaProvider:
    name = "ollama"

    def model_name(self) -> str:
        return _env_first("OLLAMA_MODEL", "HARNESS_OLLAMA_MODEL", "SIM_OLLAMA_MODEL", default="llama3.2")

    def host(self) -> str:
        return os.environ.get("OLLAMA_HOST", "http://127.0.0.1:11434").rstrip("/")

    def enabled(self) -> bool:
        if os.environ.get("HARNESS_ENABLE_OLLAMA") == "1":
            return True
        if os.environ.get("SIM_ENABLE_OLLAMA") == "1":
            return True
        return bool(os.environ.get("OLLAMA_HOST"))

    def available(self) -> bool:
        if not self.enabled():
            return False
        try:
            with urllib.request.urlopen(self.host() + "/api/tags", timeout=2) as response:
                return response.status == 200
        except (urllib.error.URLError, TimeoutError):
            return False

    def complete(self, system: str, user: str) -> Completion:
        model = self.model_name()
        started = time.perf_counter()
        try:
            body, latency = _post_json(
                self.host() + "/api/chat",
                {
                    "model": model,
                    "stream": False,
                    "messages": [
                        {"role": "system", "content": system},
                        {"role": "user", "content": user},
                    ],
                },
                {},
            )
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            failed = _failed(self.name, model, started, exc)
            failed.cost_usd = 0.0
            return failed
        text = str((body.get("message") or {}).get("content") or "")
        return Completion(
            provider=self.name,
            model=model,
            text=text,
            prompt_tokens=None,
            completion_tokens=None,
            latency_ms=latency,
            cost_usd=0.0,
            error="",
            fell_back=False,
        )


def cursor_binary(home: Path | None = None) -> str | None:
    """Resolve cursor-agent, then the newer `agent` binary.

    The current installer links both names into ``~/.local/bin``. Older
    installs used ``~/.cursor/bin``. GitHub Actions does not put
    ``~/.local/bin`` on PATH unless the workflow adds it.
    """
    override = os.environ.get("CURSOR_AGENT_BIN", "").strip()
    if override:
        path = Path(override)
        if path.is_file():
            return str(path)
        return shutil.which(override)
    for name in ("cursor-agent", "agent"):
        found = shutil.which(name)
        if found:
            return found
    root = home or Path.home()
    for candidate in (
        root / ".local" / "bin" / "cursor-agent",
        root / ".local" / "bin" / "agent",
        root / ".cursor" / "bin" / "cursor-agent",
        root / ".cursor" / "bin" / "agent",
    ):
        if candidate.is_file():
            return str(candidate)
    return None


def _redact(text: str) -> str:
    raw = os.environ.get("CURSOR_API_KEY") or ""
    for value in {raw, raw.strip()}:
        if value:
            text = text.replace(value, "[redacted]")
    return text


def _cursor_key_rejected(*parts: str) -> bool:
    text = " ".join(part or "" for part in parts).lower()
    return "api key is invalid" in text or "invalid api key" in text


# A sentiment JSON reply is a few kilobytes. Anything past the cap is a log
# stream. Past the ceiling the process is stopped so it cannot fill the disk
# with transcripts or keep the Actions log growing.
CLI_OUTPUT_CAP = 256_000
CLI_OUTPUT_CEILING = 2_000_000

# Per-invocation caches. The installed binary under ~/.local and
# ~/.cursor/bin is not in this list.
CURSOR_SLOT_CACHES = (
    Path(".cursor") / "projects",
    Path(".cursor") / "chats",
    Path(".cursor") / "ai-tracking",
    Path(".cursor") / "browser-logs",
    Path(".cursor") / "logs",
    Path(".cursor") / "cli" / "cache",
)


def _cursor_cache_flag() -> bool:
    return os.environ.get("WAKE_CLEAR_CURSOR_CACHE", "").strip().lower() in {"1", "true", "yes"}


def clear_cursor_slot_caches(home: Path | None = None, *, force: bool = False) -> list[Path]:
    """Remove CLI transcripts and project caches. Keep the installed binary.

    With no home and without ``force``, this does nothing. That keeps a
    local wake from deleting the operator's Cursor project history. Tests
    pass a home directory. The workflow sets the flag and the wake passes
    ``force``.
    """
    if home is None and not force:
        return []
    root = home or Path.home()
    removed: list[Path] = []
    for relative in CURSOR_SLOT_CACHES:
        path = root / relative
        if not path.exists() and not path.is_symlink():
            continue
        if path.is_symlink() or path.is_file():
            path.unlink(missing_ok=True)
        else:
            shutil.rmtree(path, ignore_errors=True)
        removed.append(path)
    return removed


class _BoundedCapture:
    """Keep at most ``cap`` characters. Signal when ``ceiling`` has been read."""

    def __init__(self, cap: int, ceiling: int) -> None:
        self.cap = cap
        self.ceiling = ceiling
        self.chunks: list[str] = []
        self.stored = 0
        self.seen = 0
        self.truncated = False
        self.lock = threading.Lock()

    def add(self, line: str) -> bool:
        with self.lock:
            self.seen += len(line)
            if self.stored < self.cap:
                room = self.cap - self.stored
                piece = line if len(line) <= room else line[:room]
                if piece:
                    self.chunks.append(piece)
                    self.stored += len(piece)
                if len(piece) < len(line):
                    self.truncated = True
            else:
                self.truncated = True
            return self.seen >= self.ceiling

    def text(self) -> str:
        with self.lock:
            body = "".join(self.chunks)
            if self.truncated:
                return body + "\n[truncated]\n"
            return body


def _stop_cursor(proc: subprocess.Popen[str]) -> None:
    """Kill the CLI and any child it left holding the pipes."""
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        proc.kill()
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=2)


def _run_cursor(command: list[str], env: dict[str, str], timeout: float) -> subprocess.CompletedProcess[str]:
    """Run the CLI, but stop early when it reports an invalid key.

    A rejected key used to be able to sit until CURSOR_AGENT_TIMEOUT (180s)
    if the process printed the warning and kept running. The wake then paid
    that wait on every Cursor persona before Groq could answer.
    """
    proc = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        start_new_session=True,
    )
    stdout = _BoundedCapture(CLI_OUTPUT_CAP, CLI_OUTPUT_CEILING)
    stderr = _BoundedCapture(CLI_OUTPUT_CAP, CLI_OUTPUT_CEILING)
    stop = threading.Event()

    def _read(pipe, capture: _BoundedCapture) -> None:
        if pipe is None:
            return
        try:
            for line in iter(pipe.readline, ""):
                if capture.add(line) or stop.is_set():
                    stop.set()
                    return
        except Exception:
            return

    threads = [
        threading.Thread(target=_read, args=(proc.stdout, stdout), daemon=True),
        threading.Thread(target=_read, args=(proc.stderr, stderr), daemon=True),
    ]
    for thread in threads:
        thread.start()
    deadline = time.monotonic() + timeout
    timed_out = False
    try:
        while proc.poll() is None:
            if stop.is_set() or _cursor_key_rejected(stdout.text(), stderr.text()):
                _stop_cursor(proc)
                break
            if time.monotonic() >= deadline:
                timed_out = True
                _stop_cursor(proc)
                break
            time.sleep(0.05)
    finally:
        _stop_cursor(proc)
        for pipe in (proc.stdout, proc.stderr):
            if pipe is not None and not pipe.closed:
                pipe.close()
        for thread in threads:
            thread.join(timeout=0.5)
    if timed_out:
        raise subprocess.TimeoutExpired(
            command,
            timeout,
            output=stdout.text(),
            stderr=stderr.text(),
        )
    code = proc.returncode if proc.returncode is not None else 1
    return subprocess.CompletedProcess(command, code, stdout.text(), stderr.text())


class CursorProvider:
    """Headless Cursor CLI. Print mode, ask mode, no --force, key only via env."""

    name = "cursor"
    _rejected_keys: set[str] = set()

    def __init__(self) -> None:
        self._model_override = ""
        self.runner = None

    @classmethod
    def clear_rejections(cls) -> None:
        cls._rejected_keys.clear()

    @classmethod
    def note_rejected(cls, key: str) -> None:
        if key:
            cls._rejected_keys.add(key)

    def model_name(self) -> str:
        override = getattr(self, "_model_override", "")
        if override:
            return str(override)
        return _env_first("CURSOR_MODEL", "HARNESS_CURSOR_MODEL", default="")

    def available(self) -> bool:
        return bool(_secret("CURSOR_API_KEY"))

    def _rejected(self, model: str, detail: str, started: float) -> Completion:
        return Completion(
            provider=self.name,
            model=model,
            text="",
            prompt_tokens=None,
            completion_tokens=None,
            latency_ms=(time.perf_counter() - started) * 1000.0,
            cost_usd=None,
            error=detail[:500],
            fell_back=True,
        )

    def complete(self, system: str, user: str) -> Completion:
        model = self.model_name()
        logged = model or "default"
        started = time.perf_counter()
        key = _secret("CURSOR_API_KEY")
        if not key:
            return Completion(
                provider=self.name,
                model=logged,
                text="",
                prompt_tokens=None,
                completion_tokens=None,
                latency_ms=0.0,
                cost_usd=None,
                error="CURSOR_API_KEY is not set",
                fell_back=True,
            )
        if key in CursorProvider._rejected_keys:
            return self._rejected(logged, "cursor-agent rejected CURSOR_API_KEY as invalid.", started)
        binary = cursor_binary()
        if self.runner is None and not binary:
            return Completion(
                provider=self.name,
                model=logged,
                text="",
                prompt_tokens=None,
                completion_tokens=None,
                latency_ms=0.0,
                cost_usd=None,
                error="cursor-agent is not installed",
                fell_back=True,
            )
        prompt = system + "\n\n" + user
        workspace = tempfile.mkdtemp(prefix="cursor-persona-")
        command = [
            binary or "cursor-agent",
            "--print",
            "--output-format",
            "text",
            "--mode",
            "ask",
            "--trust",
            "--workspace",
            workspace,
        ]
        if model:
            command.extend(["--model", model])
        command.append(prompt)
        timeout = _cursor_timeout()
        try:
            env = os.environ.copy()
            env["CURSOR_API_KEY"] = key
            if self.runner is not None:
                result = self.runner(command, env, timeout)
            else:
                result = _run_cursor(command, env, timeout)
        except (OSError, subprocess.TimeoutExpired) as exc:
            detail = ""
            if isinstance(exc, subprocess.TimeoutExpired):
                stdout = exc.stdout if exc.stdout is not None else exc.output
                stderr = exc.stderr or ""
                if isinstance(stdout, bytes):
                    stdout = stdout.decode("utf-8", "replace")
                if isinstance(stderr, bytes):
                    stderr = stderr.decode("utf-8", "replace")
                detail = _strip_ansi(_redact(f"{stderr}\n{stdout or ''}"))
            if key and _cursor_key_rejected(detail):
                CursorProvider.note_rejected(key)
                return self._rejected(
                    logged,
                    "cursor-agent rejected CURSOR_API_KEY as invalid. " + _snippet(detail),
                    started,
                )
            failed = _failed(self.name, logged, started, exc)
            failed.error = _redact(failed.error)
            return failed
        finally:
            shutil.rmtree(workspace, ignore_errors=True)
            if _cursor_cache_flag():
                clear_cursor_slot_caches(force=True)
        latency = (time.perf_counter() - started) * 1000.0
        detail = _strip_ansi(_redact((result.stderr or result.stdout or "").strip()))
        if _cursor_key_rejected(detail):
            CursorProvider.note_rejected(key)
            return self._rejected(
                logged,
                "cursor-agent rejected CURSOR_API_KEY as invalid. " + detail,
                started,
            )
        if result.returncode != 0 and not _usable_model_json(result.stdout or ""):
            shown = detail or "cursor-agent failed"
            return Completion(
                provider=self.name,
                model=logged,
                text="",
                prompt_tokens=None,
                completion_tokens=None,
                latency_ms=latency,
                cost_usd=None,
                error=shown[:500],
                fell_back=True,
            )
        return Completion(
            provider=self.name,
            model=logged,
            text=result.stdout or "",
            prompt_tokens=None,
            completion_tokens=None,
            latency_ms=latency,
            cost_usd=None,
            error="",
            fell_back=False,
        )


def _cursor_timeout() -> float:
    raw = os.environ.get("CURSOR_AGENT_TIMEOUT", "").strip()
    if not raw:
        return 180.0
    try:
        return max(1.0, float(raw))
    except ValueError:
        return 180.0


class LlamaCppProvider:
    name = "llamacpp"

    def available(self) -> bool:
        model = os.environ.get("LLAMA_CPP_MODEL")
        binary = os.environ.get("LLAMA_CPP_BIN", "llama-cli")
        return bool(model and Path_exists(model) and shutil.which(binary))

    def complete(self, system: str, user: str) -> Completion:
        model = os.environ.get("LLAMA_CPP_MODEL", "")
        binary = os.environ.get("LLAMA_CPP_BIN", "llama-cli")
        started = time.perf_counter()
        try:
            result = subprocess.run(
                [binary, "-m", model, "-p", system + "\n\n" + user, "-n", "256", "--no-display-prompt"],
                check=False,
                capture_output=True,
                text=True,
                timeout=120,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            failed = _failed(self.name, model, started, exc)
            failed.cost_usd = 0.0
            return failed
        if result.returncode != 0:
            return Completion(
                provider=self.name,
                model=model,
                text="",
                prompt_tokens=None,
                completion_tokens=None,
                latency_ms=(time.perf_counter() - started) * 1000.0,
                cost_usd=0.0,
                error=result.stderr[-400:],
                fell_back=True,
            )
        return Completion(
            provider=self.name,
            model=model,
            text=result.stdout,
            prompt_tokens=None,
            completion_tokens=None,
            latency_ms=(time.perf_counter() - started) * 1000.0,
            cost_usd=0.0,
            error="",
            fell_back=False,
        )


def Path_exists(path: str) -> bool:
    from pathlib import Path

    return Path(path).is_file()


PROVIDERS = {
    "rule": RuleProvider,
    "cursor": CursorProvider,
    "anthropic": AnthropicProvider,
    "xai": XAIProvider,
    "openai": OpenAIProvider,
    "openrouter": OpenRouterProvider,
    "groq": GroqProvider,
    "huggingface": HuggingFaceProvider,
    "gemini": GeminiProvider,
    "ollama": OllamaProvider,
    "llamacpp": LlamaCppProvider,
}
# Groq is the default when its key is set. xAI stays available, after the
# other keyed providers, so a stray XAI_API_KEY does not take the wake.
AUTO_ORDER = (
    GroqProvider,
    AnthropicProvider,
    OpenAIProvider,
    OpenRouterProvider,
    GeminiProvider,
    HuggingFaceProvider,
    XAIProvider,
    OllamaProvider,
    LlamaCppProvider,
)


def select_provider(name: str):
    if name == "auto":
        for cls in AUTO_ORDER:
            provider = cls()
            if provider.available():
                return provider
        return RuleProvider()
    cls = PROVIDERS.get(name)
    if cls is None:
        raise ValueError(f"unknown provider {name!r}")
    provider = cls()
    if name != "rule" and not provider.available():
        return RuleProvider()
    return provider


def choose_completion(providers, call, accept) -> tuple[Completion, str]:
    """Use the first provider whose reply `accept` allows.

    A provider named `rule` is the terminal writer and is not judged.
    Notes list why earlier providers were skipped. The caller logs
    `completion.provider`, which is the one that actually answered.
    """
    notes: list[str] = []
    for provider in providers:
        if provider.name == "rule":
            return call(provider), "; ".join(notes)
        if not provider.available():
            notes.append(f"{provider.name}: unavailable")
            continue
        completion = call(provider)
        ok, reason = accept(completion)
        if ok:
            return completion, "; ".join(notes)
        notes.append(f"{provider.name}: {reason or 'unusable reply'}")
    return RuleProvider().complete("", ""), "; ".join(notes)


def parse_model_score(text: str) -> float | None:
    """Pull a sentiment_score from a model reply. None when the reply is unusable."""
    payload = parse_model_json(text)
    if not isinstance(payload, dict) or "sentiment_score" not in payload:
        return None
    try:
        score = float(payload["sentiment_score"])
    except (TypeError, ValueError):
        return None
    if -1.0 <= score <= 1.0:
        return score
    return None


def parse_model_json(text: str) -> dict | None:
    if not text:
        return None
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        payload = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None
