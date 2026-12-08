"""Unit tests for _LiteLLMBackend and LLMClient backend selection."""
from unittest.mock import MagicMock, patch



def test_gemini_backend_selected_by_default(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "fake-key")
    from core.llm_client import LLMClient, LLMConfig, _GeminiBackend
    cfg = LLMConfig(llm_provider="", gemini_model="gemini-2.5-flash", gemini_api_key="fake-key")
    client = LLMClient(cfg)
    assert isinstance(client._backend, _GeminiBackend)
    assert client._backend.model == "gemini-2.5-flash"


def test_litellm_backend_selected_for_openai(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-fake")
    from core.llm_client import LLMClient, LLMConfig, _LiteLLMBackend
    cfg = LLMConfig(llm_provider="openai", llm_model="openai/gpt-4o-mini",
                    gemini_model="gemini-2.5-flash", gemini_api_key="")
    client = LLMClient(cfg)
    assert isinstance(client._backend, _LiteLLMBackend)
    assert client._backend.model == "openai/gpt-4o-mini"


def test_litellm_backend_selected_for_anthropic():
    from core.llm_client import LLMClient, LLMConfig, _LiteLLMBackend
    cfg = LLMConfig(llm_provider="anthropic", llm_model="anthropic/claude-opus-4-8",
                    gemini_model="gemini-2.5-flash", gemini_api_key="")
    client = LLMClient(cfg)
    assert isinstance(client._backend, _LiteLLMBackend)


def test_gemini_provider_stays_on_gemini_backend(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "fake-key")
    from core.llm_client import LLMClient, LLMConfig, _GeminiBackend
    cfg = LLMConfig(llm_provider="gemini", llm_model="gemini/gemini-2.5-flash",
                    gemini_model="gemini-2.5-flash", gemini_api_key="fake-key")
    client = LLMClient(cfg)
    assert isinstance(client._backend, _GeminiBackend)


def test_litellm_backend_generate_text():
    from core.llm_client import _LiteLLMBackend
    backend = _LiteLLMBackend(model="openai/gpt-4o-mini")
    mock_resp = MagicMock()
    mock_resp.choices[0].message.content = "Hello world"
    with patch("litellm.completion", return_value=mock_resp) as mock_comp:
        result = backend.generate_text(system="sys", user="hi")
    assert result == "Hello world"
    mock_comp.assert_called_once()


def test_litellm_backend_generate_json():
    from core.llm_client import _LiteLLMBackend
    backend = _LiteLLMBackend(model="openai/gpt-4o-mini")
    mock_resp = MagicMock()
    mock_resp.choices[0].message.content = '{"key": "value"}'
    with patch("litellm.completion", return_value=mock_resp):
        result = backend._generate(system="sys", user="json pls")
    assert result == {"key": "value"}