"""Stored procedures: what exists, which ones may be called, and calling them.

No SQL written by the client reaches MySQL here. The client names a database and a
procedure and supplies values; the names are looked up in information_schema and the
values are bound. What the procedure body then does is the server's business: stored
code is trusted (see the safety model in CLAUDE.md).
"""

from typing import Any, Literal, cast

from sakila_mcp.catalog import text
from sakila_mcp.models.procedures import ProcedureParameter, ProcedureSummary
from sakila_mcp.safety.allowlist import DENIED_BY_DEFAULT, SYSTEM_SCHEMAS

_TAG = "/* sakila-mcp tool={tool} */ "

NOT_ALLOWED = "procedures_not_allowed"
SYSTEM_SCHEMA = "system_schema"
MODIFIES_SQL_DATA = "declared_modifies_sql_data"


def not_callable_reason(database: str, sql_data_access: str, allowed: bool) -> str | None:
    """Why call_procedure refuses a procedure, or None if it may be called."""
    if not allowed:
        return NOT_ALLOWED
    # sys procedures change instrumentation and build temporary tables; mysql is
    # server-internal. Neither is application code the operator opted into.
    if database.lower() in SYSTEM_SCHEMAS or database.lower() == DENIED_BY_DEFAULT:
        return SYSTEM_SCHEMA
    # The declaration is the author's claim and MySQL does not enforce it, so it can
    # only ever rule a procedure out. Undeclared procedures report CONTAINS SQL.
    if sql_data_access.upper() == "MODIFIES SQL DATA":
        return MODIFIES_SQL_DATA
    return None


def load(
    cursor: Any, tool: str, database: str, allowed: bool, name: str | None = None
) -> list[ProcedureSummary]:
    """Procedures of ``database`` that this account may execute, optionally just ``name``.

    information_schema only shows routines the account has a privilege on. Routine names
    compare case-insensitively there, as they do in CALL; the returned name is the
    catalog's spelling.
    """
    tag = _TAG.format(tool=tool)
    # Only the tool tag is formatted into these statements; every name is bound.
    params = (database, name, name)
    cursor.execute(
        f"{tag}SELECT SPECIFIC_NAME, SQL_DATA_ACCESS, SECURITY_TYPE, ROUTINE_COMMENT "  # noqa: S608
        "FROM information_schema.ROUTINES "
        "WHERE ROUTINE_SCHEMA = %s AND ROUTINE_TYPE = 'PROCEDURE' "
        "AND (%s IS NULL OR ROUTINE_NAME = %s) ORDER BY ROUTINE_NAME",
        params,
    )
    routines = cursor.fetchall()
    cursor.execute(
        f"{tag}SELECT SPECIFIC_NAME, ORDINAL_POSITION, PARAMETER_MODE, PARAMETER_NAME, "  # noqa: S608
        "DTD_IDENTIFIER FROM information_schema.PARAMETERS "
        "WHERE SPECIFIC_SCHEMA = %s AND ROUTINE_TYPE = 'PROCEDURE' "
        "AND (%s IS NULL OR SPECIFIC_NAME = %s) ORDER BY SPECIFIC_NAME, ORDINAL_POSITION",
        params,
    )
    parameters: dict[str, list[ProcedureParameter]] = {}
    for specific_name, position, mode, parameter_name, data_type in cursor.fetchall():
        parameters.setdefault(text(specific_name), []).append(
            ProcedureParameter(
                position=int(position),
                name=text(parameter_name),
                mode=cast(Literal["IN", "OUT", "INOUT"], text(mode).upper()),
                data_type=text(data_type),
            )
        )
    procedures = []
    for specific_name, data_access, security_type, comment in routines:
        access = text(data_access)
        reason = not_callable_reason(database, access, allowed)
        procedures.append(
            ProcedureSummary(
                name=text(specific_name),
                parameters=parameters.get(text(specific_name), []),
                sql_data_access=access,
                security_type=text(security_type),
                comment=text(comment or ""),
                callable=reason is None,
                not_callable_reason=reason,
            )
        )
    return procedures
