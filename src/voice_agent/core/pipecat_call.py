"""One phone call, running on a Pipecat pipeline."""

import asyncio
import inspect
import logging
from collections.abc import Callable
from typing import Any

from pipecat.adapters.llm.schemas.function_schema import FunctionSchema
from pipecat.adapters.llm.schemas.tools_schema import ToolsSchema
from pipecat.frames.frames import EndFrame, LLMRunFrame
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    LLMContextAggregatorPair,
    LLMUserAggregatorParams,
)
from pipecat.services.llm_service import FunctionCallParams
from pipecat.transports.base_transport import BaseTransport
from pipecat.turns.user_mute import AlwaysUserMuteStrategy
from pipecat.workers.runner import WorkerRunner

from ..config.schema import TenantConfig
from .pipecat_services import CallServices
from .tool_executor import ToolExecutor

logger = logging.getLogger(__name__)

PHONE_SAMPLE_RATE = 8000
OnTurn = Callable[[str, str], None]
"""Called with the speaker ('user' or 'agent') and what they said."""


class PipecatCall:
    """
    Joins a transport, a tenant's services and its tools into a Pipecat pipeline.

    Pipecat handles speech detection, turn taking and interruptions. This class decides what
    goes into the pipeline and tells the session what was said.
    """

    def __init__(
        self,
        tenant: TenantConfig,
        transport: BaseTransport,
        services: CallServices,
        tools: ToolExecutor | None = None,
        on_turn: OnTurn | None = None,
        turn_strategies: Any = None,
    ):
        self.tenant = tenant
        self._transport = transport
        self._services = services
        self._tools = tools or ToolExecutor()
        self._on_turn = on_turn
        self._turn_strategies = turn_strategies
        self._worker: PipelineWorker | None = None

    @property
    def is_active(self) -> bool:
        return self._worker is not None and not self._worker.has_finished()

    async def initialize(self) -> None:
        """Builds the pipeline. Nothing is sent or received until `run`."""
        context = LLMContext(tools=self._tools_schema())
        params = LLMUserAggregatorParams()
        if self._turn_strategies is not None:
            params.user_turn_strategies = self._turn_strategies
        if not self.tenant.constraints.enable_barge_in:
            params.user_mute_strategies = [AlwaysUserMuteStrategy()]
        listening, remembering = LLMContextAggregatorPair(context, user_params=params)

        self._worker = PipelineWorker(
            Pipeline(
                [
                    self._transport.input(),
                    self._services.stt,
                    listening,
                    self._services.llm,
                    self._services.tts,
                    self._transport.output(),
                    remembering,
                ]
            ),
            params=PipelineParams(
                audio_in_sample_rate=PHONE_SAMPLE_RATE,
                audio_out_sample_rate=PHONE_SAMPLE_RATE,
                enable_metrics=True,
            ),
            enable_rtvi=False,
        )

        @self._transport.event_handler("on_client_connected")
        async def connected(_transport: Any, _client: Any) -> None:
            context.add_message(
                {"role": "user", "content": "(The caller has just been connected. Greet them.)"}
            )
            await self._worker.queue_frames([LLMRunFrame()])

        @self._transport.event_handler("on_client_disconnected")
        async def disconnected(_transport: Any, _client: Any) -> None:
            await self.shutdown()

        @listening.event_handler("on_user_turn_stopped")
        async def caller_spoke(_aggregator: Any, _strategy: Any, message: Any) -> None:
            self._record("user", message.content)

        @remembering.event_handler("on_assistant_turn_stopped")
        async def agent_spoke(_aggregator: Any, message: Any) -> None:
            self._record("agent", message.content)

    async def run(self) -> None:
        """Runs the call until somebody hangs up or the tenant's time limit is reached."""
        if self._worker is None:
            await self.initialize()
        runner = WorkerRunner(handle_sigint=False)
        limit = asyncio.create_task(self._end_after(self.tenant.constraints.max_call_duration))
        try:
            await runner.add_workers(self._worker)
            await runner.run()
        finally:
            limit.cancel()

    async def shutdown(self) -> None:
        if self.is_active:
            await self._worker.cancel()

    async def _end_after(self, seconds: int) -> None:
        await asyncio.sleep(seconds)
        logger.info("Call reached its limit of %d seconds", seconds)
        await self._worker.queue_frame(EndFrame())

    def _record(self, speaker: str, text: str | None) -> None:
        if self._on_turn and text and text.strip():
            self._on_turn(speaker, text.strip())

    def _tools_schema(self) -> ToolsSchema:
        """
        The tools the model may call.

        A tool is only offered when something can run it. Otherwise the model would promise a
        caller an appointment that nobody books.
        """
        schemas = []
        for tool in self.tenant.tools:
            if tool.name not in self._tools.list_tools():
                logger.warning("Tool '%s' has no handler, so it is not offered", tool.name)
                continue
            schemas.append(
                FunctionSchema(
                    name=tool.name,
                    description=tool.description,
                    properties=tool.parameters_schema.get("properties", {}),
                    required=tool.parameters_schema.get("required", []),
                )
            )
            self._services.llm.register_function(tool.name, self._run_tool)
        return ToolsSchema(standard_tools=schemas)

    async def _run_tool(self, call: FunctionCallParams) -> None:
        arguments = dict(call.arguments)
        # Handlers may block on a clinic's API, so they stay off the audio loop.
        result = await asyncio.to_thread(self._tools.execute_tool, call.function_name, arguments)
        if not result.success:
            await call.result_callback({"error": result.error})
            return
        data = result.data
        if inspect.isawaitable(data):
            try:
                data = await data
            except Exception as e:
                message = self._tools.handle_tool_error(e, call.function_name)
                await call.result_callback({"error": message})
                return
        await call.result_callback(data)
