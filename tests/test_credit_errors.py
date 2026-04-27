"""Provider credit/billing rejections (OpenRouter 402, Anthropic
"credit balance is too low", OpenAI quota) bubble up as a typed
`CreditError` and `run_agent` translates that into a clean
`AgentResult(status="error", summary="insufficient credits: ...")`
instead of letting a LiteLLM stack trace propagate to the caller.
"""

from __future__ import annotations

import pytest

from tmuxllm.llm import CreditError, LiteLLMClient, _is_credit_error

# --- Detector unit tests (cheap, no async, no fixtures) -----------------------


def test_is_credit_error_matches_openrouter_402():
    """OpenRouter wraps 402 in `OpenrouterException - {"error":{"message":
    "This request requires more credits..."}}`. Detector recognises it."""
    exc = Exception(
        "litellm.APIError: APIError: OpenrouterException - "
        '{"error":{"message":"This request requires more credits, or fewer '
        "max_tokens. You requested up to 65536 tokens, but can only afford "
        '9256."}}',
    )
    assert _is_credit_error(exc)


def test_is_credit_error_matches_anthropic_billing():
    """Anthropic returns `Your credit balance is too low to access the
    Claude API` for accounts without active credits."""
    exc = Exception(
        "anthropic.BadRequestError: Error code: 400 - "
        "{'error': {'type': 'invalid_request_error', "
        "'message': 'Your credit balance is too low to access the Claude API. "
        "Please go to Plans & Billing to upgrade or purchase credits.'}}",
    )
    assert _is_credit_error(exc)


def test_is_credit_error_matches_openai_quota():
    """OpenAI surfaces quota exhaustion as 'You exceeded your current
    quota'."""
    exc = Exception(
        "openai.RateLimitError: Error code: 429 - {'error': {'message': "
        "'You exceeded your current quota, please check your plan and "
        "billing details.'}}",
    )
    assert _is_credit_error(exc)


def test_is_credit_error_matches_payment_required():
    """Generic 402 from any provider should match."""
    exc = Exception("Client error '402 Payment Required' for url 'https://x'")
    assert _is_credit_error(exc)


def test_is_credit_error_misses_unrelated_errors():
    """Non-credit errors must not be misclassified — connection drops,
    timeouts, bad model names, etc. should propagate as themselves."""
    assert not _is_credit_error(ConnectionError("connection reset by peer"))
    assert not _is_credit_error(TimeoutError("request timed out"))
    assert not _is_credit_error(ValueError("bad model name"))
    assert not _is_credit_error(Exception("404 not found"))


# --- LiteLLMClient integration (monkeypatches litellm.acompletion) ------------


async def test_litellm_client_remaps_credit_error(monkeypatch):
    """When `litellm.acompletion` raises a credit-shaped exception, the
    `LiteLLMClient.stream` async generator re-raises as `CreditError` so
    callers don't have to pattern-match the LiteLLM exception zoo."""
    import litellm

    async def _fake_acompletion(**kwargs):
        raise RuntimeError(
            "OpenrouterException - This request requires more credits",
        )

    monkeypatch.setattr(litellm, "acompletion", _fake_acompletion)

    client = LiteLLMClient(model="openrouter/test", api_key="fake")
    with pytest.raises(CreditError, match="requires more credits"):
        async for _ in client.stream(messages=[], tools=[]):
            pass


async def test_litellm_client_passes_through_non_credit_errors(monkeypatch):
    """Non-credit errors from `litellm.acompletion` must propagate unchanged
    — we only intercept the billing class."""
    import litellm

    async def _fake_acompletion(**kwargs):
        raise ConnectionError("upstream went away")

    monkeypatch.setattr(litellm, "acompletion", _fake_acompletion)

    client = LiteLLMClient(model="openrouter/test", api_key="fake")
    with pytest.raises(ConnectionError, match="upstream"):
        async for _ in client.stream(messages=[], tools=[]):
            pass


# --- run_agent integration (real tmux server, mocked LLM) --------------------


@pytest.mark.tmux
async def test_run_agent_returns_clean_status_on_credit_error(
    short_tmp,
    tmux_server,
    pane_id,
    monkeypatch,
):
    """`run_agent` must translate a `CreditError` raised by the LLM stream
    into `AgentResult(status="error", summary="insufficient credits: ...")`
    instead of letting the underlying ExceptionGroup propagate. The
    provider's diagnostic message must survive into the summary so the
    user can act on it (top up, raise key limit, etc.)."""
    from tmuxllm import agent as agent_mod
    from tmuxllm.agent import AgentConfig, run_agent

    # Pin a LiteLLM-routed profile: this test monkeypatches LiteLLMClient, so
    # the profile must not be one of the `claude-cli/...`-model profiles
    # (which route through ClaudeCLIClient and bypass the patch).
    profile_name = "claude-opus"

    class _CreditFailureLLM:
        """Fake LiteLLMClient that raises CreditError on first stream call."""

        def __init__(self, *args, **kwargs) -> None:
            pass

        async def stream(self, *, messages, tools):
            raise CreditError(
                "OpenrouterException - This request requires more credits, "
                "visit https://openrouter.ai/settings/keys",
            )
            yield  # unreachable; marks this as an async generator

    monkeypatch.setattr(agent_mod, "LiteLLMClient", _CreditFailureLLM)

    cfg = AgentConfig(
        pane=pane_id,
        socket_path=str(short_tmp / "agent.sock"),
        goal="any goal",
        profile_path=profile_name,
        tmux_socket=tmux_server,
        session_log_enabled=False,
    )
    result = await run_agent(cfg)

    assert result.status == "error"
    assert result.summary.lower().startswith("insufficient credits"), result.summary
    # Provider's actionable message must survive — the URL is what helps
    # the user fix the problem.
    assert "openrouter.ai/settings/keys" in result.summary
