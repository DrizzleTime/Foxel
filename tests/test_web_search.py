import asyncio
import os
from typing import Any, Dict, List, Optional
import pytest

from domain.permission.execution import ExecutionError
from domain.agent.tools import web_search as ws


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def config(monkeypatch):
    store: Dict[str, Any] = {
        ws.SEARCH_ENABLED_KEY: "1",
        ws.SEARCH_PROVIDER_KEY: "parallel",
        ws.KEENABLE_KEYLESS_KEY: "0",
    }
    monkeypatch.delenv(ws.KEENABLE_API_KEY_NAME, raising=False)

    async def fake_get(key: str, default: Optional[Any] = None) -> Any:
        if key in store:
            return store[key]
        return os.environ.get(key, default)

    monkeypatch.setattr(ws.ConfigService, "get", staticmethod(fake_get))
    return store


def test_default_backend_is_parallel(config):
    assert run(ws.resolve_search_backend()) == "parallel"


def test_keenable_selected_with_key_uses_keyed(config):
    config[ws.SEARCH_PROVIDER_KEY] = "keenable"
    config[ws.KEENABLE_API_KEY_NAME] = "k-test"
    assert run(ws.resolve_search_backend()) == "keenable"


def test_keenable_selected_keyless_option_without_key(config):
    config[ws.SEARCH_PROVIDER_KEY] = "keenable"
    config[ws.KEENABLE_KEYLESS_KEY] = "1"
    assert run(ws.resolve_search_backend()) == "keenable_keyless"


def test_keenable_selected_without_key_or_keyless_fails(config):
    config[ws.SEARCH_PROVIDER_KEY] = "keenable"
    with pytest.raises(ExecutionError) as exc:
        run(ws.resolve_search_backend())
    assert exc.value.code == "search_failed"


def test_env_key_selects_keenable_when_provider_stays_default(config, monkeypatch):
    monkeypatch.setenv(ws.KEENABLE_API_KEY_NAME, "k-env")
    assert run(ws.resolve_search_backend()) == "keenable"


def test_keyless_option_does_not_switch_default_parallel(config):
    config[ws.KEENABLE_KEYLESS_KEY] = "1"
    assert run(ws.resolve_search_backend()) == "parallel"


def test_disabled_search_is_unsupported(config):
    config[ws.SEARCH_ENABLED_KEY] = "0"
    with pytest.raises(ExecutionError) as exc:
        run(ws._web_search({"query": ["foxel release"]}))
    assert exc.value.code == "unsupported_capability"


class _FakeResponse:
    def __init__(self, payload: Any, status_code: int = 200):
        self._payload = payload
        self.status_code = status_code

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


class _FakeAsyncClient:
    def __init__(self, response, recorder: List[Dict[str, Any]]):
        self._response = response
        self._recorder = recorder

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return None

    async def post(self, url, headers=None, json=None):
        self._recorder.append({"url": url, "headers": dict(headers or {}), "json": json})
        return self._response if not callable(self._response) else self._response(url, headers, json)


def test_keyed_keenable_posts_to_search_api(config, monkeypatch):
    config[ws.SEARCH_PROVIDER_KEY] = "keenable"
    config[ws.KEENABLE_API_KEY_NAME] = "k-test"
    calls: List[Dict[str, Any]] = []
    payload = {
        "results": [
            {
                "title": "Foxel",
                "url": "https://example.com/foxel",
                "snippet": "A private cloud.",
                "published_at": "2026-11-29",
            }
        ]
    }
    monkeypatch.setattr(
        ws.httpx,
        "AsyncClient",
        lambda **kwargs: _FakeAsyncClient(_FakeResponse(payload), calls),
    )

    result = run(ws._web_search({"query": ["foxel private cloud"], "objective": "Find the project page", "count": 5}))

    assert calls and calls[0]["url"] == ws.KEENABLE_SEARCH_URL
    assert calls[0]["headers"]["X-API-Key"] == "k-test"
    assert calls[0]["headers"]["X-Keenable-Title"] == "Foxel"
    assert calls[0]["json"]["query"] == "foxel private cloud"
    assert calls[0]["json"]["max_results"] == 5
    assert calls[0]["json"]["objective"] == "Find the project page"
    assert result["ok"] is True
    assert result["data"]["results"][0]["url"] == "https://example.com/foxel"
    assert result["data"]["results"][0]["excerpts"] == ["A private cloud."]
    assert result["data"]["results"][0]["publish_date"] == "2026-11-29"
    assert "https://example.com/foxel" in result["view"]["text"]
    assert not any("search.parallel.ai" in c["url"] for c in calls)


def test_keyless_keenable_posts_to_public_endpoint_without_api_key(config, monkeypatch):
    config[ws.SEARCH_PROVIDER_KEY] = "keenable"
    config[ws.KEENABLE_KEYLESS_KEY] = "1"
    calls: List[Dict[str, Any]] = []
    payload = {"results": [{"title": "Docs", "url": "https://docs.keenable.ai", "snippet": "API reference."}]}
    monkeypatch.setattr(
        ws.httpx,
        "AsyncClient",
        lambda **kwargs: _FakeAsyncClient(_FakeResponse(payload), calls),
    )

    result = run(ws._web_search({"query": ["keenable search api"]}))

    assert calls[0]["url"] == ws.KEENABLE_SEARCH_PUBLIC_URL
    assert "X-API-Key" not in calls[0]["headers"]
    assert "Authorization" not in calls[0]["headers"]
    assert calls[0]["headers"]["X-Keenable-Title"] == "Foxel"
    assert result["data"]["results"][0]["title"] == "Docs"


def test_keenable_http_error_maps_to_search_failed(config, monkeypatch):
    config[ws.SEARCH_PROVIDER_KEY] = "keenable"
    config[ws.KEENABLE_API_KEY_NAME] = "k-test"
    calls: List[Dict[str, Any]] = []
    monkeypatch.setattr(
        ws.httpx,
        "AsyncClient",
        lambda **kwargs: _FakeAsyncClient(_FakeResponse({}, status_code=429), calls),
    )
    with pytest.raises(ExecutionError) as exc:
        run(ws._web_search({"query": ["foxel"]}))
    assert exc.value.code == "search_failed"


def test_keenable_merges_multiple_queries_and_dedupes(config, monkeypatch):
    config[ws.SEARCH_PROVIDER_KEY] = "keenable"
    config[ws.KEENABLE_API_KEY_NAME] = "k-test"
    calls: List[Dict[str, Any]] = []

    def respond(url, headers, json):
        query = json["query"]
        shared = {"title": "Shared", "url": "https://example.com/shared", "snippet": "dup"}
        if query == "first":
            return _FakeResponse({"results": [shared, {"title": "A", "url": "https://example.com/a", "snippet": "a"}]})
        return _FakeResponse({"results": [shared, {"title": "B", "url": "https://example.com/b", "snippet": "b"}]})

    monkeypatch.setattr(
        ws.httpx,
        "AsyncClient",
        lambda **kwargs: _FakeAsyncClient(respond, calls),
    )

    result = run(ws._web_search({"query": ["first", "second"], "count": 10}))
    urls = [item["url"] for item in result["data"]["results"]]
    assert urls == ["https://example.com/shared", "https://example.com/a", "https://example.com/b"]
    assert len(calls) == 2


def test_default_search_still_calls_parallel(config, monkeypatch):
    calls: List[str] = []

    class FakeSession:
        session_id = "session-test"

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def call_tool(self, name, arguments):
            calls.append(name)
            assert arguments["search_queries"] == ["opentofu release"]
            return {
                "structuredContent": {
                    "results": [
                        {
                            "url": "https://example.com/opentofu",
                            "title": "OpenTofu",
                            "publish_date": "2026-11-01",
                            "excerpts": ["Release notes"],
                        }
                    ]
                }
            }

    monkeypatch.setattr(ws, "_SearchSession", FakeSession)
    result = run(ws._web_search({"query": ["opentofu release"], "count": 5}))
    assert calls == ["web_search"]
    assert result["data"]["results"][0]["url"] == "https://example.com/opentofu"
    assert result["data"]["session_id"] == "session-test"
