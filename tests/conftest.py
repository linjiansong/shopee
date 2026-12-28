from importlib.util import find_spec

import pytest


@pytest.fixture(autouse=True)
def offline_openai_config(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "offline")
    monkeypatch.setenv("OPENAI_API_MODE", "responses")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://gateway.example.test/v1")
    monkeypatch.delenv("OPENAI_PROXY", raising=False)


@pytest.fixture
def anyio_backend():
    # Match Uvicorn's default event loop on platforms with uvloop installed.
    return "asyncio", {"use_uvloop": find_spec("uvloop") is not None}
