import pytest

from pulse_agent.config import ConfigError, load_config


def test_load_valid_config(tmp_path):
    config_file = tmp_path / "config.yaml"
    config_file.write_text(
        "endpoint: https://example.com\n"
        "api_key: secret\n"
        "interval_seconds: 30\n"
        "environment: prod\n"
        "tags:\n"
        "  team: platform\n"
    )

    config = load_config(config_file)

    assert config.endpoint == "https://example.com"
    assert config.api_key == "secret"
    assert config.interval_seconds == 30.0
    assert config.environment == "prod"
    assert config.tags == {"team": "platform"}
    assert config.hostname


def test_missing_required_fields_raises(tmp_path):
    config_file = tmp_path / "config.yaml"
    config_file.write_text("interval_seconds: 5\n")

    with pytest.raises(ConfigError):
        load_config(config_file)


def test_missing_file_raises(tmp_path):
    with pytest.raises(ConfigError):
        load_config(tmp_path / "does_not_exist.yaml")


def test_non_mapping_config_raises(tmp_path):
    config_file = tmp_path / "config.yaml"
    config_file.write_text("- just\n- a\n- list\n")

    with pytest.raises(ConfigError):
        load_config(config_file)


@pytest.mark.parametrize("endpoint", ["ingest.example.com/metrics", "ftp://example.com", "localhost:8000"])
def test_endpoint_must_be_an_http_url(tmp_path, endpoint):
    config_file = tmp_path / "config.yaml"
    config_file.write_text(f"endpoint: {endpoint}\napi_key: secret\n")

    with pytest.raises(ConfigError, match="http"):
        load_config(config_file)


def test_request_timeout_is_configurable_and_must_be_positive(tmp_path):
    config_file = tmp_path / "config.yaml"
    config_file.write_text("endpoint: https://e.com\napi_key: k\nrequest_timeout_seconds: 3\n")
    assert load_config(config_file).request_timeout_seconds == 3.0

    config_file.write_text("endpoint: https://e.com\napi_key: k\nrequest_timeout_seconds: 0\n")
    with pytest.raises(ConfigError):
        load_config(config_file)


def test_buffer_max_batches_is_configurable_and_must_be_at_least_one(tmp_path):
    config_file = tmp_path / "config.yaml"
    config_file.write_text("endpoint: https://e.com\napi_key: k\nbuffer_max_batches: 360\n")
    assert load_config(config_file).buffer_max_batches == 360

    config_file.write_text("endpoint: https://e.com\napi_key: k\nbuffer_max_batches: 0\n")
    with pytest.raises(ConfigError, match="buffer_max_batches"):
        load_config(config_file)


def test_defaults_are_applied(tmp_path):
    config_file = tmp_path / "config.yaml"
    config_file.write_text("endpoint: https://example.com\napi_key: secret\n")

    config = load_config(config_file)

    assert config.interval_seconds == 10.0
    assert config.environment is None
    assert config.tags == {}
    assert config.buffer_max_batches == 100


def test_environment_is_coerced_to_a_string(tmp_path):
    config_file = tmp_path / "config.yaml"
    config_file.write_text("endpoint: https://e.com\napi_key: k\nenvironment: 7\n")

    assert load_config(config_file).environment == "7"


def test_tags_cannot_include_host(tmp_path):
    config_file = tmp_path / "config.yaml"
    config_file.write_text("endpoint: https://e.com\napi_key: k\ntags:\n  host: spoofed\n")

    with pytest.raises(ConfigError, match="host"):
        load_config(config_file)


def test_tags_cannot_include_environment(tmp_path):
    config_file = tmp_path / "config.yaml"
    config_file.write_text("endpoint: https://e.com\napi_key: k\ntags:\n  environment: prod\n")

    with pytest.raises(ConfigError, match="environment"):
        load_config(config_file)


def test_tags_must_be_a_mapping(tmp_path):
    config_file = tmp_path / "config.yaml"
    config_file.write_text("endpoint: https://e.com\napi_key: k\ntags:\n  - not\n  - a\n  - mapping\n")

    with pytest.raises(ConfigError, match="tags"):
        load_config(config_file)


def test_tags_reject_an_empty_key(tmp_path):
    config_file = tmp_path / "config.yaml"
    config_file.write_text('endpoint: https://e.com\napi_key: k\ntags:\n  "": value\n')

    with pytest.raises(ConfigError, match="empty"):
        load_config(config_file)


def test_tags_values_are_coerced_to_strings(tmp_path):
    config_file = tmp_path / "config.yaml"
    config_file.write_text("endpoint: https://e.com\napi_key: k\ntags:\n  replicas: 3\n")

    assert load_config(config_file).tags == {"replicas": "3"}


def _config_with(tmp_path, extra: str):
    config_file = tmp_path / "config.yaml"
    config_file.write_text("endpoint: https://example.com\napi_key: secret\n" + extra)
    return load_config(config_file)


def test_sensitive_ports_default_when_omitted_or_null(tmp_path):
    from pulse_agent.collectors.ports import DEFAULT_SENSITIVE_PORTS

    assert _config_with(tmp_path, "").sensitive_ports == DEFAULT_SENSITIVE_PORTS
    assert _config_with(tmp_path, "sensitive_ports: null\n").sensitive_ports == DEFAULT_SENSITIVE_PORTS


def test_sensitive_ports_are_deduplicated_and_sorted(tmp_path):
    assert _config_with(tmp_path, "sensitive_ports: [5432, 22, 22]\n").sensitive_ports == (22, 5432)


def test_empty_sensitive_ports_turns_flagging_off(tmp_path):
    assert _config_with(tmp_path, "sensitive_ports: []\n").sensitive_ports == ()


@pytest.mark.parametrize("value", ["22", "[0]", "[70000]", "['ssh']", "[true]"])
def test_invalid_sensitive_ports_raise(tmp_path, value):
    with pytest.raises(ConfigError):
        _config_with(tmp_path, f"sensitive_ports: {value}\n")
