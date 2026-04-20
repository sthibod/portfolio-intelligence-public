"""Tests for llm_gateway: retry, credit detection, extraction, ledger."""

from unittest.mock import MagicMock

import anthropic
import pytest

import llm_gateway


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _text_block(text: str):
    b = MagicMock()
    b.type = "text"
    b.text = text
    return b


def _search_result_block():
    b = MagicMock()
    b.type = "web_search_tool_result"
    return b


def _mock_response(text: str = "hello", input_tokens: int = 10,
                   output_tokens: int = 5, cache_create: int = 0,
                   cache_read: int = 0, searches: int = 0,
                   stop_reason: str = "end_turn",
                   model: str = "claude-sonnet-4-6"):
    resp = MagicMock()
    resp.content = [_text_block(text)] + [_search_result_block() for _ in range(searches)]
    resp.usage.input_tokens = input_tokens
    resp.usage.output_tokens = output_tokens
    resp.usage.cache_creation_input_tokens = cache_create
    resp.usage.cache_read_input_tokens = cache_read
    resp.stop_reason = stop_reason
    resp.model = model
    return resp


def _mock_client(side_effect=None, return_value=None):
    client = MagicMock()
    if side_effect is not None:
        client.messages.create.side_effect = side_effect
    else:
        client.messages.create.return_value = return_value or _mock_response()
    return client


def _rate_limit_error(retry_after: str | None = None):
    resp = MagicMock()
    resp.status_code = 429
    resp.headers = {"retry-after": retry_after} if retry_after else {}
    return anthropic.RateLimitError("rate limit", response=resp, body=None)


def _api_error(message: str):
    req = MagicMock()
    return anthropic.APIError(message, request=req, body=None)


@pytest.fixture(autouse=True)
def _reset_ledger():
    llm_gateway.reset_ledger()
    yield
    llm_gateway.reset_ledger()


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr(llm_gateway.time, "sleep", lambda *_a, **_kw: None)


# ---------------------------------------------------------------------------
# Extraction
# ---------------------------------------------------------------------------
def test_extracts_text_usage_searches_from_response():
    client = _mock_client(return_value=_mock_response(
        text="hi there",
        input_tokens=100,
        output_tokens=50,
        cache_create=20,
        cache_read=10,
        searches=2,
        stop_reason="end_turn",
        model="claude-sonnet-4-6",
    ))

    result = llm_gateway.call(
        client,
        model="claude-sonnet-4-6",
        messages=[{"role": "user", "content": "q"}],
    )

    assert result.text == "hi there"
    assert result.stop_reason == "end_turn"
    assert result.model == "claude-sonnet-4-6"
    assert result.usage.input_tokens == 100
    assert result.usage.output_tokens == 50
    assert result.usage.cache_creation_input_tokens == 20
    assert result.usage.cache_read_input_tokens == 10
    assert result.usage.search_count == 2


def test_concatenates_multiple_text_blocks():
    resp = _mock_response()
    resp.content = [_text_block("first"), _text_block("second")]
    client = _mock_client(return_value=resp)

    result = llm_gateway.call(
        client,
        model="claude-sonnet-4-6",
        messages=[{"role": "user", "content": "q"}],
    )
    assert result.text == "first\nsecond"


def test_raw_response_is_passed_through():
    resp = _mock_response()
    client = _mock_client(return_value=resp)

    result = llm_gateway.call(
        client,
        model="claude-sonnet-4-6",
        messages=[{"role": "user", "content": "q"}],
    )
    assert result.raw is resp


# ---------------------------------------------------------------------------
# Tool block helper
# ---------------------------------------------------------------------------
def test_web_search_tool_shape():
    tool = llm_gateway.web_search_tool(5)
    assert tool == {
        "type": "web_search_20250305",
        "name": "web_search",
        "max_uses": 5,
    }


# ---------------------------------------------------------------------------
# Retry behavior
# ---------------------------------------------------------------------------
def test_retries_rate_limit_then_succeeds():
    call_count = {"n": 0}

    def side_effect(**_kwargs):
        call_count["n"] += 1
        if call_count["n"] == 1:
            raise _rate_limit_error()
        return _mock_response(text="ok")

    client = _mock_client(side_effect=side_effect)

    result = llm_gateway.call(
        client,
        model="claude-sonnet-4-6",
        messages=[{"role": "user", "content": "q"}],
    )
    assert result.text == "ok"
    assert call_count["n"] == 2


def test_exhausts_rate_limit_retries_and_raises():
    client = _mock_client(side_effect=_rate_limit_error())

    with pytest.raises(anthropic.RateLimitError):
        llm_gateway.call(
            client,
            model="claude-sonnet-4-6",
            messages=[{"role": "user", "content": "q"}],
            max_retries=3,
        )
    assert client.messages.create.call_count == 3


def test_retries_api_error_then_succeeds():
    call_count = {"n": 0}

    def side_effect(**_kwargs):
        call_count["n"] += 1
        if call_count["n"] == 1:
            raise _api_error("transient overloaded")
        return _mock_response(text="ok")

    client = _mock_client(side_effect=side_effect)

    result = llm_gateway.call(
        client,
        model="claude-sonnet-4-6",
        messages=[{"role": "user", "content": "q"}],
    )
    assert result.text == "ok"
    assert call_count["n"] == 2


def test_credit_exhausted_not_retried():
    client = _mock_client(side_effect=_api_error("credit balance is too low"))

    with pytest.raises(llm_gateway.CreditExhaustedError):
        llm_gateway.call(
            client,
            model="claude-sonnet-4-6",
            messages=[{"role": "user", "content": "q"}],
            context_label="holding-x",
            max_retries=5,
        )
    # Should have been called only once — credit exhaustion does not retry
    assert client.messages.create.call_count == 1


# ---------------------------------------------------------------------------
# Kwargs forwarding
# ---------------------------------------------------------------------------
def test_system_and_tools_forwarded_when_provided():
    client = _mock_client(return_value=_mock_response())

    llm_gateway.call(
        client,
        model="claude-sonnet-4-6",
        system="sys prompt",
        tools=[llm_gateway.web_search_tool(3)],
        messages=[{"role": "user", "content": "q"}],
        max_tokens=1024,
    )

    kwargs = client.messages.create.call_args.kwargs
    assert kwargs["system"] == "sys prompt"
    assert kwargs["tools"] == [llm_gateway.web_search_tool(3)]
    assert kwargs["max_tokens"] == 1024
    assert kwargs["model"] == "claude-sonnet-4-6"


def test_system_and_tools_omitted_when_absent():
    client = _mock_client(return_value=_mock_response())

    llm_gateway.call(
        client,
        model="claude-sonnet-4-6",
        messages=[{"role": "user", "content": "q"}],
    )

    kwargs = client.messages.create.call_args.kwargs
    assert "system" not in kwargs
    assert "tools" not in kwargs


# ---------------------------------------------------------------------------
# Ledger
# ---------------------------------------------------------------------------
def test_ledger_accumulates_usage_across_calls():
    client = _mock_client(return_value=_mock_response(
        input_tokens=100, output_tokens=50, searches=1,
    ))

    llm_gateway.call(client, model="claude-sonnet-4-6",
                     messages=[{"role": "user", "content": "q1"}])
    llm_gateway.call(client, model="claude-sonnet-4-6",
                     messages=[{"role": "user", "content": "q2"}])

    snap = llm_gateway.get_ledger_snapshot()
    assert snap.calls == 2
    assert snap.input_tokens == 200
    assert snap.output_tokens == 100
    assert snap.search_count == 2
    assert snap.calls_by_model.get("claude-sonnet-4-6") == 2


def test_ledger_counts_retries():
    call_count = {"n": 0}

    def side_effect(**_kwargs):
        call_count["n"] += 1
        if call_count["n"] < 3:
            raise _rate_limit_error()
        return _mock_response()

    client = _mock_client(side_effect=side_effect)

    llm_gateway.call(
        client,
        model="claude-sonnet-4-6",
        messages=[{"role": "user", "content": "q"}],
    )

    snap = llm_gateway.get_ledger_snapshot()
    assert snap.calls == 1
    assert snap.retries == 2
    assert snap.rate_limit_retries == 2
