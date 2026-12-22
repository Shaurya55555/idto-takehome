import contextlib
import importlib
import os
import sys

import httpx
import pytest
from fastapi.testclient import TestClient

sys.dont_write_bytecode = True

from provider import mock_provider

# Run the same service tests against the original code to prove the regression tests bite:
#   SERVICE_IMPL=service.app_original pytest tests/test_service_regressions.py
service_app = importlib.import_module(os.environ.get("SERVICE_IMPL", "service.app"))


def _fresh_wrapper():
    """Import the wrapper once and reset its state per test. Reloading the module for every test (as the starter
    fixture does) costs about a second each; all wrapper state is either the ledger (cleared here) or scoped to the
    provider client object (so a new client per test starts clean)."""
    wrapper_app = importlib.import_module("wrapper.app")
    wrapper_app._charges.clear()
    return wrapper_app


@pytest.fixture(autouse=True)
def no_real_sleep(monkeypatch):
    """Retry backoff must not slow the suite. Tests that assert on backoff install their own sleep."""
    from common import registry
    monkeypatch.setattr(registry, "sleep", lambda _s: None)


@pytest.fixture
def provider():
    mock_provider.reset_state()
    with TestClient(mock_provider.app, base_url="http://provider") as client:
        yield client


@pytest.fixture
def service(provider, monkeypatch):
    monkeypatch.setattr(service_app, "http", provider)
    monkeypatch.setattr(service_app, "PROVIDER_URL", "http://provider")
    service_app.LEDGER.clear()
    # State added by the fix (submission-id cache, circuit breaker) is scoped to the upstream client,
    # so patching `http` above already gives every test a clean slate. Reset explicitly anyway.
    getattr(service_app, "reset_state", lambda: None)()
    with TestClient(service_app.app, raise_server_exceptions=False) as client:   # one event loop per test, not per request
        yield client


@pytest.fixture
def service_with_handler(monkeypatch):
    """Service wired to a scripted provider: handler(httpx.Request) -> httpx.Response (or raises)."""
    stack = contextlib.ExitStack()

    def build(handler):
        client = httpx.Client(transport=httpx.MockTransport(handler))
        monkeypatch.setattr(service_app, "http", client)
        monkeypatch.setattr(service_app, "PROVIDER_URL", "http://provider")
        service_app.LEDGER.clear()
        getattr(service_app, "reset_state", lambda: None)()
        return stack.enter_context(TestClient(service_app.app, raise_server_exceptions=False))
    with stack:
        yield build


@pytest.fixture
def wrapper(provider, monkeypatch):
    wrapper_app = _fresh_wrapper()
    monkeypatch.setattr(wrapper_app, "http", provider)
    monkeypatch.setattr(wrapper_app, "PROVIDER_URL", "http://provider")
    with TestClient(wrapper_app.app, raise_server_exceptions=False) as client:
        yield client


@pytest.fixture
def wrapper_with_handler(monkeypatch):
    """Wrapper wired to a scripted provider, for timeouts, retries and the circuit breaker."""
    stack = contextlib.ExitStack()

    def build(handler):
        wrapper_app = _fresh_wrapper()
        client = httpx.Client(transport=httpx.MockTransport(handler))
        monkeypatch.setattr(wrapper_app, "http", client)
        monkeypatch.setattr(wrapper_app, "PROVIDER_URL", "http://provider")
        return stack.enter_context(TestClient(wrapper_app.app, raise_server_exceptions=False)), wrapper_app
    with stack:
        yield build
