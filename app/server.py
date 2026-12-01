from __future__ import annotations

import array
import asyncio
import json
import logging
import secrets
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app import __version__
from app.config import Settings
from app.livetranslate import (
    INPUT_SAMPLE_RATE,
    OUTPUT_SAMPLE_RATE,
    LiveTranslateClient,
    LiveTranslateError,
    SessionOptions,
    normalize_event,
)


BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"
settings = Settings.from_env()

# Audio-path session logging (added 2026-11-26, Jenya's request): one
# line per session start/ready/end plus a 10-second level summary, so
# translator bugs (silence in, no audio out, drops) can be caught from
# server.log afterwards. Phrase TEXT is never logged — only event
# types and lengths (the page captions remain the only text record).
audiolog = logging.getLogger("streambridge.audio")
audiolog.setLevel(logging.INFO)
if not audiolog.handlers:
    _ah = logging.StreamHandler()
    _ah.setFormatter(logging.Formatter("%(asctime)s AUDIO %(message)s"))
    audiolog.addHandler(_ah)
    audiolog.propagate = False


class _SessionAudioLog:
    def __init__(self, sid: str) -> None:
        self.sid = sid
        self.t0 = time.monotonic()
        self.last_flush = self.t0
        self.in_bytes = 0
        self.out_bytes = 0
        self.out_events = 0
        self.phrases = 0
        self._w_sumsq = 0.0
        self._w_samples = 0
        self._w_peak = 0.0
        self._w_in_bytes = 0
        self._w_out_bytes = 0

    def feed_in(self, data: bytes) -> None:
        self.in_bytes += len(data)
        self._w_in_bytes += len(data)
        samples = array.array("h")
        samples.frombytes(data[: len(data) - (len(data) % 2)])
        s = 0.0
        peak = self._w_peak
        for v in samples:
            fv = v / 32768.0
            s += fv * fv
            if abs(fv) > peak:
                peak = abs(fv)
        self._w_sumsq += s
        self._w_samples += len(samples)
        self._w_peak = peak
        self.maybe_flush()

    def feed_out(self, nbytes: int) -> None:
        self.out_bytes += nbytes
        self._w_out_bytes += nbytes
        self.out_events += 1
        self.maybe_flush()

    def maybe_flush(self) -> None:
        now = time.monotonic()
        if now - self.last_flush >= 10:
            self.flush()
            self.last_flush = now

    def flush(self) -> None:
        rms = (self._w_sumsq / self._w_samples) ** 0.5 if self._w_samples else 0.0
        audiolog.info(
            "[%s] t=%.0fs in_rms=%.4f in_peak=%.3f in=%dB out=%dB phrases=%d",
            self.sid, time.monotonic() - self.t0, rms, self._w_peak,
            self._w_in_bytes, self._w_out_bytes, self.phrases,
        )
        self._w_sumsq = 0.0
        self._w_samples = 0
        self._w_peak = 0.0
        self._w_in_bytes = 0
        self._w_out_bytes = 0

    def end(self, reason: str) -> None:
        self.flush()
        audiolog.info(
            "[%s] end reason=%s dur=%.0fs total_in=%dB total_out=%dB out_events=%d phrases=%d",
            self.sid, reason, time.monotonic() - self.t0,
            self.in_bytes, self.out_bytes, self.out_events, self.phrases,
        )

app = FastAPI(title="StreamBridge", version=__version__)
app.add_middleware(
    TrustedHostMiddleware,
    allowed_hosts=["127.0.0.1", "localhost", "::1", "testserver"],
)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


class ConfigUpdate(BaseModel):
    api_key: str = Field(default="", max_length=512)
    region: str = "intl"
    workspace_id: str = Field(default="", max_length=128)


class ClientConfig(BaseModel):
    type: str
    voice_clone_mode: str = "once"
    phrases: dict[str, str] = Field(default_factory=dict)


@app.middleware("http")
async def local_security_headers(request: Request, call_next: Any) -> Any:
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; script-src 'self'; style-src 'self'; "
        "connect-src 'self' ws: wss:; media-src 'self' blob:; "
        "img-src 'self' data:; base-uri 'none'; frame-ancestors 'none'"
    )
    return response


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/config")
async def get_config() -> dict[str, Any]:
    return settings.public_dict()


def valid_http_origin(request: Request) -> bool:
    """Same rule as the WebSocket origin check (audit LOW-1).

    A missing Origin (curl, tests, non-browser callers) is allowed;
    a present but non-local Origin is rejected, so a malicious web
    page cannot silently rewrite the local key/region or burn quota
    with a simple cross-site POST.
    """
    origin = request.headers.get("origin")
    if not origin:
        return True
    return (urlparse(origin).hostname or "").lower() in {"127.0.0.1", "localhost", "::1"}


def _foreign_origin_response() -> JSONResponse:
    return JSONResponse(
        status_code=403,
        content={"ok": False, "message": "Запрос отклонён: источник не локальный"},
    )


@app.post("/api/config")
async def update_config(request: Request, update: ConfigUpdate) -> Any:
    if not valid_http_origin(request):
        return _foreign_origin_response()
    try:
        settings.update_runtime(
            api_key=update.api_key,
            region=update.region,
            workspace_id=update.workspace_id,
        )
    except ValueError as exc:
        return {"ok": False, "message": str(exc), **settings.public_dict()}
    if not settings.configured:
        return {
            "ok": False,
            "message": "Введите API key или задайте DASHSCOPE_API_KEY в .env",
            **settings.public_dict(),
        }
    return {"ok": True, **settings.public_dict()}


@app.post("/api/config/check")
async def check_config(request: Request) -> Any:
    if not valid_http_origin(request):
        return _foreign_origin_response()
    client = LiveTranslateClient(settings, SessionOptions(), _discard_event)
    try:
        await client.connect()
        return {"ok": True, "message": "Соединение и настройки модели приняты"}
    except LiveTranslateError as exc:
        return {"ok": False, "message": str(exc)}
    finally:
        await client.close()


async def _discard_event(_: dict[str, Any]) -> None:
    return None


async def safe_send(websocket: WebSocket, payload: dict[str, Any]) -> bool:
    try:
        await websocket.send_json(payload)
        return True
    except (RuntimeError, WebSocketDisconnect):
        return False


def valid_browser_origin(websocket: WebSocket) -> bool:
    origin = websocket.headers.get("origin")
    if not origin:
        return True
    return (urlparse(origin).hostname or "").lower() in {"127.0.0.1", "localhost", "::1"}


@app.websocket("/ws/translate")
async def translate_socket(websocket: WebSocket) -> None:
    if not valid_browser_origin(websocket):
        await websocket.close(code=1008, reason="Local origin required")
        return
    await websocket.accept()
    client: LiveTranslateClient | None = None
    tasks: set[asyncio.Task[Any]] = set()
    slog = _SessionAudioLog(secrets.token_hex(3))
    end_reason = "disconnect"

    try:
        raw_config = await asyncio.wait_for(websocket.receive_text(), timeout=15)
        config = ClientConfig.model_validate_json(raw_config)
        if config.type != "config":
            raise ValueError("Первое сообщение должно иметь type=config")
        options = SessionOptions(
            voice_clone_mode=config.voice_clone_mode,
            phrases=config.phrases,
        )
        options.validate()
        audiolog.info("[%s] start voice_clone=%s", slog.sid, options.voice_clone_mode)

        client = LiveTranslateClient(settings, options, lambda event: safe_send(websocket, event))
        await client.connect()
        if not await safe_send(
            websocket,
            {
                "type": "server_ready",
                "input_sample_rate": INPUT_SAMPLE_RATE,
                "output_sample_rate": OUTPUT_SAMPLE_RATE,
                "model": settings.model,
                "voice_clone_mode": options.voice_clone_mode,
            },
        ):
            end_reason = "ready_send_failed"
            return
        audiolog.info("[%s] ready model=%s", slog.sid, settings.model)

        async def browser_to_model() -> bool:
            while True:
                message = await websocket.receive()
                if message.get("type") == "websocket.disconnect":
                    return False
                audio = message.get("bytes")
                if audio:
                    slog.feed_in(audio)
                    await client.send_audio(audio)
                    continue
                text = message.get("text")
                if not text:
                    continue
                try:
                    control = json.loads(text)
                except json.JSONDecodeError:
                    continue
                if control.get("type") == "finish":
                    await client.finish()
                    return True

        async def model_to_browser() -> None:
            nonlocal end_reason
            while True:
                event = await client.receive()
                if event.get("type") == "error":
                    end_reason = "model_error"
                    await safe_send(
                        websocket,
                        {"type": "server_error", "message": normalize_event(event).get("message")},
                    )
                    return
                normalized = normalize_event(event)
                if normalized.get("type") == "model_audio":
                    b64 = normalized.get("audio") or ""
                    slog.feed_out(len(b64) * 3 // 4)
                if normalized.get("translation_final") or normalized.get("source_final"):
                    slog.phrases += 1
                if not await safe_send(websocket, normalized):
                    return
                if event.get("type") == "session.finished":
                    return

        browser_task = asyncio.create_task(browser_to_model())
        model_task = asyncio.create_task(model_to_browser())
        tasks = {browser_task, model_task}
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)

        if browser_task in done:
            finishing = browser_task.result()
            if finishing and not model_task.done():
                end_reason = "finished"
                try:
                    await asyncio.wait_for(model_task, timeout=45)
                except TimeoutError:
                    end_reason = "finish_timeout"
                    await safe_send(
                        websocket,
                        {"type": "server_error", "message": "Тайм-аут при получении последней фразы"},
                    )
            else:
                model_task.cancel()
        else:
            if end_reason == "disconnect":
                end_reason = "model_ended"
            model_task.result()
            browser_task.cancel()
    except WebSocketDisconnect:
        pass
    except (ValueError, json.JSONDecodeError) as exc:
        end_reason = "error: %s" % exc
        await safe_send(websocket, {"type": "server_error", "message": str(exc)})
    except LiveTranslateError as exc:
        end_reason = "error: %s" % exc
        await safe_send(websocket, {"type": "server_error", "message": str(exc)})
    except Exception as exc:
        end_reason = "error: %s" % exc
        await safe_send(
            websocket,
            {"type": "server_error", "message": f"Сессия остановлена: {exc}"},
        )
    finally:
        try:
            slog.end(end_reason)
        except Exception:
            pass
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if client is not None:
            await client.close()
        try:
            await websocket.close()
        except RuntimeError:
            pass
