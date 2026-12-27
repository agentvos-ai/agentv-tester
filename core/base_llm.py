from abc import ABC, abstractmethod
from collections.abc import Callable, Generator
from typing import Any


class BaseLLMProvider(ABC):
    """Abstract interface for LLM providers."""

    def __init__(self, config: Any):
        self.config = config

    @abstractmethod
    def chat(
        self,
        messages: list[dict[str, str]],
        tools: list[dict[str, Any]] | None = None,
        **kwargs,
    ) -> dict[str, Any]:
        """Synchronous chat completion."""

    @abstractmethod
    def stream(
        self,
        messages: list[dict[str, str]],
        tools: list[dict[str, Any]] | None = None,
        **kwargs,
    ) -> Generator[dict[str, Any], None, None]:
        """Streaming chat completion."""

    @property
    @abstractmethod
    def supports_tool_calling(self) -> bool:
        """Returns True if the provider supports native tool calling."""


class FallbackLLMProvider(BaseLLMProvider):
    """
    Resilient wrapper that cascades through multiple providers on failure.
    Useful for handling rate limits or outages with local fallbacks.
    """

    def __init__(self, primary: BaseLLMProvider, fallbacks: list[BaseLLMProvider]):
        self.primary = primary
        self.fallbacks = fallbacks
        self.current_provider = primary
        self.last_call_metadata: dict[str, Any] = {}
        super().__init__(primary.config)

    @staticmethod
    def _provider_identity(provider: BaseLLMProvider) -> tuple[str, str]:
        cfg = getattr(provider, "config", None)
        provider_name = (
            getattr(cfg, "provider", None)
            or getattr(provider, "provider_name", None)
            or provider.__class__.__name__.replace("Provider", "").lower()
        )
        model_name = getattr(cfg, "model", None) or "unknown"
        return str(provider_name), str(model_name)

    def chat(
        self,
        messages: list[dict[str, str]],
        tools: list[dict[str, Any]] | None = None,
        tool_formatter: Callable[[BaseLLMProvider], list[dict[str, Any]] | None]
        | None = None,
        **kwargs,
    ) -> dict[str, Any]:
        providers = [self.primary] + self.fallbacks
        last_error = None
        fallback_events: list[dict[str, str]] = []

        for index, provider in enumerate(providers):
            p_name, m_name = self._provider_identity(provider)
            effective_tools = (
                tool_formatter(provider) if tool_formatter is not None else tools
            )
            try:
                self.current_provider = provider
                result = provider.chat(messages, tools=effective_tools, **kwargs)
                cfg = getattr(provider, "config", None)
                extra = getattr(cfg, "extra", {}) if cfg is not None else {}
                completion_params = (
                    dict(extra.get("completion_params", {}))
                    if isinstance(extra, dict)
                    and isinstance(extra.get("completion_params"), dict)
                    else {}
                )
                self.last_call_metadata = {
                    "provider": p_name,
                    "model": m_name,
                    "fallback_occurred": index > 0,
                    "fallback_events": list(fallback_events),
                    "completion_params": completion_params,
                    "tool_schemas": effective_tools,
                }
                return result
            except Exception as e:  # noqa: BLE001 - fallback boundary across diverse LLM SDKs
                import logging

                logger = logging.getLogger(__name__)
                logger.warning(
                    f"LLM Provider {provider.__class__.__name__} failed: {e!s}. "
                    "Trying next fallback..."
                )
                fallback_events.append(
                    {
                        "provider": p_name,
                        "model": m_name,
                        "error_type": type(e).__name__,
                        "error": str(e),
                    }
                )
                last_error = e
                continue

        raise last_error or RuntimeError("All LLM providers failed.")

    def stream(
        self,
        messages: list[dict[str, str]],
        tools: list[dict[str, Any]] | None = None,
        tool_formatter: Callable[[BaseLLMProvider], list[dict[str, Any]] | None]
        | None = None,
        **kwargs,
    ) -> Generator[dict[str, Any], None, None]:
        providers = [self.primary] + self.fallbacks
        last_error = None
        fallback_events: list[dict[str, str]] = []

        for index, provider in enumerate(providers):
            p_name, m_name = self._provider_identity(provider)
            effective_tools = (
                tool_formatter(provider) if tool_formatter is not None else tools
            )
            try:
                self.current_provider = provider
                # We need to exhaust the generator to see if it fails
                yield from provider.stream(messages, tools=effective_tools, **kwargs)
                self.last_call_metadata = {
                    "provider": p_name,
                    "model": m_name,
                    "fallback_occurred": index > 0,
                    "fallback_events": list(fallback_events),
                }
                return
            except Exception as e:  # noqa: BLE001 - fallback boundary across diverse LLM SDKs
                import logging

                logger = logging.getLogger(__name__)
                logger.warning(
                    f"LLM Provider {provider.__class__.__name__} failed in stream: {e!s}. "
                    "Trying next fallback..."
                )
                fallback_events.append(
                    {
                        "provider": p_name,
                        "model": m_name,
                        "error_type": type(e).__name__,
                        "error": str(e),
                    }
                )
                last_error = e
                continue

        raise last_error or RuntimeError("All LLM providers failed in stream.")

    @property
    def supports_tool_calling(self) -> bool:
        return self.current_provider.supports_tool_calling
