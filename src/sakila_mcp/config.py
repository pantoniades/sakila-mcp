"""Server configuration from ``SAKILA_MCP_*`` env vars and an optional TOML file.

Precedence (highest first): explicit init kwargs, environment, TOML file, defaults.
"""

from pathlib import Path
from typing import Annotated, Self

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import (
    BaseSettings,
    NoDecode,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    TomlConfigSettingsSource,
)

PROCEDURES = "procedures"
CAPABILITIES = frozenset({PROCEDURES})
# Named now so that configuration written today keeps its meaning when writes arrive.
RESERVED_CAPABILITIES = frozenset({"dml", "ddl", "admin"})


class Config(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="SAKILA_MCP_",
        extra="forbid",
        toml_file=None,
    )

    host: str = "127.0.0.1"
    port: int = Field(default=3306, ge=1, le=65535)
    user: str
    password: SecretStr = SecretStr("")
    # Empty means every non-system schema. Env form: comma-separated names.
    database_allowlist: Annotated[list[str], NoDecode] = Field(default_factory=list)
    max_rows: int = Field(default=200, ge=1)
    max_cell_bytes: int = Field(default=4096, ge=16)
    statement_timeout_ms: int = Field(default=10_000, ge=1)
    pool_size: int = Field(default=4, ge=1, le=32)
    read_only: bool = True
    # Capabilities beyond classified read statements, each one opted into by the operator.
    # Empty (the default) means the server never sends a CALL. Env form: comma-separated.
    allow: Annotated[list[str], NoDecode] = Field(default_factory=list)
    # Client-side deadline for call_procedure: max_execution_time does not apply inside a
    # stored procedure, so this is the only bound, and it cannot stop the procedure.
    procedure_timeout_ms: int = Field(default=60_000, ge=1000)
    # Procedure calls running at once, including ones that passed the deadline and may
    # still be running on the server.
    max_procedure_calls: int = Field(default=3, ge=1)

    @field_validator("database_allowlist", "allow", mode="before")
    @classmethod
    def _split_list(cls, value: object) -> object:
        if isinstance(value, str):
            return [name.strip() for name in value.split(",") if name.strip()]
        return value

    @field_validator("allow")
    @classmethod
    def _known_capabilities(cls, value: list[str]) -> list[str]:
        for name in value:
            if name in RESERVED_CAPABILITIES:
                raise ValueError(f"capability {name!r} is not implemented yet")
            if name not in CAPABILITIES:
                known = ", ".join(sorted(CAPABILITIES))
                raise ValueError(f"unknown capability {name!r}; known: {known}")
        return value

    @model_validator(mode="after")
    def _procedure_calls_leave_a_connection(self) -> Self:
        # Procedure calls have no server-side timeout, so they must never be able to
        # hold every pooled connection: the other tools need at least one.
        if PROCEDURES in self.allow and self.max_procedure_calls >= self.pool_size:
            raise ValueError(
                f"max_procedure_calls ({self.max_procedure_calls}) must be smaller than "
                f"pool_size ({self.pool_size})"
            )
        return self

    @field_validator("read_only")
    @classmethod
    def _require_read_only(cls, value: bool) -> bool:
        if not value:
            raise ValueError(
                "write mode is not implemented in sakila-mcp v0.1; read_only must be true"
            )
        return value

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        sources: tuple[PydanticBaseSettingsSource, ...] = (init_settings, env_settings)
        if settings_cls.model_config.get("toml_file") is not None:
            sources += (TomlConfigSettingsSource(settings_cls),)
        return sources


def load_config(toml_path: Path | None = None) -> Config:
    """Load configuration; ``toml_path`` must exist when given."""
    if toml_path is None:
        return Config()
    if not toml_path.is_file():
        raise FileNotFoundError(f"config file not found: {toml_path}")

    class _FileConfig(Config):
        model_config = SettingsConfigDict(toml_file=toml_path)

    return _FileConfig()
