"""Tests that a tenant's configuration really reaches the Pipecat services and the model."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.voice_agent.config.registry import TenantRegistry
from src.voice_agent.config.settings import Settings
from src.voice_agent.core.pipecat_call import PipecatCall
from src.voice_agent.core.pipecat_services import (
    build_llm,
    build_services,
    build_stt,
    build_tts,
    system_prompt,
)
from src.voice_agent.core.tool_executor import ToolDefinition, ToolExecutor

TENANTS = Path(__file__).parents[2] / "config" / "tenants"


@pytest.fixture
def clinic():
    return TenantRegistry(TENANTS).load_tenant_config("example_healthcare").model_copy(deep=True)


@pytest.fixture
def settings():
    return Settings(_env_file=None, openai_api_key="sk-o", deepgram_api_key="dg", elevenlabs_api_key="el")


@pytest.mark.parametrize("tenant", ["example_healthcare", "example_automotive", "example_customer_service"])
def test_every_example_tenant_builds(tenant, settings):
    services = build_services(TenantRegistry(TENANTS).load_tenant_config(tenant), settings)
    assert services.stt and services.llm and services.tts


def test_voice_settings_reach_elevenlabs(clinic, settings):
    clinic.tts.voice_settings.stability = 0.9
    clinic.tts.voice_settings.style = 0.1
    chosen = build_tts(clinic, settings)._settings
    assert (chosen.stability, chosen.style, chosen.voice) == (0.9, 0.1, clinic.persona.voice_id)


def test_model_settings_and_limits_reach_the_model(clinic, settings):
    chosen = build_llm(clinic, settings)._settings
    assert (chosen.model, chosen.temperature, chosen.max_tokens) == ("gpt-4", 0.7, 150)
    assert "You are Sarah" in chosen.system_instruction
    assert "at most 3 sentences" in system_prompt(clinic)


@pytest.mark.parametrize(
    ("provider", "address"), [("ollama", "http://gpu:11434/v1"), ("vllm", "http://gpu:9000/v1")]
)
def test_local_models_are_called_at_their_own_address(clinic, provider, address):
    clinic.llm = clinic.llm.model_copy(update={"provider": provider, "model": "llama3.1"})
    settings = Settings(_env_file=None, ollama_base_url="http://gpu:11434", vllm_base_url="http://gpu:9000/")
    assert str(build_llm(clinic, settings)._client.base_url).rstrip("/") == address


@pytest.mark.parametrize("key", ["", "your_deepgram_api_key_here"])
def test_a_missing_key_is_named(key):
    with pytest.raises(RuntimeError, match="DEEPGRAM_API_KEY"):
        build_stt(Settings(_env_file=None, deepgram_api_key=key))


def call_with(tenant, tools: ToolExecutor) -> PipecatCall:
    return PipecatCall(tenant, Mock(), Mock(), tools=tools)


def handler(name: str, run) -> ToolExecutor:
    tools = ToolExecutor()
    schema = {"type": "object", "properties": {"day": {"type": "string"}}, "required": ["day"]}
    tools.register_tool(ToolDefinition(name=name, description="", parameters_schema=schema, handler=run))
    return tools


def test_only_tools_that_can_run_are_offered(clinic):
    call = call_with(clinic, handler("search_appointments", lambda _: {}))
    assert [t.name for t in call._tools_schema().standard_tools] == ["search_appointments"]
    call._services.llm.register_function.assert_called_once()


async def _slots(arguments):
    return {"slots": [arguments["day"]]}


@pytest.mark.parametrize("run", [lambda a: {"slots": [a["day"]]}, _slots], ids=["plain", "async"])
async def test_a_tool_call_returns_its_result(clinic, run):
    assert await run_tool(clinic, run, {"day": "Tuesday"}) == {"slots": ["Tuesday"]}


async def _broken(_):
    raise TimeoutError("the clinic did not answer")


@pytest.mark.parametrize(("run", "arguments"), [(_broken, {"day": "Tuesday"}), (_slots, {})], ids=["fails", "bad input"])
async def test_a_failed_tool_tells_the_model(clinic, run, arguments):
    assert "error" in await run_tool(clinic, run, arguments)


async def run_tool(clinic, run, arguments):
    results = []

    async def keep(result):
        results.append(result)

    request = SimpleNamespace(function_name="search_appointments", arguments=arguments, result_callback=keep)
    await call_with(clinic, handler("search_appointments", run))._run_tool(request)
    return results[0]
