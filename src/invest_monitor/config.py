from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ReportMode = Literal["off", "main", "evening", "both", "fixed"]
REPORT_TIME_PATTERN = r"^([01]\d|2[0-3]):[0-5]\d$"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_ignore_empty=True, hide_input_in_errors=True, extra="ignore"
    )

    telegram_bot_token: SecretStr
    tinvest_token: SecretStr
    gemini_api_key: SecretStr | None = None
    gemini_model: str = Field(default="gemini-2.5-flash-lite", pattern=r"^gemini-[a-zA-Z0-9._-]+$")
    tinvest_ca_file: Path | None = None
    onboarding_public_url: str | None = None
    onboarding_port: int = Field(default=8765, ge=1024, le=65535)
    onboarding_key: SecretStr | None = None
    allowed_telegram_user_ids: set[int] = Field(min_length=1)
    guest_telegram_user_id: int | None = Field(default=None, gt=0, lt=2**52)
    guest_tinvest_token: SecretStr | None = None
    default_account_ids: set[str] = Field(default_factory=set)
    database_path: Path = Path("data/invest_monitor.db")
    app_timezone: str = "Europe/Moscow"
    sync_interval_seconds: int = Field(default=900, ge=60)
    operation_overlap_days: int = Field(default=14, ge=1)
    report_mode: ReportMode = "off"
    report_exchange: str = ""
    report_delay_minutes: int = Field(default=20, ge=0, le=180)
    report_local_time: str = Field(default="23:55", pattern=REPORT_TIME_PATTERN)
    hide_report_amounts: bool = False

    @field_validator("allowed_telegram_user_ids")
    @classmethod
    def validate_users(cls, ids: set[int]) -> set[int]:
        if any(user_id <= 0 for user_id in ids):
            raise ValueError("Telegram User ID должен быть положительным")
        return ids

    @field_validator("app_timezone")
    @classmethod
    def validate_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except KeyError:
            raise ValueError("Укажите часовой пояс IANA") from None
        return value

    @field_validator("onboarding_public_url")
    @classmethod
    def validate_onboarding_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        url = urlsplit(value)
        if (
            url.scheme != "https"
            or not url.hostname
            or url.username is not None
            or url.password is not None
            or url.path not in ("", "/")
            or url.query
            or url.fragment
            or any(not char.isascii() or char.isspace() for char in value)
        ):
            raise ValueError("Укажите отдельный HTTPS-адрес подключения без пути")
        port = url.port
        host = url.hostname.lower()
        if ":" in host:
            host = f"[{host}]"
        return f"https://{host}:{port}" if port not in (None, 443) else f"https://{host}"

    @model_validator(mode="after")
    def validate_onboarding(self) -> "Settings":
        if self.onboarding_public_url and self.onboarding_key is None:
            raise ValueError("Для приглашений нужен ONBOARDING_KEY")
        return self

    @model_validator(mode="after")
    def validate_guest(self) -> "Settings":
        guest = self.guest_telegram_user_id
        token = self.guest_tinvest_token
        if (guest is None) != (token is None):
            raise ValueError("Укажите GUEST_TELEGRAM_USER_ID и GUEST_TINVEST_TOKEN вместе")
        if guest is not None and (
            guest in self.allowed_telegram_user_ids
            or self.onboarding_public_url is not None
            or token == self.tinvest_token
        ):
            raise ValueError("Для ручного профиля нужны отдельные Telegram ID и токен")
        return self

    @model_validator(mode="after")
    def validate_schedule(self) -> "Settings":
        if self.report_mode != "off" and not self.report_exchange.strip():
            raise ValueError("Для отчётов укажите торговый календарь REPORT_EXCHANGE")
        return self
