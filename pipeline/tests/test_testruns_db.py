"""A recorded suite run reads back as the result it came from, and an attempt is recorded once."""

import pytest
from pipeline_support import reload, seed_task
from repolace_pipeline.testruns import record_test_run
from sqlalchemy.exc import IntegrityError
from verify.protocol import SuiteResult

pytestmark = [pytest.mark.anyio, pytest.mark.db]

RESULT = SuiteResult(
    passed=("t.py::a", "t.py::b[\u00e9-\U0001f600]"),
    failed=("t.py::c",),
    xfailed=("t.py::d",),
    collected_files=("t.py",),
    fingerprint={"rootdir": "/repo", "ini": {"addopts": ""}, "plugins": ["x"]},
    stdout_tail="1 failed",
    exit_code=1,
    duration_seconds=1.25,
)


async def test_a_run_reads_back_as_it_was(db_session, db_session_factory):
    task = await seed_task(db_session)
    await record_test_run(db_session_factory, task.id, 0, "a" * 40, RESULT)
    await record_test_run(db_session_factory, task.id, 1, "b" * 40, SuiteResult(error="sandbox exceeded its time"))

    _, (baseline, attempt) = await reload(db_session_factory, task.id)

    assert (tuple(baseline.passed), tuple(baseline.failed), tuple(baseline.xfailed)) == (
        RESULT.passed, RESULT.failed, RESULT.xfailed,
    )
    assert baseline.fingerprint == RESULT.fingerprint and tuple(baseline.collected_files) == RESULT.collected_files
    assert (baseline.exit_code, float(baseline.duration_seconds), baseline.commit_sha) == (1, 1.25, "a" * 40)
    assert (attempt.attempt, attempt.error, attempt.passed) == (1, "sandbox exceeded its time", [])


async def test_an_attempt_cannot_be_recorded_twice(db_session, db_session_factory):
    task = await seed_task(db_session)
    await record_test_run(db_session_factory, task.id, 0, "a" * 40, RESULT)

    with pytest.raises(IntegrityError):
        await record_test_run(db_session_factory, task.id, 0, "b" * 40, SuiteResult())

    _, (kept,) = await reload(db_session_factory, task.id)
    assert kept.commit_sha == "a" * 40
