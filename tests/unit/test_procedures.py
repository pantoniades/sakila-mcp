from typing import Any

import pytest

from sakila_mcp import procedures
from sakila_mcp.models.common import Refusal
from sakila_mcp.safety.classifier import classify


def test_run_query_points_a_call_statement_at_call_procedure() -> None:
    # The classifier keeps refusing CALL: procedures only run through call_procedure,
    # where the client supplies names and values, never SQL.
    refusal = classify("CALL app.report(1)")
    assert isinstance(refusal, Refusal)
    assert refusal.code == "statement_not_allowed"
    assert "call_procedure" in refusal.suggestion


class CatalogCursor:
    """Answers the ROUTINES query, then the PARAMETERS query, as information_schema does."""

    def __init__(self, routines: list[tuple[Any, ...]], parameters: list[tuple[Any, ...]]) -> None:
        self._answers = [routines, parameters]
        self.executed: list[tuple[str, Any]] = []
        self._rows: list[tuple[Any, ...]] = []

    def execute(self, sql: str, params: Any = None) -> None:
        self.executed.append((sql, params))
        self._rows = self._answers.pop(0)

    def fetchall(self) -> list[tuple[Any, ...]]:
        return self._rows


@pytest.mark.parametrize(
    ("database", "access", "allowed", "expected"),
    [
        ("app", "READS SQL DATA", True, None),
        ("app", "CONTAINS SQL", True, None),
        ("app", "NO SQL", True, None),
        ("app", "MODIFIES SQL DATA", True, "declared_modifies_sql_data"),
        ("app", "modifies sql data", True, "declared_modifies_sql_data"),
        ("sys", "READS SQL DATA", True, "system_schema"),
        ("MySQL", "READS SQL DATA", True, "system_schema"),
        # The capability switch wins: with it off, nothing else is worth reporting.
        ("app", "READS SQL DATA", False, "procedures_not_allowed"),
        ("sys", "MODIFIES SQL DATA", False, "procedures_not_allowed"),
    ],
)
def test_not_callable_reason(
    database: str, access: str, allowed: bool, expected: str | None
) -> None:
    assert procedures.not_callable_reason(database, access, allowed) == expected


def test_load_groups_parameters_and_decodes_bytes() -> None:
    cursor = CatalogCursor(
        routines=[
            (b"report", b"READS SQL DATA", b"DEFINER", b"Monthly report"),
            ("purge", "MODIFIES SQL DATA", "INVOKER", None),
        ],
        parameters=[
            ("report", 1, b"IN", b"month", b"int unsigned"),
            ("report", 2, "OUT", "total", "decimal(10,2)"),
        ],
    )
    report, purge = procedures.load(cursor, "list_procedures", "app", allowed=True)
    assert report.name == "report"
    assert [(p.position, p.name, p.mode, p.data_type) for p in report.parameters] == [
        (1, "month", "IN", "int unsigned"),
        (2, "total", "OUT", "decimal(10,2)"),
    ]
    assert (report.sql_data_access, report.security_type) == ("READS SQL DATA", "DEFINER")
    assert report.comment == "Monthly report"
    assert report.callable is True
    assert report.not_callable_reason is None
    assert purge.parameters == []
    assert purge.comment == ""
    assert purge.callable is False
    assert purge.not_callable_reason == "declared_modifies_sql_data"
    # Names are bound, never spliced, and each statement carries the tool tag.
    for sql, params in cursor.executed:
        assert sql.startswith("/* sakila-mcp tool=list_procedures */ ")
        assert params == ("app", None, None)


def test_load_one_procedure_binds_its_name() -> None:
    cursor = CatalogCursor(routines=[], parameters=[])
    assert procedures.load(cursor, "call_procedure", "app", allowed=True, name="rep`ort") == []
    for sql, params in cursor.executed:
        assert "rep`ort" not in sql
        assert params == ("app", "rep`ort", "rep`ort")


def test_quote_identifier_doubles_backticks() -> None:
    assert procedures.quote_identifier("report") == "`report`"
    assert procedures.quote_identifier("a`b") == "`a``b`"


@pytest.mark.parametrize(
    "code",
    [
        procedures.NOT_ALLOWED,
        procedures.SYSTEM_SCHEMA,
        procedures.MODIFIES_SQL_DATA,
        procedures.WRITES,
    ],
)
def test_refuse_keeps_the_code(code: str) -> None:
    refusal = procedures.refuse(code, "app", "report")
    assert refusal.refused is True
    assert refusal.code == code
    assert refusal.reason
    assert refusal.suggestion


class ResultSetsCursor:
    """A CALL's results as the connector presents them: one result set at a time, then
    the OK packet (no rows), then nothing."""

    # (name, type, ..., flags at [7], charset at [8]); 3 is LONG.
    description = (("n", 3, None, None, None, None, None, 0, 63),)

    def __init__(self, sets: list[list[tuple[int]]]) -> None:
        self._sets = sets
        self._index = 0
        self.fetched_sets = 0

    @property
    def with_rows(self) -> bool:
        return self._index < len(self._sets)

    def fetchmany(self, size: int) -> list[tuple[int]]:
        self.fetched_sets += 1
        return self._sets[self._index][:size]

    def nextset(self) -> bool | None:
        self._index += 1
        return True if self._index <= len(self._sets) else None


FAR_FUTURE = float("inf")


def test_read_result_sets_reads_all() -> None:
    cursor = ResultSetsCursor([[(1,), (2,)], [], [(3,)]])
    result_sets, truncated = procedures._read_result_sets(cursor, 10, 100, FAR_FUTURE)
    assert truncated is False
    assert [rs.rows for rs in result_sets] == [[[1], [2]], [], [[3]]]
    assert [rs.row_count for rs in result_sets] == [2, 0, 1]
    assert result_sets[0].columns[0].name == "n"


def test_read_result_sets_stops_at_a_truncated_set() -> None:
    cursor = ResultSetsCursor([[(1,), (2,), (3,)], [(4,)]])
    result_sets, truncated = procedures._read_result_sets(cursor, 2, 100, FAR_FUTURE)
    assert truncated is True
    assert len(result_sets) == 1
    assert result_sets[0].rows == [[1], [2]]
    assert result_sets[0].truncated is True
    assert cursor.fetched_sets == 1  # the second result set was never read


def test_read_result_sets_stops_at_the_result_set_limit() -> None:
    cursor = ResultSetsCursor([[(i,)] for i in range(procedures.MAX_RESULT_SETS + 2)])
    result_sets, truncated = procedures._read_result_sets(cursor, 10, 100, FAR_FUTURE)
    assert truncated is True
    assert len(result_sets) == procedures.MAX_RESULT_SETS
    assert all(rs.truncated is False for rs in result_sets)


def test_read_result_sets_exactly_at_the_limit_is_not_truncated() -> None:
    cursor = ResultSetsCursor([[(i,)] for i in range(procedures.MAX_RESULT_SETS)])
    result_sets, truncated = procedures._read_result_sets(cursor, 10, 100, FAR_FUTURE)
    assert truncated is False
    assert len(result_sets) == procedures.MAX_RESULT_SETS


def test_read_result_sets_past_the_deadline() -> None:
    cursor = ResultSetsCursor([[(1,)]])
    with pytest.raises(procedures.ProcedureTimeout):
        procedures._read_result_sets(cursor, 10, 100, deadline=0.0)


class ProcesslistCursor:
    """SHOW PROCESSLIST with the given thread ids (first column)."""

    def __init__(self, thread_ids: list[int]) -> None:
        self.thread_ids = thread_ids
        self.queries = 0

    def execute(self, sql: str, params: Any = None) -> None:
        assert sql.endswith("SHOW PROCESSLIST")
        self.queries += 1

    def fetchall(self) -> list[tuple[Any, ...]]:
        return [
            (i, "root", "localhost", None, "Query", 5, "executing", "x") for i in self.thread_ids
        ]


LONG_GRACE_S = 3600.0


def test_limiter_bounds_running_calls() -> None:
    limiter = procedures.CallLimiter(2, LONG_GRACE_S)
    cursor = ProcesslistCursor([])
    assert limiter.acquire(cursor) is True
    assert limiter.acquire(cursor) is True
    assert limiter.acquire(cursor) is False
    limiter.release()
    assert limiter.acquire(cursor) is True
    assert cursor.queries == 0  # nothing abandoned, so the server is not asked


def test_limiter_abandoned_call_seen_running_keeps_its_slot_until_it_is_gone() -> None:
    # Grace of zero: only the processlist is holding the slot.
    limiter = procedures.CallLimiter(1, grace_s=0.0)
    cursor = ProcesslistCursor([41, 77])
    assert limiter.acquire(cursor) is True
    limiter.abandon(77)
    assert limiter.acquire(cursor) is False
    assert limiter.acquire(cursor) is False
    cursor.thread_ids = [41]
    assert limiter.acquire(cursor) is True


def test_limiter_abandoned_call_seen_then_gone_frees_before_the_grace_ends() -> None:
    limiter = procedures.CallLimiter(1, LONG_GRACE_S)
    cursor = ProcesslistCursor([77])
    assert limiter.acquire(cursor) is True
    limiter.abandon(77)
    assert limiter.acquire(cursor) is False  # seen running
    cursor.thread_ids = []
    assert limiter.acquire(cursor) is True


def test_limiter_abandoned_call_never_seen_is_held_for_the_grace_period() -> None:
    # An account that cannot see the thread: absence proves nothing, so wait.
    cursor = ProcesslistCursor([])
    held = procedures.CallLimiter(1, LONG_GRACE_S)
    assert held.acquire(cursor) is True
    held.abandon(77)
    assert held.acquire(cursor) is False
    expired = procedures.CallLimiter(1, grace_s=0.0)
    assert expired.acquire(cursor) is True
    expired.abandon(77)
    assert expired.acquire(cursor) is True
