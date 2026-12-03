import pytest

import agentreplay
from agentreplay import _state
from agentreplay.config import DEFAULT_ENDPOINT
from agentreplay.exceptions import ConfigurationError
from agentreplay.exporter import DEFAULT_FLUSH_INTERVAL, DEFAULT_MAX_BATCH_SIZE

ENV_VARS = (
    "AGENTREPLAY_API_KEY",
    "AGENTREPLAY_PROJECT_ID",
    "AGENTREPLAY_ENDPOINT",
    "AGENTREPLAY_ENVIRONMENT",
    "AGENTREPLAY_AGENT_VERSION",
    "AGENTREPLAY_FRAMEWORK",
)


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    _state.reset()
    for var in ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    yield
    _state.reset()


def test_init_with_explicit_args():
    config = agentreplay.init(api_key="key123", project_id="proj1")

    assert config.api_key == "key123"
    assert config.project_id == "proj1"
    assert config.endpoint == DEFAULT_ENDPOINT
    assert config.environment == "development"
    assert config.enabled is True
    assert agentreplay.is_initialized() is True
    assert agentreplay.get_config() is config


def test_init_reads_env_vars(monkeypatch):
    monkeypatch.setenv("AGENTREPLAY_API_KEY", "env-key")
    monkeypatch.setenv("AGENTREPLAY_PROJECT_ID", "env-proj")
    monkeypatch.setenv("AGENTREPLAY_ENDPOINT", "https://custom.example.com")
    monkeypatch.setenv("AGENTREPLAY_ENVIRONMENT", "production")

    config = agentreplay.init()

    assert config.api_key == "env-key"
    assert config.project_id == "env-proj"
    assert config.endpoint == "https://custom.example.com"
    assert config.environment == "production"


def test_explicit_args_override_env(monkeypatch):
    monkeypatch.setenv("AGENTREPLAY_API_KEY", "env-key")
    monkeypatch.setenv("AGENTREPLAY_PROJECT_ID", "env-proj")

    config = agentreplay.init(api_key="explicit-key", project_id="proj1")

    assert config.api_key == "explicit-key"
    assert config.project_id == "proj1"


def test_missing_credentials_raises():
    with pytest.raises(ConfigurationError):
        agentreplay.init()


def test_disabled_mode_skips_validation():
    config = agentreplay.init(enabled=False)

    assert config.enabled is False
    assert config.api_key is None
    assert agentreplay.is_initialized() is True


def test_get_config_before_init_raises():
    with pytest.raises(ConfigurationError):
        agentreplay.get_config()


def test_is_initialized_before_init_is_false():
    assert agentreplay.is_initialized() is False


def test_redact_callback_stored():
    def redact_fn(payload):
        return payload

    config = agentreplay.init(api_key="k", project_id="p", redact=redact_fn)

    assert config.redact is redact_fn


def test_reinit_replaces_global_config():
    agentreplay.init(api_key="key1", project_id="proj1")
    config2 = agentreplay.init(api_key="key2", project_id="proj2")

    assert agentreplay.get_config() is config2
    assert agentreplay.get_config().api_key == "key2"


def test_init_with_explicit_agent_version_and_framework(monkeypatch):
    # Explicit args win even if git detection would return something else.
    monkeypatch.setattr(agentreplay, "_detect_git_sha", lambda: "deadbeef")

    config = agentreplay.init(
        api_key="key", project_id="proj", agent_version="v1.2.3", framework="langgraph"
    )

    assert config.agent_version == "v1.2.3"
    assert config.framework == "langgraph"


def test_init_reads_agent_version_and_framework_env_vars(monkeypatch):
    monkeypatch.setattr(agentreplay, "_detect_git_sha", lambda: "deadbeef")
    monkeypatch.setenv("AGENTREPLAY_AGENT_VERSION", "env-version")
    monkeypatch.setenv("AGENTREPLAY_FRAMEWORK", "crewai")

    config = agentreplay.init(api_key="key", project_id="proj")

    assert config.agent_version == "env-version"
    assert config.framework == "crewai"


def test_agent_version_defaults_to_git_sha_when_unset(monkeypatch):
    monkeypatch.setattr(agentreplay, "_detect_git_sha", lambda: "abc1234")

    config = agentreplay.init(api_key="key", project_id="proj")

    assert config.agent_version == "abc1234"


def test_agent_version_none_when_git_sha_unavailable(monkeypatch):
    monkeypatch.setattr(agentreplay, "_detect_git_sha", lambda: None)

    config = agentreplay.init(api_key="key", project_id="proj")

    assert config.agent_version is None
    assert config.framework is None


def test_detect_git_sha_returns_none_on_subprocess_error(monkeypatch):
    import subprocess

    def _raise(*args, **kwargs):
        raise FileNotFoundError("git not found")

    monkeypatch.setattr(subprocess, "run", _raise)

    assert agentreplay._detect_git_sha() is None


def test_detect_git_sha_returns_none_on_nonzero_exit(monkeypatch):
    import subprocess

    class _Result:
        returncode = 128
        stdout = ""

    monkeypatch.setattr(subprocess, "run", lambda *a, **k: _Result())

    assert agentreplay._detect_git_sha() is None


def test_detect_git_sha_returns_stripped_stdout(monkeypatch):
    import subprocess

    class _Result:
        returncode = 0
        stdout = "abc1234\n"

    monkeypatch.setattr(subprocess, "run", lambda *a, **k: _Result())

    assert agentreplay._detect_git_sha() == "abc1234"


def test_init_does_not_require_project_id(monkeypatch):
    monkeypatch.delenv("AGENTREPLAY_PROJECT_ID", raising=False)
    config = agentreplay.init(api_key="key-only")
    assert config.api_key == "key-only"
    assert config.project_id is None


class _FakeExporter:
    """Stand-in for BackgroundExporter (records start/shutdown calls, starts no thread)."""

    def __init__(self, config, flush_interval, max_batch_size):
        self.config = config
        self.flush_interval = flush_interval
        self.max_batch_size = max_batch_size
        self.start_calls = 0
        self.shutdown_calls = 0

    def start(self):
        self.start_calls += 1

    def shutdown(self):
        self.shutdown_calls += 1


@pytest.fixture
def fake_exporters(monkeypatch):
    """Make init() build _FakeExporters; returns every one it builds, in order."""
    built = []

    def _build(*args, **kwargs):
        exporter = _FakeExporter(*args, **kwargs)
        built.append(exporter)
        return exporter

    monkeypatch.setattr(agentreplay, "BackgroundExporter", _build)
    return built


@pytest.mark.parametrize(
    "settings, expected",
    [
        pytest.param({}, (DEFAULT_FLUSH_INTERVAL, DEFAULT_MAX_BATCH_SIZE), id="defaults"),
        pytest.param({"flush_interval": 0.25, "max_batch_size": 1}, (0.25, 1), id="custom"),
        pytest.param({"flush_interval": 60, "max_batch_size": 500}, (60, 500), id="int-interval"),
    ],
)
def test_init_accepts_valid_exporter_settings(fake_exporters, settings, expected):
    agentreplay.init(api_key="key", **settings)

    (exporter,) = fake_exporters
    assert (exporter.flush_interval, exporter.max_batch_size) == expected
    assert exporter.start_calls == 1
    assert _state.get_exporter() is exporter


@pytest.mark.parametrize(
    "setting, value",
    [
        ("flush_interval", 0),
        ("flush_interval", -0.5),
        ("flush_interval", float("nan")),
        ("flush_interval", float("inf")),
        ("flush_interval", float("-inf")),
        ("flush_interval", "5"),
        ("flush_interval", True),
        ("max_batch_size", 0),
        ("max_batch_size", -1),
        ("max_batch_size", 1.5),
        ("max_batch_size", "100"),
        ("max_batch_size", True),
    ],
)
def test_reinit_with_invalid_setting_keeps_previous_exporter(fake_exporters, setting, value):
    config = agentreplay.init(api_key="key1")
    run_id = agentreplay.get_run_id()
    (exporter,) = fake_exporters

    with pytest.raises(ConfigurationError, match=setting):
        agentreplay.init(api_key="key2", **{setting: value})

    assert agentreplay.get_config() is config
    assert agentreplay.get_run_id() == run_id
    assert _state.get_exporter() is exporter
    assert exporter.shutdown_calls == 0
    assert fake_exporters == [exporter]
