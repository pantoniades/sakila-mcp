"""Stored procedures: what exists, which ones may be called, and calling them.

No SQL written by the client reaches MySQL here. The client names a database and a
procedure and supplies values; the names are looked up in information_schema and the
values are bound. What the procedure body then does is the server's business: stored
code is trusted (see the safety model in CLAUDE.md).
"""

import logging
import math
import threading
import time
from collections.abc import Callable, Sequence
from typing import Any, Literal, cast

import mysql.connector
from mysql.connector.connection import MySQLConnection
from mysql.connector.errors import ReadTimeoutError
from pydantic import JsonValue

from sakila_mcp.catalog import text
from sakila_mcp.models.common import Refusal
from sakila_mcp.models.procedures import (
    ProcedureParameter,
    ProcedureResult,
    ProcedureResultSet,
    ProcedureSummary,
)
from sakila_mcp.query import ParamValue, shape_rows
from sakila_mcp.results import convert_cell
from sakila_mcp.safety.allowlist import DENIED_BY_DEFAULT, SYSTEM_SCHEMAS

log = logging.getLogger(__name__)

_TAG = "/* sakila-mcp tool={tool} */ "

NOT_ALLOWED = "procedures_not_allowed"
SYSTEM_SCHEMA = "system_schema"
MODIFIES_SQL_DATA = "declared_modifies_sql_data"
WRITES = "procedure_writes"

MAX_RESULT_SETS = 20

# 1792: a write (or CREATE TEMPORARY TABLE) inside our read-only transaction.
# 1568: the body tried SET TRANSACTION while our transaction was open.
_WRITE_ERRNOS = frozenset({1792, 1568})


class ProcedureTimeout(Exception):
    """The call passed the client-side deadline. Its connection is already closed; the
    procedure may still be running on the server."""


class CallLimiter:
    """Bounds the procedure calls this server has running on MySQL.

    A call that passed its deadline is abandoned, not stopped: nothing stops a stored
    procedure from outside (no statement timeout applies inside one, and KILL from this
    account fails while a definer-rights body runs). Without a bound, a client that
    retries a slow procedure would stack up running threads on the server. So an
    abandoned call keeps its slot until its server thread is gone.

    Whether the account can see that thread depends on its privileges. If the thread was
    seen running and later is not, the slot is freed at once. If it was never seen, the
    slot is held for ``grace_s``, which at least limits how fast calls can pile up.
    """

    def __init__(self, limit: int, grace_s: float) -> None:
        self._limit = limit
        self._grace_s = grace_s
        self._lock = threading.Lock()
        self._running = 0
        # server thread id -> [earliest release (monotonic), seen in the processlist]
        self._abandoned: dict[int, tuple[float, bool]] = {}

    def acquire(self, cursor: Any) -> bool:
        """Take a slot if one is free. ``cursor`` is used to look for abandoned calls."""
        with self._lock:
            pending = bool(self._abandoned)
        visible = _thread_ids(cursor) if pending else frozenset()
        now = time.monotonic()
        with self._lock:
            for thread_id, (not_before, seen) in list(self._abandoned.items()):
                if thread_id in visible:
                    self._abandoned[thread_id] = (not_before, True)
                elif seen or now >= not_before:
                    del self._abandoned[thread_id]
            if self._running + len(self._abandoned) >= self._limit:
                return False
            self._running += 1
            return True

    def release(self) -> None:
        with self._lock:
            self._running -= 1

    def abandon(self, thread_id: int) -> None:
        """Turn a running call's slot into an abandoned one."""
        with self._lock:
            self._running -= 1
            self._abandoned[thread_id] = (time.monotonic() + self._grace_s, False)


def _thread_ids(cursor: Any) -> frozenset[int]:
    # SHOW PROCESSLIST works on every version and needs no grant for the account's own
    # threads; with PROCESS it shows all of them. A thread whose client went away
    # disappears when its statement ends.
    cursor.execute(_TAG.format(tool="call_procedure") + "SHOW PROCESSLIST")
    return frozenset(int(row[0]) for row in cursor.fetchall())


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


def refuse(code: str, database: str, name: str) -> Refusal:
    """The refusal for one of the reason codes above."""
    target = f"{database}.{name}"
    if code == NOT_ALLOWED:
        return Refusal(
            code=code,
            reason="Calling stored procedures is not enabled on this server.",
            suggestion='Only the server\'s operator can enable it (allow = ["procedures"] '
            "or SAKILA_MCP_ALLOW=procedures). Use run_query for reads meanwhile.",
        )
    if code == SYSTEM_SCHEMA:
        return Refusal(
            code=code,
            reason=f"Procedures in system schemas such as {database} are never called.",
            suggestion="Query the underlying performance_schema or sys views with run_query.",
        )
    if code == MODIFIES_SQL_DATA:
        return Refusal(
            code=code,
            reason=f"{target} is declared MODIFIES SQL DATA, and this server is read-only.",
            suggestion="Call list_procedures to find the procedures that can be called.",
        )
    return Refusal(
        code=WRITES,
        reason=f"{target} tried to write, create a temporary table or change its "
        "transaction mode. Procedures run in a read-only transaction, so it was stopped.",
        suggestion="Only procedures that purely read can be called. If you need its "
        "data, query the tables with run_query instead.",
    )


def quote_identifier(name: str) -> str:
    return "`" + name.replace("`", "``") + "`"


def call(
    cnx: MySQLConnection,
    database: str,
    procedure: ProcedureSummary,
    args: Sequence[ParamValue],
    *,
    max_rows: int,
    max_cell_bytes: int,
    timeout_ms: int,
    discard: Callable[[MySQLConnection], None],
) -> ProcedureResult | Refusal:
    """Call a catalogued procedure. ``args`` holds one value per IN/INOUT parameter.

    ``discard`` is the pool's way to give up on ``cnx`` (``Database.discard``): used
    whenever the call is left unfinished or the session can no longer be trusted.
    Raises ProcedureTimeout past the deadline; other MySQL errors propagate.
    """
    tag = _TAG.format(tool="call_procedure")
    # Every parameter is passed as a user variable: values are bound here, never
    # written into the CALL, and OUT/INOUT values can be read back afterwards.
    variables = [f"@sakila_mcp_p{p.position}" for p in procedure.parameters]
    supplied = iter(args)
    values = [None if p.mode == "OUT" else next(supplied) for p in procedure.parameters]
    setup = cnx.cursor()
    if variables:
        assignments = ", ".join(f"{variable} = %s" for variable in variables)
        setup.execute(f"{tag}SET {assignments}", tuple(values))
    # An explicit transaction, not just the session's READ ONLY default: with one open,
    # a body cannot switch to read-write with SET TRANSACTION (1568), and SET SESSION
    # TRANSACTION only affects later transactions. Verified on 8.4 and 26.10. Not
    # covered: a body that starts its own transaction with START TRANSACTION READ WRITE.
    setup.execute(f"{tag}START TRANSACTION READ ONLY")
    setup.close()

    # max_execution_time does not apply inside a stored program, so the only bound is
    # this socket read timeout.
    timeout_s = math.ceil(timeout_ms / 1000)
    cursor = cnx.cursor(read_timeout=timeout_s)
    # Names come from information_schema, not from the caller. No params argument, so
    # the connector does no %-substitution on this text.
    target = f"{quote_identifier(database)}.{quote_identifier(procedure.name)}"
    started = time.monotonic()
    try:
        cursor.execute(f"{tag}CALL {target}({', '.join(variables)})")
        result_sets, truncated = _read_result_sets(
            cursor, max_rows, max_cell_bytes, started + timeout_s
        )
    except (ReadTimeoutError, ProcedureTimeout):
        # The procedure is still running, so the connection must not be spoken to again.
        discard(cnx)
        raise ProcedureTimeout from None
    except mysql.connector.Error as exc:
        if exc.errno in _WRITE_ERRNOS:
            # The body may have changed session settings before it was stopped.
            discard(cnx)
            return refuse(WRITES, database, procedure.name)
        raise
    elapsed_ms = round((time.monotonic() - started) * 1000)

    out_values: dict[str, JsonValue] | None = None
    if truncated:
        # Result sets are still pending and cannot be skipped cheaply.
        discard(cnx)
    else:
        cursor.close()
        out_values, read_only = _read_out_values(cnx, tag, procedure, variables, max_cell_bytes)
        if not read_only:
            # The pool re-applies READ ONLY at every checkout anyway; this connection has
            # nothing more to do, so dropping it costs nothing and assumes nothing.
            log.warning("%s left its session read-write; dropping the connection", procedure.name)
            discard(cnx)
    return ProcedureResult(
        database=database,
        procedure=procedure.name,
        result_sets=result_sets,
        out_values=out_values,
        truncated=truncated,
        elapsed_ms=elapsed_ms,
    )


def _read_result_sets(
    cursor: Any, max_rows: int, max_cell_bytes: int, deadline: float
) -> tuple[list[ProcedureResultSet], bool]:
    """Read result sets until the end or a limit: (result sets, stopped at a limit)."""
    result_sets: list[ProcedureResultSet] = []
    while True:
        # The read timeout bounds each wait; this bounds a body that keeps producing.
        if time.monotonic() > deadline:
            raise ProcedureTimeout
        if cursor.with_rows:  # false for the OK packet that ends the CALL
            if len(result_sets) == MAX_RESULT_SETS:
                return result_sets, True
            fetched = cursor.fetchmany(max_rows + 1)
            truncated = len(fetched) > max_rows
            columns, rows, truncated_cells = shape_rows(
                cursor.description, fetched[:max_rows], max_cell_bytes
            )
            result_sets.append(
                ProcedureResultSet(
                    columns=columns,
                    rows=rows,
                    row_count=len(rows),
                    truncated=truncated,
                    truncated_cells=truncated_cells,
                )
            )
            if truncated:
                return result_sets, True
        if not cursor.nextset():
            return result_sets, False


def _read_out_values(
    cnx: MySQLConnection,
    tag: str,
    procedure: ProcedureSummary,
    variables: Sequence[str],
    max_cell_bytes: int,
) -> tuple[dict[str, JsonValue], bool]:
    """OUT/INOUT values by name, and whether the session is still read-only."""
    outputs = [
        (parameter.name, variable)
        for parameter, variable in zip(procedure.parameters, variables, strict=True)
        if parameter.mode != "IN"
    ]
    cursor = cnx.cursor()
    selected = "".join(f", {variable}" for _, variable in outputs)
    cursor.execute(f"{tag}SELECT @@session.transaction_read_only{selected}")
    row: Any = cursor.fetchone()
    description: Any = cursor.description
    cursor.close()
    values = {
        name: convert_cell(value, column[1], max_cell_bytes)[0]
        for (name, _), value, column in zip(outputs, row[1:], description[1:], strict=True)
    }
    return values, int(row[0]) == 1
