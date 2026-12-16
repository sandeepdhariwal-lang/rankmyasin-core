"""pipeline_runs.error: what a failed run records, and that a database without the
column (production before the migration is applied) still gets status='failed'."""
import asyncio
import os
from contextlib import asynccontextmanager

os.environ.setdefault("DATABASE_URL", "postgresql://u:p@localhost:5432/db")

from sqlalchemy.exc import ProgrammingError  # noqa: E402

from app.pipeline import ERROR_MAX_CHARS, _finish, describe_error  # noqa: E402


def test_error_has_type_and_message():
    assert describe_error(RuntimeError("1B lint failed")) == "RuntimeError: 1B lint failed"
    assert describe_error(TimeoutError()) == "TimeoutError:"


def test_error_drops_url_query_strings():
    e = RuntimeError("download failed for https://tortuga-prod.s3.amazonaws.com/abc/doc.json"
                     "?X-Amz-Signature=deadbeef&X-Amz-Credential=AKIATEST and "
                     "https://generativelanguage.googleapis.com/v1/models/x:generate?key=test-key-123")
    msg = describe_error(e)
    assert "deadbeef" not in msg and "AKIATEST" not in msg and "test-key-123" not in msg
    assert "https://tortuga-prod.s3.amazonaws.com/abc/doc.json?[removed]" in msg
    assert "https://generativelanguage.googleapis.com/v1/models/x:generate?[removed]" in msg


def test_error_is_capped():
    msg = describe_error(ValueError("x" * 10_000))
    assert len(msg) == ERROR_MAX_CHARS and msg.endswith("...")


class FakeEngine:
    """Records SQL; the first statement that mentions `error=` fails like a missing column."""

    def __init__(self, column_exists: bool):
        self.column_exists, self.sql = column_exists, []

    @asynccontextmanager
    async def begin(self):
        yield self

    async def execute(self, stmt, params):
        sql = str(stmt)
        self.sql.append((sql, params))
        if "error=" in sql and not self.column_exists:
            raise ProgrammingError(sql, params, Exception('column "error" of relation "pipeline_runs" does not exist'))


def test_finish_records_error_and_layer():
    eng = FakeEngine(column_exists=True)
    asyncio.run(_finish(eng, "run-1", "failed", "RuntimeError: boom", "3B"))
    assert len(eng.sql) == 1
    sql, params = eng.sql[0]
    assert "error=:e" in sql and params == {"s": "failed", "e": "RuntimeError: boom", "l": "3B", "r": "run-1"}


def test_finish_without_error_column_still_marks_failed():
    eng = FakeEngine(column_exists=False)
    asyncio.run(_finish(eng, "run-1", "failed", "RuntimeError: boom", "3B"))
    assert len(eng.sql) == 2
    sql, params = eng.sql[1]
    assert "error" not in sql and params == {"s": "failed", "r": "run-1"}


def test_finish_on_success_does_not_touch_error():
    eng = FakeEngine(column_exists=False)
    asyncio.run(_finish(eng, "run-1", "completed"))
    assert len(eng.sql) == 1 and "error" not in eng.sql[0][0]
