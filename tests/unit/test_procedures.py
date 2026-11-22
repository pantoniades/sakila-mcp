from typing import Any

import pytest

from sakila_mcp import procedures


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
