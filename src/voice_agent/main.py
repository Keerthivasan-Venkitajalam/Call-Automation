"""
The service that answers phone calls.

    uvicorn voice_agent.main:app --host 0.0.0.0 --port 8000

Point a Twilio number's voice webhook at `POST {PUBLIC_URL}/twilio/voice`. Twilio asks that address
what to do with a call, and is told to open a websocket to `/twilio/media`. The call's audio travels
over that websocket into a Pipecat pipeline.
"""

import asyncio
import logging
import re
import secrets
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

from fastapi import FastAPI, HTTPException, Request, Response, WebSocket
from pipecat.runner.utils import parse_telephony_websocket
from pipecat.serializers.twilio import TwilioFrameSerializer
from pipecat.transports.websocket.fastapi import FastAPIWebsocketParams, FastAPIWebsocketTransport
from twilio.request_validator import RequestValidator
from twilio.twiml.voice_response import Connect, VoiceResponse

from .config.registry import TenantRegistry
from .config.settings import Settings
from .config.settings import settings as default_settings
from .core.pipecat_orchestrator import CallMetadata, PipecatOrchestrator

logger = logging.getLogger(__name__)

ANSWER_WITHIN_S = 60


@dataclass
class Expected:
    """Calls Twilio has announced, waiting for their audio. Each token opens one websocket, once."""

    calls: dict[str, tuple[CallMetadata, float]] = field(default_factory=dict)

    def add(self, call: CallMetadata) -> str:
        now = time.monotonic()
        self.calls = {t: c for t, c in self.calls.items() if now - c[1] < ANSWER_WITHIN_S}
        token = secrets.token_urlsafe(24)
        self.calls[token] = (call, now)
        return token

    def claim(self, token: object, call_sid: object) -> CallMetadata | None:
        call, announced = self.calls.pop(token, (None, 0.0)) if isinstance(token, str) else (None, 0.0)
        if call is None or time.monotonic() - announced > ANSWER_WITHIN_S or call.call_sid != call_sid:
            return None
        return call


def create_app(
    settings: Settings = default_settings, orchestrator: PipecatOrchestrator | None = None
) -> FastAPI:
    expected = Expected()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.orchestrator = orchestrator or PipecatOrchestrator(
            TenantRegistry(settings.tenant_config_dir, dict(settings.tenant_numbers)), settings=settings
        )
        yield
        calls: PipecatOrchestrator = app.state.orchestrator
        await asyncio.gather(
            *(calls.stop_session(s) for s in calls.get_active_session_ids()), return_exceptions=True
        )

    app = FastAPI(title="Voice Agent", lifespan=lifespan)

    def public_url(request: Request) -> str:
        return (settings.public_url or str(request.base_url)).rstrip("/")

    @app.get("/health")
    async def health() -> dict[str, object]:
        return {"status": "ok", "active_calls": app.state.orchestrator.get_session_count()}

    @app.post("/twilio/voice")
    async def incoming_call(request: Request) -> Response:
        """Twilio asks what to do with a call. Only requests Twilio signed are answered."""
        for name in ("twilio_account_sid", "twilio_auth_token"):
            value = getattr(settings, name)
            if not value or value.startswith("your_"):
                raise HTTPException(503, f"{name.upper()} is not set")
        form = {k: str(v) for k, v in (await request.form()).items()}
        signature = request.headers.get("X-Twilio-Signature", "")
        address = f"{public_url(request)}/twilio/voice"
        if not RequestValidator(settings.twilio_auth_token).validate(address, form, signature):
            raise HTTPException(403, "This request was not signed by Twilio")

        call = CallMetadata(
            caller_id=form.get("From", ""),
            call_sid=form.get("CallSid", ""),
            from_number=form.get("From"),
            to_number=form.get("To"),
            additional_data={"direction": form.get("Direction")},
        )
        reply = VoiceResponse()
        try:
            app.state.orchestrator.route_call(call.caller_id, call)
        except (KeyError, FileNotFoundError, ValueError) as e:
            logger.error("No tenant can take call %s: %s", call.call_sid, e)
            reply.say("Sorry, this number is not set up yet. Goodbye.")
            reply.hangup()
        else:
            connect = Connect()
            stream = connect.stream(url=re.sub(r"^http", "ws", public_url(request)) + "/twilio/media")
            stream.parameter(name="token", value=expected.add(call))
            reply.append(connect)
        return Response(str(reply), media_type="application/xml")

    @app.websocket("/twilio/media")
    async def call_audio(socket: WebSocket) -> None:
        """The audio of a call announced to `/twilio/voice`."""
        await socket.accept()
        try:
            async with asyncio.timeout(10):
                kind, data = await parse_telephony_websocket(socket)
        except Exception:
            kind, data = None, {}
        call = None
        if kind == "twilio":
            call = expected.claim((data.get("body") or {}).get("token"), data.get("call_id"))
        if call is None:
            await socket.close(code=1008)
            return

        transport = FastAPIWebsocketTransport(
            socket,
            FastAPIWebsocketParams(
                audio_in_enabled=True,
                audio_out_enabled=True,
                add_wav_header=False,
                serializer=TwilioFrameSerializer(
                    stream_sid=data["stream_id"],
                    call_sid=call.call_sid,
                    account_sid=settings.twilio_account_sid,
                    auth_token=settings.twilio_auth_token,
                ),
            ),
        )
        await app.state.orchestrator.run_call(call, transport)

    return app


app = create_app()
