from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SH_", env_file=".env", extra="ignore")

    database_url: SecretStr = SecretStr(
        "postgresql+psycopg://healing:healing-local@127.0.0.1:55432/healing"
    )
    mode: Literal["replay", "live"] = "replay"
    environment: Literal["lab", "staging", "production"] = "lab"
    rollout: Literal["lab", "shadow", "active"] = "lab"
    writes_enabled: bool = True
    write_allowlist: set[str] = Field(default_factory=set)
    inventory_file: str | None = None
    lab_operator_token: SecretStr = SecretStr("local-operator-demo")
    lab_second_token: SecretStr = SecretStr("local-second-demo")
    lab_monitor_token: SecretStr = SecretStr("local-monitor-demo")
    lab_reader_token: SecretStr = SecretStr("local-reader-demo")
    lab_writer_token: SecretStr = SecretStr("")
    lab_origin: str = "http://127.0.0.1:18083"
    lab_orders_url: str = "http://127.0.0.1:18081"
    lab_probe_token: SecretStr = SecretStr("local-probe-demo")
    oidc_issuer: str = ""
    oidc_audience: str = ""
    oidc_jwks_url: str = ""
    service_monitor_token: SecretStr = SecretStr("")
    prometheus_url: str = ""
    build_db_monitor_enabled: bool = False
    build_db_host: str = Field(default="127.0.0.1", pattern=r"^[a-zA-Z0-9_.:-]+$")
    build_db_port: int = Field(default=55438, ge=1, le=65535)
    build_db_exporter_port: int = Field(default=19187, ge=1, le=65535)
    build_db_recovery_url: SecretStr = SecretStr("")
    build_db_application_probe_required: bool = False
    read_adapter_url: str = ""
    read_adapter_token: SecretStr = SecretStr("")
    change_adapter_url: str = ""
    change_adapter_token: SecretStr = SecretStr("")
    probe_adapter_url: str = ""
    probe_adapter_token: SecretStr = SecretStr("")
    gateway_url: str = "http://127.0.0.1:18789"
    gateway_token: SecretStr = SecretStr("")
    openclaw_agent: str = "incident"
    model_id: str = "vllm/Qwen/Qwen3.5-9B"
    vllm_url: str = "http://127.0.0.1:8000/v1"
    vllm_key: SecretStr = SecretStr("")
    model_timeout: float = Field(default=15, gt=0, le=25)
    model_context_chars: int = Field(default=14000, ge=4000, le=32000)
    plan_ttl: int = Field(default=600, ge=5, le=3600)
    evidence_max_age: int = Field(default=30, ge=1, le=300)
    probe_interval: float = Field(default=3, gt=0, le=60)
    probe_window: int = Field(default=90, ge=10, le=900)
    otlp_endpoint: str = ""
    worker_metrics_port: int = Field(default=0, ge=0, le=65535)
    worker_metrics_host: str = "127.0.0.1"

    @model_validator(mode="after")
    def validate_deployment(self):
        if self.plan_ttl <= 0 or self.probe_window <= 2 * self.probe_interval:
            raise ValueError("verification window must accommodate at least three samples")
        if self.mode == "live" and not self.gateway_token.get_secret_value():
            raise ValueError("live mode requires SH_GATEWAY_TOKEN")
        if self.environment != "lab":
            if self.rollout == "lab" or self.mode != "live":
                raise ValueError("staging and production require live shadow or active mode")
            if not (
                self.oidc_issuer.startswith("https://")
                and self.oidc_jwks_url.startswith("https://")
                and self.oidc_audience
                and self.inventory_file
                and len(self.service_monitor_token.get_secret_value()) >= 24
                and ":healing-local@" not in self.database_url.get_secret_value()
            ):
                raise ValueError(
                    "a separate database, OIDC, asset inventory and monitor secret are required"
                )
            configured = (
                (self.read_adapter_url, self.read_adapter_token),
                (self.change_adapter_url, self.change_adapter_token),
                (self.probe_adapter_url, self.probe_adapter_token),
            )
            if any(
                url and (not url.startswith("https://") or len(token.get_secret_value()) < 24)
                for url, token in configured
            ):
                raise ValueError(
                    "organization adapters require HTTPS and scoped service credentials"
                )
            if self.rollout == "active" and not (
                self.write_allowlist and all(url for url, _ in configured)
            ):
                raise ValueError(
                    "active mode requires an allowlist and all three adapter endpoints"
                )
        elif self.rollout == "active":
            raise ValueError("lab deployments use lab or shadow rollout")
        return self


@lru_cache
def settings() -> Settings:
    return Settings()
