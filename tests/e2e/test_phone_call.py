"""
A whole phone call: Twilio's webhook, its audio websocket, and a real Pipecat pipeline in between.

Only the paid services are replaced, by small Pipecat services that hear, think and speak from a script.
"""

import asyncio
import audioop
import base64
import json
import math
import struct
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import httpx
import pytest
import uvicorn
import websockets
from pipecat.frames.frames import (
    InputAudioRawFrame,
    LLMContextFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMTextFrame,
    TranscriptionFrame,
    TTSAudioRawFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.serializers.twilio import TwilioFrameSerializer
from pipecat.services.llm_service import LLMService
from pipecat.services.settings import LLMSettings, TTSSettings
from pipecat.services.tts_service import TTSService
from pipecat.turns.user_start import VADUserTurnStartStrategy
from pipecat.turns.user_stop import SpeechTimeoutUserTurnStopStrategy
from pipecat.turns.user_turn_strategies import UserTurnStrategies
from twilio.request_validator import RequestValidator

from src.voice_agent.config.registry import TenantRegistry
from src.voice_agent.config.settings import Settings
from src.voice_agent.core.pipecat_orchestrator import PipecatOrchestrator
from src.voice_agent.core.pipecat_services import CallServices
from src.voice_agent.main import create_app

TOKEN = "test-auth-token"
CALLER, CLINIC = "+15551234567", "+15559876543"


def tone(ms: int, rate: int, volume: int = 9000) -> bytes:
    return b"".join(
        struct.pack("<h", int(volume * math.sin(2 * math.pi * 440 * i / rate))) for i in range(rate * ms // 1000)
    )


class Ears(FrameProcessor):
    """Hears a loud sound as the next line of the script, once it has gone quiet again."""

    def __init__(self, lines: list[str]):
        super().__init__()
        self._lines, self._talking, self._quiet = list(lines), False, 0

    async def process_frame(self, frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        await self.push_frame(frame, direction)
        if not isinstance(frame, InputAudioRawFrame):
            return
        if audioop.max(frame.audio, 2) > 2000:
            if not self._talking:
                await self.broadcast_frame(VADUserStartedSpeakingFrame)
            self._talking, self._quiet = True, 0
        elif self._talking:
            self._quiet += 1
            if self._quiet == 5 and self._lines:
                self._talking = False
                await self.push_frame(TranscriptionFrame(self._lines.pop(0), CALLER, "now", finalized=True))
                await self.broadcast_frame(VADUserStoppedSpeakingFrame)


class Mind(LLMService):
    """Gives scripted replies, and keeps every conversation it was shown."""

    def __init__(self, replies: list[str]):
        super().__init__(settings=LLMSettings(model="script"))
        self.replies, self.seen, self.tools = list(replies), [], None

    async def process_frame(self, frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if not isinstance(frame, LLMContextFrame):
            await self.push_frame(frame, direction)
            return
        self.seen.append(list(frame.context.get_messages()))
        self.tools = frame.context.tools
        await self.push_frame(LLMFullResponseStartFrame())
        await self.push_frame(LLMTextFrame(self.replies.pop(0) if self.replies else "Okay."))
        await self.push_frame(LLMFullResponseEndFrame())


class Mouth(TTSService):
    """Speaks everything as a steady tone."""

    def __init__(self, ms: int = 400):
        super().__init__(settings=TTSSettings(model=None, voice=None, language=None), push_stop_frames=True)
        self._ms = ms

    async def run_tts(self, text: str, context_id: str):
        yield TTSAudioRawFrame(tone(self._ms, 24000), 24000, 1, context_id=context_id)


@asynccontextmanager
async def service(monkeypatch, tmp_path, port: int, hears: list[str], says: list[str], speech_ms: int = 400):
    tenant = tmp_path / "clinic.yaml"
    tenant.write_text(
        "tenant_id: clinic\n"
        "persona: {name: Sarah, voice_id: v1, system_prompt: You are Sarah.}\n"
        "llm: {provider: openai, model: gpt-4}\n"
        "tts: {provider: elevenlabs}\n",
        encoding="utf-8",
    )
    # Hanging up is a request to Twilio, so it is only counted here.
    hang_up = AsyncMock()
    monkeypatch.setattr(TwilioFrameSerializer, "_hang_up_call", hang_up)
    settings = Settings(
        _env_file=None,
        twilio_auth_token=TOKEN,
        twilio_account_sid="ACtest",
        public_url=f"http://127.0.0.1:{port}",
        tenant_config_dir=tmp_path,
        tenant_numbers={CLINIC: "clinic"},
    )
    mind = Mind(says)
    orchestrator = PipecatOrchestrator(
        TenantRegistry(tmp_path, dict(settings.tenant_numbers)),
        settings=settings,
        service_builder=lambda *_: CallServices(stt=Ears(hears), llm=mind, tts=Mouth(speech_ms)),
    )
    build = orchestrator.initialize_pipeline

    async def quick_turns(*args, **kwargs):
        call = await build(*args, **kwargs)
        call._turn_strategies = UserTurnStrategies(
            start=[VADUserTurnStartStrategy()], stop=[SpeechTimeoutUserTurnStopStrategy(user_speech_timeout=0.1)]
        )
        return call

    monkeypatch.setattr(orchestrator, "initialize_pipeline", quick_turns)
    server = uvicorn.Server(uvicorn.Config(create_app(settings, orchestrator), port=port, log_level="error"))
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.02)
    try:
        yield orchestrator, mind
    finally:
        server.should_exit = True
        await task


async def announce(port: int, call_sid: str = "CA1", sign: bool = True, to: str = CLINIC) -> httpx.Response:
    form = {"CallSid": call_sid, "From": CALLER, "To": to, "Direction": "inbound"}
    url = f"http://127.0.0.1:{port}/twilio/voice"
    signature = RequestValidator(TOKEN).compute_signature(url, form) if sign else "forged"
    async with httpx.AsyncClient() as http:
        return await http.post(url, data=form, headers={"X-Twilio-Signature": signature})


def token_in(twiml: str) -> str:
    return twiml.split('name="token" value="')[1].split('"')[0]


class Phone:
    """Twilio's side of the audio websocket."""

    def __init__(self, socket):
        self._socket, self.heard, self.cleared = socket, 0, 0

    async def pick_up(self, token: str, call_sid: str = "CA1") -> None:
        start = {"streamSid": "MZ1", "callSid": call_sid, "customParameters": {"token": token}}
        await self._socket.send(json.dumps({"event": "connected", "protocol": "Call"}))
        await self._socket.send(json.dumps({"event": "start", "streamSid": "MZ1", "start": start}))

    async def listen(self) -> None:
        async for raw in self._socket:
            message = json.loads(raw)
            if message["event"] == "media":
                self.heard += len(base64.b64decode(message["media"]["payload"]))
            elif message["event"] == "clear":
                self.cleared += 1

    async def send(self, audio: bytes) -> None:
        audio = audioop.lin2ulaw(audio, 2)
        for i in range(0, len(audio), 160):
            payload = base64.b64encode(audio[i : i + 160]).decode()
            await self._socket.send(json.dumps({"event": "media", "streamSid": "MZ1", "media": {"payload": payload}}))
            await asyncio.sleep(0.02)

    async def talk(self) -> None:
        await self.send(tone(300, 8000) + bytes(8000))


async def until(check, seconds: float = 10) -> None:
    async with asyncio.timeout(seconds):
        while not check():
            await asyncio.sleep(0.02)


@pytest.mark.e2e
async def test_a_caller_is_greeted_heard_and_answered(monkeypatch, tmp_path):
    says = ["Hello, this is Sarah.", "Tuesday at ten is free."]
    async with service(monkeypatch, tmp_path, 8431, ["I need an appointment."], says) as (calls, mind):
        twiml = (await announce(8431)).text
        async with websockets.connect("ws://127.0.0.1:8431/twilio/media") as socket:
            phone = Phone(socket)
            await phone.pick_up(token_in(twiml))
            listening = asyncio.create_task(phone.listen())
            await until(lambda: phone.heard >= 3000)
            await asyncio.sleep(0.5)
            greeting = phone.heard
            await phone.talk()
            await until(lambda: phone.heard >= greeting + 3000)
            await asyncio.sleep(0.5)
            listening.cancel()
        await until(lambda: calls.get_session_count() == 0)

    session = calls._session_manager.get_session("CA1")
    assert [(t.speaker, t.transcript) for t in session.conversation_history] == [
        ("agent", "Hello, this is Sarah."),
        ("user", "I need an appointment."),
        ("agent", "Tuesday at ten is free."),
    ]
    assert session.tenant_id == "clinic" and not session.is_active()
    assert mind.seen[-1][-1]["content"] == "I need an appointment."


@pytest.mark.e2e
async def test_talking_over_the_agent_stops_it(monkeypatch, tmp_path):
    async with service(monkeypatch, tmp_path, 8432, ["Wait."], ["A long greeting.", "Yes?"], speech_ms=6000) as (calls, _):
        twiml = (await announce(8432)).text
        async with websockets.connect("ws://127.0.0.1:8432/twilio/media") as socket:
            phone = Phone(socket)
            await phone.pick_up(token_in(twiml))
            listening = asyncio.create_task(phone.listen())
            await until(lambda: phone.heard >= 3000)
            await phone.talk()
            # Twilio is told to throw away the speech it has not played yet.
            await until(lambda: phone.cleared >= 1)
            listening.cancel()
        await until(lambda: calls.get_session_count() == 0)


@pytest.mark.e2e
async def test_only_an_announced_call_gets_a_line(monkeypatch, tmp_path):
    async with service(monkeypatch, tmp_path, 8433, [], ["Hello."]) as (calls, _):
        token = token_in((await announce(8433)).text)
        for bad_token, sid in (("guess", "CA1"), (token, "CA-someone-else"), (token, "CA1")):
            # The last one is right, but a token is spent the first time it is shown.
            async with websockets.connect("ws://127.0.0.1:8433/twilio/media") as socket:
                await Phone(socket).pick_up(bad_token, sid)
                with pytest.raises(websockets.ConnectionClosed):
                    await asyncio.wait_for(socket.recv(), 5)
        assert calls.get_session_count() == 0


@pytest.mark.e2e
async def test_the_webhook_answers_only_twilio_and_only_known_numbers(monkeypatch, tmp_path):
    async with service(monkeypatch, tmp_path, 8434, [], []):
        assert (await announce(8434, sign=False)).status_code == 403
        unknown = await announce(8434, to="+15550000000")
        assert unknown.status_code == 200 and "<Hangup" in unknown.text and "<Stream" not in unknown.text
        async with httpx.AsyncClient() as http:
            assert (await http.get("http://127.0.0.1:8434/health")).json() == {"status": "ok", "active_calls": 0}


@pytest.mark.e2e
@pytest.mark.parametrize("missing", ["twilio_account_sid", "twilio_auth_token"])
async def test_without_twilio_credentials_no_call_is_taken(tmp_path, missing):
    keys = {"twilio_account_sid": "ACtest", "twilio_auth_token": TOKEN, missing: ""}
    app = create_app(Settings(_env_file=None, tenant_config_dir=tmp_path, **keys))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test") as http:
        reply = await http.post("/twilio/voice", data={"CallSid": "CA1"})
    assert reply.status_code == 503 and missing.upper() in reply.text
