"""list_procedures and call_procedure against the fixtures in setup_procedures.sql."""

import time
from typing import Any

import anyio
import pytest
from mcp.client import Client
from mcp.types import TextContent

from sakila_mcp.config import Config
from sakila_mcp.pool import Database
from sakila_mcp.server import build_server

from .conftest import OTHER_DB, TEST_DB, call_tool, call_tool_error

pytestmark = [pytest.mark.integration, pytest.mark.anyio]


@pytest.fixture
def proc_config(config: Config) -> Config:
    """The shared test config with the procedures capability switched on."""
    return config.model_copy(
        update={"allow": ["procedures"], "max_procedure_calls": 1, "procedure_timeout_ms": 10_000}
    )


async def call(database: Database, config: Config, name: str, *args: Any) -> dict[str, Any]:
    return await call_tool(
        database,
        config,
        "call_procedure",
        {"database": TEST_DB, "procedure": name, "args": list(args)},
    )


def write_probe_ids(database: Database) -> list[int]:
    with database.connection() as cnx:
        cursor = cnx.cursor()
        cursor.execute(f"SELECT id FROM {TEST_DB}.write_probe WHERE id >= 900 ORDER BY id")
        rows: list[Any] = cursor.fetchall()
        cursor.close()
    return [int(row[0]) for row in rows]


def session_is_read_only(database: Database) -> bool:
    with database.connection() as cnx:
        cursor = cnx.cursor()
        cursor.execute("SELECT @@session.transaction_read_only")
        row: Any = cursor.fetchone()
        cursor.close()
    return int(row[0]) == 1


# --- list_procedures ------------------------------------------------------------------


async def test_list_procedures(database: Database, proc_config: Config) -> None:
    result = await call_tool(database, proc_config, "list_procedures", {"database": TEST_DB})
    assert result["database"] == TEST_DB
    procedures = {p["name"]: p for p in result["procedures"]}
    orders = procedures["proc_customer_orders"]
    assert orders["parameters"] == [
        {"position": 1, "name": "cid", "mode": "IN", "data_type": "int unsigned"},
        {"position": 2, "name": "total", "mode": "OUT", "data_type": "int"},
    ]
    assert orders["sql_data_access"] == "READS SQL DATA"
    assert orders["security_type"] == "DEFINER"
    assert orders["comment"] == "Customer row, order count per status, total orders"
    assert orders["callable"] is True
    assert orders["not_callable_reason"] is None
    # Undeclared data access reports CONTAINS SQL, and that is callable.
    assert procedures["proc_hidden_writer"]["sql_data_access"] == "CONTAINS SQL"
    assert procedures["proc_hidden_writer"]["callable"] is True
    writer = procedures["proc_declared_writer"]
    assert writer["callable"] is False
    assert writer["not_callable_reason"] == "declared_modifies_sql_data"


async def test_list_procedures_when_not_allowed(database: Database, config: Config) -> None:
    assert config.allow == []
    result = await call_tool(database, config, "list_procedures", {"database": TEST_DB})
    assert result["procedures"]
    for procedure in result["procedures"]:
        assert procedure["callable"] is False
        assert procedure["not_callable_reason"] == "procedures_not_allowed"


async def test_list_procedures_respects_the_allowlist(
    database: Database, proc_config: Config
) -> None:
    result = await call_tool(database, proc_config, "list_procedures", {"database": OTHER_DB})
    assert result["refused"] is True
    assert result["code"] == "database_not_allowed"


async def test_list_procedures_unknown_database(database: Database, config: Config) -> None:
    open_config = config.model_copy(update={"database_allowlist": []})
    text = await call_tool_error(database, open_config, "list_procedures", {"database": "nope_db"})
    assert "list_databases" in text


# --- call_procedure: reading ----------------------------------------------------------


async def test_not_allowed_by_default(database: Database, config: Config) -> None:
    result = await call(database, config, "proc_customer_orders", 1)
    assert result["refused"] is True
    assert result["code"] == "procedures_not_allowed"


async def test_result_sets_and_out_value(database: Database, proc_config: Config) -> None:
    result = await call(database, proc_config, "proc_customer_orders", 1)
    assert result["procedure"] == "proc_customer_orders"
    assert result["truncated"] is False
    customer, statuses = result["result_sets"]
    assert [c["name"] for c in customer["columns"]] == ["id", "email"]
    assert customer["rows"] == [[1, "user1@example.com"]]
    assert statuses["rows"] == [["paid", 1], ["shipped", 1]]
    assert result["out_values"] == {"total": 2}


async def test_name_is_matched_like_call_does(database: Database, proc_config: Config) -> None:
    # Routine names are case-insensitive in MySQL; the result carries the catalog's spelling.
    result = await call(database, proc_config, "PROC_Customer_Orders", 1)
    assert result["procedure"] == "proc_customer_orders"
    assert result["out_values"] == {"total": 2}


async def test_inout_value(database: Database, proc_config: Config) -> None:
    result = await call(database, proc_config, "proc_double", 21)
    assert result["result_sets"] == []
    assert result["out_values"] == {"x": 42}


async def test_value_is_bound_not_spliced(database: Database, proc_config: Config) -> None:
    # A value that would be SQL if it were pasted into the CALL; as a bound value MySQL
    # converts it to the INT parameter (strict mode rejects it) or to 0, never runs it.
    text = await call_tool_error(
        database,
        proc_config,
        "call_procedure",
        {"database": TEST_DB, "procedure": "proc_double", "args": ["1); DROP TABLE numbers; --"]},
    )
    assert "MySQL error" in text
    result = await call(database, proc_config, "proc_double", 4)
    assert result["out_values"] == {"x": 8}


async def test_typed_out_values(database: Database, proc_config: Config) -> None:
    result = await call(database, proc_config, "proc_typed_out")
    assert result["out_values"] == {
        "amount": "12.50",
        "at": "2026-01-02 03:04:05",
        "label": "héllo",
        "doc": '{"a": 1}',
        "missing": None,
    }


async def test_wrong_argument_count_quotes_the_signature(
    database: Database, proc_config: Config
) -> None:
    text = await call_tool_error(
        database,
        proc_config,
        "call_procedure",
        {"database": TEST_DB, "procedure": "proc_customer_orders", "args": [1, 2]},
    )
    assert "proc_customer_orders(IN cid int unsigned, OUT total int)" in text
    assert "takes 1 value(s)" in text
    assert "got 2" in text


async def test_unknown_procedure(database: Database, proc_config: Config) -> None:
    text = await call_tool_error(
        database,
        proc_config,
        "call_procedure",
        {"database": TEST_DB, "procedure": "proc_nope"},
    )
    assert "does not exist" in text
    assert "list_procedures" in text


async def test_error_raised_by_the_body_is_a_tool_error(
    database: Database, proc_config: Config
) -> None:
    text = await call_tool_error(
        database, proc_config, "call_procedure", {"database": TEST_DB, "procedure": "proc_signal"}
    )
    assert "customer not found" in text


async def test_truncated_result_set_stops_the_call(database: Database, proc_config: Config) -> None:
    small = proc_config.model_copy(update={"max_rows": 10})
    result = await call(database, small, "proc_many_rows")
    assert result["truncated"] is True
    assert len(result["result_sets"]) == 1  # the 'after' result set was not read
    first = result["result_sets"][0]
    assert first["truncated"] is True
    assert first["rows"] == [[n] for n in range(1, 11)]
    assert result["out_values"] is None
    # The abandoned connection was dropped, and the next call gets a working one.
    again = await call(database, proc_config, "proc_double", 1)
    assert again["out_values"] == {"x": 2}


async def test_result_set_limit(database: Database, proc_config: Config) -> None:
    at_limit = await call(database, proc_config, "proc_many_sets", 20)
    assert at_limit["truncated"] is False
    assert len(at_limit["result_sets"]) == 20
    over = await call(database, proc_config, "proc_many_sets", 23)
    assert over["truncated"] is True
    assert len(over["result_sets"]) == 20
    assert over["result_sets"][19]["rows"] == [[20]]
    again = await call(database, proc_config, "proc_double", 1)
    assert again["out_values"] == {"x": 2}


# --- call_procedure: writing is stopped -----------------------------------------------


async def test_declared_writer_is_refused_from_the_catalog(
    database: Database, proc_config: Config
) -> None:
    result = await call(database, proc_config, "proc_declared_writer")
    assert result["refused"] is True
    assert result["code"] == "declared_modifies_sql_data"
    assert 901 not in write_probe_ids(database)


@pytest.mark.parametrize(
    ("name", "row_id"),
    [
        ("proc_hidden_writer", 902),
        # Both of these write when called bare in a READ ONLY session; the explicit
        # read-only transaction around the CALL is what stops them.
        ("proc_tx_escape", 903),
        ("proc_session_escape", 904),
    ],
)
async def test_writes_are_stopped(
    database: Database, proc_config: Config, name: str, row_id: int
) -> None:
    result = await call(database, proc_config, name)
    assert result["refused"] is True
    assert result["code"] == "procedure_writes"
    assert row_id not in write_probe_ids(database)
    # Whatever the body did to its session, the next checkout is read-only again.
    assert session_is_read_only(database)


async def test_temporary_table_is_refused(database: Database, proc_config: Config) -> None:
    result = await call(database, proc_config, "proc_temp_table")
    assert result["refused"] is True
    assert result["code"] == "procedure_writes"


async def test_system_schema_is_refused(database: Database, proc_config: Config) -> None:
    result = await call_tool(
        database,
        proc_config,
        "call_procedure",
        {"database": "sys", "procedure": "ps_setup_show_enabled", "args": [1, 1]},
    )
    assert result["refused"] is True
    assert result["code"] == "system_schema"


# --- documented limits: these tests pin what is NOT defended --------------------------


async def test_definer_rights_reach_past_the_database_allowlist(
    database: Database, proc_config: Config
) -> None:
    # The allowlist covers the procedure's own schema. A definer-rights body reads what
    # its definer may read. README: "what the procedure body does" is not defended.
    assert OTHER_DB not in proc_config.database_allowlist
    result = await call(database, proc_config, "proc_reads_other")
    assert result["result_sets"][0]["rows"] == [["must not be readable through the server"]]


async def test_body_with_its_own_read_write_transaction_writes(
    database: Database, proc_config: Config
) -> None:
    # START TRANSACTION READ WRITE in a body commits our read-only transaction and
    # starts its own. Stored code is trusted; if MySQL ever refuses this, tighten the docs.
    result = await call(database, proc_config, "proc_begin_read_write")
    assert result["truncated"] is False
    assert 906 in write_probe_ids(database)
    assert session_is_read_only(database)


# --- deadline and the in-flight cap ---------------------------------------------------


async def test_deadline_and_in_flight_cap(database: Database, proc_config: Config) -> None:
    quick = proc_config.model_copy(update={"procedure_timeout_ms": 1000})

    def text_of(result: Any) -> str:
        return "".join(c.text for c in result.content if isinstance(c, TextContent))

    # One server for all the calls: the cap lives in the server, as it does in production.
    async with Client(build_server(quick, database)) as client:
        started = time.monotonic()
        slow = await client.call_tool(
            "call_procedure", {"database": TEST_DB, "procedure": "proc_sleep", "args": [4]}
        )
        waited = time.monotonic() - started
        assert slow.is_error
        assert "did not finish within 1000 ms" in text_of(slow)
        # max_execution_time (2000 ms in this config) did not end it: the deadline did.
        assert 0.9 < waited < 2.0

        # The abandoned call still runs on the server and holds the only slot.
        blocked = await client.call_tool(
            "call_procedure", {"database": TEST_DB, "procedure": "proc_double", "args": [1]}
        )
        assert blocked.is_error
        assert "already running" in text_of(blocked)

        # Other tools are not affected.
        other = await client.call_tool("run_query", {"sql": "SELECT 1"})
        assert not other.is_error

        # Once the procedure has finished on the server, the slot is free again.
        await anyio.sleep(max(0.0, 4.5 - (time.monotonic() - started)))
        freed = await client.call_tool(
            "call_procedure", {"database": TEST_DB, "procedure": "proc_double", "args": [1]}
        )
        assert not freed.is_error, text_of(freed)
