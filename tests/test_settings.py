from datetime import timedelta
from pathlib import Path

from pydantic import ValidationError
import pytest

from ecommerce.config.settings import Rate, RateLimitSettings, load_settings


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("LOGGER__LEVEL", "LOUD"),
        ("DATABASE__URL", "postgresql://u:p@localhost/db"),
        ("DATABASE__MIGRATION_URL", "postgresql://u:p@localhost/db"),
        ("CATALOG__MAX_CATEGORY_DEPTH", "0"),
        ("REDIS__URL", "http://localhost:6379"),
        ("AUTH__SECRET_KEY", "x" * 31),
        ("ORDERS__CURRENCY", "usd"),
        ("ORDERS__RESERVATION_TTL", "PT0S"),
        ("TELEMETRY__ENDPOINT", "localhost:4318"),
        ("TELEMETRY__TRACE_SAMPLE_RATIO", "1.5"),
        ("TELEMETRY__TRACE_SAMPLE_RATIO", "-0.1"),
    ],
)
def test_invalid_env_exits_with_variable_name(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    monkeypatch.setenv(name, value)

    with pytest.raises(SystemExit, match=name):
        load_settings()


def test_missing_database_url_exits_with_variable_name(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("DATABASE__URL")
    monkeypatch.chdir(tmp_path)

    with pytest.raises(SystemExit, match="DATABASE__URL: Field required"):
        load_settings()


def test_missing_auth_secret_exits_with_variable_name(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("AUTH__SECRET_KEY")
    monkeypatch.chdir(tmp_path)

    with pytest.raises(SystemExit, match="AUTH__SECRET_KEY: Field required"):
        load_settings()


@pytest.mark.parametrize(
    ("value", "rate"),
    [
        ("5/minute", Rate(5, 60)),
        ("3/hour", Rate(3, 3600)),
        ("1/second", Rate(1, 1)),
        ("2/day", Rate(2, 86400)),
    ],
)
def test_rate_parses_from_string(value: str, rate: Rate) -> None:
    assert RateLimitSettings.model_validate({"login": value}).login == rate


@pytest.mark.parametrize("value", ["0/minute", "5/week", "five/minute", "5", "-1/hour"])
def test_rate_rejects_invalid_string(value: str) -> None:
    with pytest.raises(ValidationError):
        RateLimitSettings.model_validate({"login": value})


def test_rate_limit_defaults() -> None:
    rate_limit = RateLimitSettings()

    assert rate_limit.enabled is True
    assert rate_limit.default == Rate(100, 60)
    assert rate_limit.login == Rate(5, 60)
    assert rate_limit.registration == Rate(3, 3600)


def test_rate_limit_reads_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RATE_LIMIT__LOGIN", "10/minute")

    assert load_settings().rate_limit.login == Rate(10, 60)


def test_telemetry_is_off_by_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("TELEMETRY__ENDPOINT", raising=False)
    monkeypatch.chdir(tmp_path)
    telemetry = load_settings().telemetry

    assert telemetry.endpoint is None
    assert telemetry.enabled is False


def test_telemetry_endpoint_reads_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TELEMETRY__ENDPOINT", "http://localhost:4318")
    telemetry = load_settings().telemetry

    assert str(telemetry.endpoint) == "http://localhost:4318/"
    assert telemetry.enabled is True


def test_empty_telemetry_endpoint_means_off(monkeypatch: pytest.MonkeyPatch) -> None:
    # A compose file passing `TELEMETRY__ENDPOINT=${OTLP:-}` sets it empty.
    monkeypatch.setenv("TELEMETRY__ENDPOINT", "")

    assert load_settings().telemetry.endpoint is None


def test_traces_are_all_kept_by_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("TELEMETRY__TRACE_SAMPLE_RATIO", raising=False)
    monkeypatch.chdir(tmp_path)

    assert load_settings().telemetry.trace_sample_ratio == 1.0


@pytest.mark.parametrize(("value", "ratio"), [("0", 0.0), ("0.25", 0.25), ("1", 1.0)])
def test_trace_sample_ratio_reads_env(
    monkeypatch: pytest.MonkeyPatch, value: str, ratio: float
) -> None:
    monkeypatch.setenv("TELEMETRY__TRACE_SAMPLE_RATIO", value)

    assert load_settings().telemetry.trace_sample_ratio == ratio


def test_auth_defaults(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    auth = load_settings().auth

    assert auth.access_ttl == timedelta(minutes=15)
    assert auth.refresh_ttl == timedelta(days=30)
    assert auth.cookie_secure is True
