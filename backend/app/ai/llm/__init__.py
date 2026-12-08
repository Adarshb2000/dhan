"""LLM provider factory. The only place a concrete provider is imported.

The concrete provider modules import no heavy library at module level
(the heavy libraries are imported inside LlamaCppProvider methods),
so importing this package is always cheap.
"""

from app.ai.llm.base import LLMProvider


def get_llm_provider(settings) -> LLMProvider:
    backend = (settings.llm_backend or "").strip().lower()
    if backend == "llamacpp":
        from app.ai.llm.llamacpp_provider import LlamaCppProvider

        return LlamaCppProvider(model_path=settings.model_path, n_gpu_layers=settings.n_gpu_layers)
    if backend == "openai_compat":
        from app.ai.llm.openai_compat_provider import OpenAICompatProvider

        return OpenAICompatProvider(
            base_url=settings.openai_compat_base_url,
            api_key=settings.openai_compat_api_key,
            model=settings.openai_compat_model,
            timeout=float(settings.llm_timeout),
        )
    if backend == "mock":
        from app.ai.llm.mock_provider import MockProvider

        return MockProvider()
    raise ValueError(
        f"Unknown LLM_BACKEND {settings.llm_backend!r}; expected llamacpp, openai_compat or mock"
    )
