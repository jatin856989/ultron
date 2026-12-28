"""An Ultron with a cloud brain starts without internet (at sign-in, before Wi-Fi)."""

import importlib

import pytest

from ultron.core.config import load_config
from ultron.core.registry import EngineRegistry

pytest.importorskip("fastapi")
# `ultron.cli.serve` is the command; the module of the same name is behind it.
serve = importlib.import_module("ultron.cli.serve")


@pytest.fixture(autouse=True)
def engines():
    """The engines this needs, registered (the shared conftest clears them)."""
    from ultron.engine.nim import NIMEngine
    from ultron.engine.ollama import OllamaEngine

    for name, engine in (("nim", NIMEngine), ("ollama", OllamaEngine)):
        if not EngineRegistry.contains(name):
            EngineRegistry.register_value(name, engine)


@pytest.mark.parametrize(
    ("provider", "engine"),
    [("nvidia", "nim"), ("custom", "ollama"), ("gemini", "ollama")],
)
def test_a_chosen_provider_is_enough_to_start(monkeypatch, provider, engine):
    monkeypatch.setenv("ULTRON_PROVIDER", provider)
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-test")
    key, made = serve._brain_engine(load_config())
    assert key == engine and made is not None


@pytest.mark.parametrize("provider", ["", "nonsense"])
def test_without_a_provider_it_still_says_what_is_missing(monkeypatch, provider):
    monkeypatch.setenv("ULTRON_PROVIDER", provider)
    assert serve._brain_engine(load_config()) is None
    assert serve._brain_model() == ""


def test_the_brains_model_is_used_when_none_can_be_listed(monkeypatch):
    monkeypatch.setenv("ULTRON_PROVIDER", "nvidia")
    monkeypatch.delenv("ULTRON_BRAIN_MODEL", raising=False)
    assert serve._brain_model().startswith("nvidia/")
    monkeypatch.setenv("ULTRON_BRAIN_MODEL", "my/model")
    assert serve._brain_model() == "my/model"
