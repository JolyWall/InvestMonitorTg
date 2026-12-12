from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_ignore_empty=True, hide_input_in_errors=True, extra="ignore"
    )

    telegram_bot_token: SecretStr
    tinvest_token: SecretStr
    tinvest_ca_file: Path | None = None
    allowed_telegram_user_ids: set[int] = Field(min_length=1)
    default_account_ids: set[str] = Field(default_factory=set)
    database_path: Path = Path("data/invest_monitor.db")
    app_timezone: str = "Europe/Moscow"
    sync_interval_seconds: int = Field(default=900, ge=60)
    operation_overlap_days: int = Field(default=14, ge=1)
    report_mode: Literal["off", "main", "evening", "both", "fixed"] = "off"
    report_exchange: str = ""
    report_delay_minutes: int = Field(default=20, ge=0, le=180)
    report_local_time: str = Field(default="23:55", pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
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

    @model_validator(mode="after")
    def validate_schedule(self) -> "Settings":
        if self.report_mode != "off" and not self.report_exchange.strip():
            raise ValueError("Для отчётов укажите торговый календарь REPORT_EXCHANGE")
        return self
