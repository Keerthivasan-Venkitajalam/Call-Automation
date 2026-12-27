"""Turns a tenant's configuration into the Pipecat services that run its calls."""

from dataclasses import dataclass
from typing import Any

from pipecat.services.deepgram.stt import DeepgramSTTService
from pipecat.services.elevenlabs.tts import ElevenLabsTTSService
from pipecat.services.ollama.llm import OLLamaLLMService
from pipecat.services.openai.llm import OpenAILLMService
from pipecat.services.openai.tts import OpenAITTSService

from ..config.schema import LLMProvider, TenantConfig, TTSProvider, VoiceSettings
from ..config.settings import Settings


@dataclass
class CallServices:
    """The three services one call needs."""

    stt: Any
    llm: Any
    tts: Any


def system_prompt(tenant: TenantConfig) -> str:
    """The persona's prompt, with the tenant's limits stated in words the model can follow."""
    return (
        f"{tenant.persona.system_prompt.strip()}\n\n"
        "You are on a phone call. Everything you write is spoken aloud, so use plain sentences only.\n"
        f"Use at most {tenant.constraints.response_brevity} sentences in a reply."
    )


def build_stt(settings: Settings) -> DeepgramSTTService:
    return DeepgramSTTService(api_key=_key(settings.deepgram_api_key, "DEEPGRAM_API_KEY"))


def build_llm(tenant: TenantConfig, settings: Settings) -> OpenAILLMService:
    llm = tenant.llm
    options = {
        "model": llm.model,
        "temperature": llm.temperature,
        "max_tokens": llm.max_tokens,
        "system_instruction": system_prompt(tenant),
    }
    if llm.provider == LLMProvider.OLLAMA:
        return OLLamaLLMService(
            base_url=_openai_path(settings.ollama_base_url),
            settings=OLLamaLLMService.Settings(**options),
        )
    if llm.provider == LLMProvider.VLLM:
        # vLLM speaks the OpenAI protocol and needs no key of its own.
        return OpenAILLMService(
            api_key="unused",
            base_url=_openai_path(settings.vllm_base_url),
            settings=OpenAILLMService.Settings(**options),
        )
    return OpenAILLMService(
        api_key=_key(settings.openai_api_key, "OPENAI_API_KEY"),
        settings=OpenAILLMService.Settings(**options),
    )


def build_tts(tenant: TenantConfig, settings: Settings) -> ElevenLabsTTSService | OpenAITTSService:
    provider = tenant.tts.provider if tenant.tts else TTSProvider(settings.tts_provider)
    if provider == TTSProvider.OPENAI:
        return OpenAITTSService(
            api_key=_key(settings.openai_api_key, "OPENAI_API_KEY"),
            settings=OpenAITTSService.Settings(voice=tenant.persona.voice_id),
        )
    voice = (tenant.tts.voice_settings if tenant.tts else None) or VoiceSettings()
    return ElevenLabsTTSService(
        api_key=_key(settings.elevenlabs_api_key, "ELEVENLABS_API_KEY"),
        settings=ElevenLabsTTSService.Settings(
            voice=tenant.persona.voice_id,
            model="eleven_flash_v2_5",
            stability=voice.stability,
            similarity_boost=voice.similarity_boost,
            style=voice.style,
            use_speaker_boost=voice.use_speaker_boost,
        ),
    )


def build_services(tenant: TenantConfig, settings: Settings) -> CallServices:
    return CallServices(
        stt=build_stt(settings), llm=build_llm(tenant, settings), tts=build_tts(tenant, settings)
    )


def _key(value: str, name: str) -> str:
    if not value or value.startswith("your_"):
        raise RuntimeError(f"{name} is not set")
    return value


def _openai_path(url: str) -> str:
    url = url.rstrip("/")
    return url if url.endswith("/v1") else f"{url}/v1"
