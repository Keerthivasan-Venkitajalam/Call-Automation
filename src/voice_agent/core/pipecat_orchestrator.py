"""
Runs calls on Pipecat.

The PipecatOrchestrator finds the tenant a call belongs to, opens a session for it, and runs the
call on a Pipecat pipeline built from that tenant's configuration.

**Validates: Requirements 1.3, 1.4, 11.5**
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from pipecat.transports.base_transport import BaseTransport

from ..config.registry import TenantRegistry
from ..config.schema import TenantConfig
from ..config.settings import Settings
from ..config.settings import settings as default_settings
from .pipecat_call import PipecatCall
from .pipecat_services import CallServices, build_services
from .session_manager import SessionManager
from .tool_executor import ToolExecutor

logger = logging.getLogger(__name__)


@dataclass
class CallMetadata:
    """Metadata for an incoming call."""
    caller_id: str
    call_sid: str
    from_number: str | None = None
    to_number: str | None = None
    additional_data: dict[str, Any] | None = None


class PipecatOrchestrator:
    """
    Connects tenants, sessions and tools to Pipecat pipelines.

    **Validates: Requirements 1.3, 1.4, 11.5**
    """

    def __init__(
        self,
        tenant_registry: TenantRegistry,
        session_manager: SessionManager | None = None,
        settings: Settings = default_settings,
        tool_executor: ToolExecutor | None = None,
        service_builder: Callable[[TenantConfig, Settings], CallServices] = build_services,
    ):
        """
        Initialize the Pipecat Orchestrator.

        Args:
            tenant_registry: Where tenant configurations come from
            session_manager: Keeps what was said in each call
            settings: API keys and addresses
            tool_executor: Holds the handlers for the tools tenants configure
            service_builder: Makes the speech and language services for a tenant
        """
        self._tenant_registry = tenant_registry
        self._session_manager = session_manager or SessionManager()
        self._settings = settings
        self._tool_executor = tool_executor or ToolExecutor()
        self._build_services = service_builder
        self._active_pipelines: dict[str, PipecatCall] = {}
        logger.info("Pipecat Orchestrator initialized")

    def route_call(self, caller_id: str, call_metadata: CallMetadata) -> TenantConfig:
        """
        Find the tenant for a call: by who is calling, then by the number they dialled, then the default.

        Raises:
            KeyError: If none of those leads to a tenant
        """
        try:
            tenant_id = self._tenant_registry.get_tenant_by_caller(caller_id)
        except KeyError:
            tenant_id = self._tenant_for_number(call_metadata.to_number) or self._settings.default_tenant
            if not tenant_id:
                raise
        tenant_config = self._tenant_registry.load_tenant_config(tenant_id)
        logger.info("Routed to tenant: %s", tenant_id)
        return tenant_config

    def _tenant_for_number(self, number: str | None) -> str | None:
        if not number:
            return None
        try:
            return self._tenant_registry.get_tenant_by_caller(number)
        except KeyError:
            return None

    async def initialize_pipeline(
        self,
        session_id: str,
        tenant_config: TenantConfig,
        transport: BaseTransport | None = None,
    ) -> PipecatCall:
        """Create the Pipecat call for a session from its tenant's configuration."""
        if transport is None:
            raise ValueError("A call needs a transport to carry its audio")

        def remember(speaker: str, text: str) -> None:
            self._session_manager.add_turn(session_id, speaker, text)

        return PipecatCall(
            tenant=tenant_config,
            transport=transport,
            services=self._build_services(tenant_config, self._settings),
            tools=self._tool_executor,
            on_turn=remember,
        )

    async def run_call(self, call_metadata: CallMetadata, transport: BaseTransport) -> dict[str, Any] | None:
        """Run a call from pick-up to hang-up, and return its session summary."""
        session_id = call_metadata.call_sid
        call = await self.start_session(session_id, call_metadata.caller_id, call_metadata, transport)
        try:
            await call.run()
        finally:
            summary = await self.stop_session(session_id)
        return summary

    async def start_session(
        self,
        session_id: str,
        caller_id: str,
        call_metadata: CallMetadata,
        transport: BaseTransport | None = None,
    ) -> PipecatCall:
        """
        Start a new voice session.

        Creates session, routes to tenant, initializes pipeline, and starts it.

        Args:
            session_id: Unique session identifier
            caller_id: Caller identification
            call_metadata: Call metadata
            transport: Carries the call's audio

        Returns:
            The call, ready to run

        Raises:
            KeyError: If caller cannot be routed to tenant
            RuntimeError: If pipeline initialization fails

        **Validates: Requirements 1.3, 1.4, 11.5**
        """
        logger.info("Starting session: %s for caller: %s", session_id, caller_id)

        try:
            # Route call to tenant
            tenant_config = self.route_call(caller_id, call_metadata)

            # Create session
            self._session_manager.create_session(
                tenant_id=tenant_config.tenant_id,
                caller_id=caller_id,
                session_id=session_id,
                metadata={
                    "call_sid": call_metadata.call_sid,
                    "from_number": call_metadata.from_number,
                    "to_number": call_metadata.to_number,
                    "additional_data": call_metadata.additional_data,
                },
            )
            logger.info("Created session: %s for tenant: %s", session_id, tenant_config.tenant_id)

            # Initialize pipeline
            pipeline = await self.initialize_pipeline(session_id, tenant_config, transport)

            # Initialize pipeline components
            await pipeline.initialize()

            # Store active pipeline
            self._active_pipelines[session_id] = pipeline

            logger.info("Session started successfully: %s", session_id)
            return pipeline

        except Exception as e:
            logger.error("Failed to start session %s: %s", session_id, str(e))
            # Cleanup on failure
            self._session_manager.delete_session(session_id)
            raise

    async def stop_session(
        self,
        session_id: str,
        persist: bool = True,
    ) -> dict[str, Any] | None:
        """
        Stop a voice session and cleanup resources.

        Shuts down pipeline, ends session, and optionally persists logs.

        Args:
            session_id: Session identifier to stop
            persist: Whether to persist session data (default: True)

        Returns:
            Session summary dictionary, or None if session not found

        **Validates: Requirements 11.5, 11.6**
        """
        logger.info("Stopping session: %s (persist=%s)", session_id, persist)

        # Get pipeline
        pipeline = self._active_pipelines.get(session_id)

        if pipeline:
            try:
                # Shutdown pipeline
                await pipeline.shutdown()
                logger.info("Pipeline shutdown complete for session: %s", session_id)
            except Exception as e:
                logger.error("Error shutting down pipeline for session %s: %s", session_id, str(e))
            finally:
                # Remove from active pipelines
                del self._active_pipelines[session_id]
        else:
            logger.warning("No active pipeline found for session: %s", session_id)

        # Cleanup session
        summary = self._session_manager.cleanup_session(session_id, persist=persist)

        if summary:
            logger.info("Session stopped: %s (duration: %.2fs)",
                       session_id,
                       summary.get("duration_seconds", 0))
        else:
            logger.warning("Session not found: %s", session_id)

        return summary

    def get_active_pipeline(self, session_id: str) -> PipecatCall | None:
        """
        Get active pipeline for a session.

        Args:
            session_id: Session identifier

        Returns:
            The call if active, None otherwise
        """
        return self._active_pipelines.get(session_id)

    def get_active_session_ids(self) -> list[str]:
        """
        Get list of active session IDs.

        Returns:
            List of active session identifiers
        """
        return list(self._active_pipelines.keys())

    def get_session_count(self) -> int:
        """
        Get count of active sessions.

        Returns:
            Number of active sessions
        """
        return len(self._active_pipelines)
