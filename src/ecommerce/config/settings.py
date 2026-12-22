from datetime import timedelta
from typing import Annotated, Literal, NamedTuple

from pydantic import (
    BaseModel,
    BeforeValidator,
    Field,
    HttpUrl,
    PostgresDsn,
    RedisDsn,
    SecretStr,
    UrlConstraints,
    ValidationError,
)
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class AppSettings(BaseModel):
    name: str = "fastapi-ecommerce-api"


class LoggerSettings(BaseModel):
    level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    debug: bool = False


def _empty_is_none(value: object) -> object:
    return None if value == "" else value


class TelemetrySettings(BaseModel):
    # OTLP/HTTP base URL of the collector; unset or empty turns trace and log export off.
    endpoint: Annotated[HttpUrl | None, BeforeValidator(_empty_is_none)] = None
    # Share of new traces kept (1.0 all, 0.0 none); a parent's decision always wins.
    trace_sample_ratio: float = Field(1.0, ge=0.0, le=1.0)

    @property
    def enabled(self) -> bool:
        return self.endpoint is not None


AsyncpgDsn = Annotated[
    PostgresDsn, UrlConstraints(allowed_schemes=["postgresql+asyncpg"])
]


class DatabaseSettings(BaseModel):
    url: AsyncpgDsn
    # Migrations connect here when set, so they can bypass a pooler in front of `url`.
    # Unset, they use `url`.
    migration_url: Annotated[AsyncpgDsn | None, BeforeValidator(_empty_is_none)] = None
    # Per process, and the defaults are SQLAlchemy's own. The sum over every API, worker
    # and scheduler process must stay below the server's max_connections, or below
    # PgBouncer's max_client_conn when one sits in front.
    pool_size: int = Field(5, ge=1)
    max_overflow: int = Field(10, ge=0)
    pool_timeout: float = Field(30, gt=0)  # seconds to wait for a free connection


class RedisSettings(BaseModel):
    url: RedisDsn


class AuthSettings(BaseModel):
    secret_key: SecretStr = Field(min_length=32)
    access_ttl: timedelta = timedelta(minutes=15)
    refresh_ttl: timedelta = timedelta(days=30)
    cookie_secure: bool = True


class CatalogSettings(BaseModel):
    max_category_depth: int = Field(5, ge=1)
    # Seconds a client may reuse a brand or category read; a write shows up after this.
    cache_max_age: int = Field(60, ge=0)


class OrderSettings(BaseModel):
    currency: str = Field("USD", pattern="^[A-Z]{3}$")
    reservation_ttl: timedelta = Field(timedelta(minutes=15), gt=timedelta(0))


class Rate(NamedTuple):
    limit: int
    window: int  # seconds


_UNITS = {"second": 1, "minute": 60, "hour": 3600, "day": 86400}


def _parse_rate(value: object) -> object:
    if not isinstance(value, str):
        return value
    count, _, unit = value.partition("/")
    if not count.isdecimal() or int(count) < 1 or unit not in _UNITS:
        raise ValueError(f"expected '<N>/<{'|'.join(_UNITS)}>', N >= 1, got {value!r}")
    return Rate(int(count), _UNITS[unit])


# NoDecode: a tuple type makes pydantic-settings JSON-decode the env string first.
RateSetting = Annotated[Rate, NoDecode, BeforeValidator(_parse_rate)]


class RateLimitSettings(BaseModel):
    enabled: bool = True
    default: RateSetting = Rate(100, 60)
    login: RateSetting = Rate(5, 60)
    registration: RateSetting = Rate(3, 3600)
    demo_accounts: RateSetting = Rate(10, 3600)


class HttpSettings(BaseModel):
    # Bytes; the largest legitimate body is a batch of 100 variants, far below this.
    max_body_size: int = Field(1024 * 1024, ge=1)
    # Accepted Host header values (port ignored); "*" accepts any. As an env var it is
    # JSON: HTTP__ALLOWED_HOSTS='["api.example.com", "localhost"]'.
    allowed_hosts: list[str] = ["*"]


class DemoSettings(BaseModel):
    # Public demo only: anyone can get an admin account, and ALL data is wiped hourly.
    enabled: bool = False
    reset_minute: int = Field(10, ge=0, le=59)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_nested_delimiter="__", extra="ignore"
    )

    app: AppSettings = AppSettings()
    logger: LoggerSettings = LoggerSettings()
    telemetry: TelemetrySettings = TelemetrySettings()
    catalog: CatalogSettings = CatalogSettings()
    orders: OrderSettings = OrderSettings()
    rate_limit: RateLimitSettings = RateLimitSettings()
    http: HttpSettings = HttpSettings()
    demo: DemoSettings = DemoSettings()
    # Validating an empty default reports DATABASE__URL instead of DATABASE.
    database: DatabaseSettings = Field(default_factory=dict, validate_default=True)
    redis: RedisSettings = Field(default_factory=dict, validate_default=True)
    auth: AuthSettings = Field(default_factory=dict, validate_default=True)


def load_settings() -> Settings:
    try:
        return Settings()
    except ValidationError as e:
        lines = [
            f"  {'__'.join(map(str, err['loc'])).upper()}: {err['msg']}"
            for err in e.errors()
        ]
        raise SystemExit("Invalid configuration:\n" + "\n".join(lines)) from None


settings = load_settings()
