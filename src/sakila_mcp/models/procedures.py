"""Output models for list_procedures and call_procedure."""

from typing import Literal

from pydantic import BaseModel, Field, JsonValue

from sakila_mcp.models.query import QueryColumn


class ProcedureParameter(BaseModel):
    position: int
    name: str
    mode: Literal["IN", "OUT", "INOUT"]
    # As declared, e.g. "int unsigned", "decimal(10,2)", "varchar(20)".
    data_type: str


class ProcedureSummary(BaseModel):
    name: str
    parameters: list[ProcedureParameter]
    # What the author declared (default CONTAINS SQL). MySQL does not enforce it.
    sql_data_access: str
    # DEFINER: the body runs with its definer's privileges, not this account's.
    security_type: str
    comment: str
    callable: bool
    not_callable_reason: str | None = Field(
        description="Why call_procedure would refuse this procedure; null when callable."
    )


class ProcedureList(BaseModel):
    database: str
    procedures: list[ProcedureSummary]


class ProcedureResultSet(BaseModel):
    columns: list[QueryColumn]
    # Same cell formats as run_query.
    rows: list[list[JsonValue]]
    row_count: int
    truncated: bool
    truncated_cells: int


class ProcedureResult(BaseModel):
    database: str
    procedure: str
    result_sets: list[ProcedureResultSet]
    out_values: dict[str, JsonValue] | None = Field(
        description="OUT and INOUT parameter values by name. They are read back through "
        "user variables: DECIMAL stays an exact string, temporal values arrive as "
        "'YYYY-MM-DD hh:mm:ss' strings and JSON as text. Null when truncated is true."
    )
    truncated: bool = Field(
        description="True when a result set had more rows than the limit or there were "
        "more result sets than the limit. Reading stopped there: later result sets and "
        "out_values are not available."
    )
    elapsed_ms: int
