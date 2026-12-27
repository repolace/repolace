"""Fixtures shared by every test directory.

A root conftest exists for one reason: a session-scoped async fixture (the
database engine) requires a session-scoped `anyio_backend`, and pytest resolves
the *closest* definition. While each test directory kept its own function-scoped
copy, any session-scoped async fixture raised ScopeMismatch. The per-directory
copies are gone; this is the single definition.
"""

import asyncio
import functools
import os
import re
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

import pytest
from sqlalchemy.pool import NullPool


@pytest.fixture(scope="session")
def anyio_backend() -> str:
    """Pin anyio's parametrisation to asyncio; there is no trio in this project.

    Session-scoped so that session-scoped async fixtures can depend on it.
    anyio's plugin lease-counts its runner globally, so this keeps one event
    loop alive for the whole run -- which is what a session-scoped engine needs.
    """
    return "asyncio"


# --- database fixtures -------------------------------------------------------
#
# These exist because the one defect that ever reached a real run -- a
# MissingGreenlet from reading an ORM attribute after `rollback()` expired it --
# was in a database path with no coverage, while every other test avoided the
# database entirely.

REQUIRE_DB_ENV_VAR = "REPOLACE_TEST_DB_REQUIRED"
#: Appended to the development database's name to get the test database's. An
#: environment variable rather than a constant because `db_session` TRUNCATEs
#: every table before every test, so two test runs that share one database
#: corrupt each other -- with failures that look like real bugs, which is the
#: worst way for them to look. Parallel git worktrees each set their own suffix
#: (`REPOLACE_TEST_DB_SUFFIX=_test_<stream>`); the default is unchanged, so a
#: single checkout behaves exactly as it did before.
#:
#: Validated at import (see `_validated_suffix`), because an environment
#: variable can be *set but empty* -- `export X=`, a CI `${{ vars.UNSET }}`, a
#: wrapper script forwarding `$STREAM` -- and `os.environ.get(name, default)`
#: returns "" for that rather than the default. An empty suffix makes the "test"
#: database the development database, and `db_session` TRUNCATEs it before every
#: test. The old constant made that impossible; this puts the guarantee back.
SUFFIX_ENV_VAR = "REPOLACE_TEST_DB_SUFFIX"
_SUFFIX_RULE = r"_[a-z0-9_]{1,32}"
#: Postgres identifiers are 63 *bytes*, and anything longer is silently
#: truncated -- in CREATE DATABASE and again in the connection startup packet --
#: so two suffixes that differ only after byte 63 would name the same database
#: with no error at all.
_POSTGRES_IDENTIFIER_BYTES = 63
#: `shared/tests/test_migrations.py` derives its scratch database as
#: `<test database>_migrations`, so the budget has to leave room for it.
_MIGRATIONS_SCRATCH_SUFFIX = "_migrations"


def _validated_suffix(raw: str) -> str:
    """The suffix, or a UsageError naming the variable and the rule it broke.

    A leading underscore and a closed character set, not a blocklist: the value
    is spliced into a quoted identifier (`CREATE DATABASE "..."`, where a `"`
    breaks out) and into an unquoted DSN (where `?`, `#` and `/` start a query
    string or path and silently connect somewhere else). Lowercase only because
    Postgres folds unquoted identifiers, so `_A` and `_a` must not be two names
    for one database.
    """
    if re.fullmatch(_SUFFIX_RULE, raw) is None:
        raise pytest.UsageError(
            f"{SUFFIX_ENV_VAR}={raw!r} is not a valid test-database suffix: it must match "
            f"{_SUFFIX_RULE} (an underscore, then 1-32 of a-z, 0-9 or _). An empty value is "
            f"refused on purpose -- it would make the test database the development "
            f"database, which db_session TRUNCATEs. Unset the variable to get '_test'."
        )
    return raw


def _test_database_name(dev_database: str | None, suffix: str) -> str:
    """The test database's name, refusing any that is not provably not the dev one.

    The suffix has already been validated, so these checks should be
    unreachable -- which is exactly why they are cheap to keep: the cost of
    being wrong is truncating the development database.
    """
    if not dev_database:
        raise pytest.UsageError("DATABASE_URL names no database, so there is nothing to derive a test database from")
    name = f"{dev_database}{suffix}"
    if name == dev_database:
        raise pytest.UsageError(
            f"the test database would be the development database ({dev_database!r}); "
            f"db_session TRUNCATEs every table, so refusing to continue"
        )
    longest = f"{name}{_MIGRATIONS_SCRATCH_SUFFIX}"
    if len(longest.encode()) > _POSTGRES_IDENTIFIER_BYTES:
        raise pytest.UsageError(
            f"{longest!r} is {len(longest.encode())} bytes; Postgres truncates identifiers at "
            f"{_POSTGRES_IDENTIFIER_BYTES}, so this suffix could silently share a database with "
            f"another one. Use a shorter {SUFFIX_ENV_VAR}."
        )
    return name


TEST_DB_SUFFIX = _validated_suffix(os.environ.get(SUFFIX_ENV_VAR, "_test"))


def _skip_or_fail(reason: str, required_env_var: str = REQUIRE_DB_ENV_VAR) -> None:
    """Skip, unless the caller has declared the dependency mandatory.

    A silent skip is how a CI misconfiguration turns into a green build with
    zero database coverage -- which is the exact hole these fixtures were added
    to close. Setting REPOLACE_TEST_DB_REQUIRED=1 makes that impossible.
    """
    if os.environ.get(required_env_var):
        pytest.fail(f"{reason} (and {required_env_var} is set)")
    pytest.skip(reason)


# --- docker marker -----------------------------------------------------------
#
# Same argument as the database fixtures above, one layer up. The `docker`
# marker was declared in pyproject.toml before anything implemented it, so a
# daemon-backed test would have *passed* on a machine with no daemon -- which
# is worse than not having the test, because the containment assertions are
# exactly the ones that must never pass vacuously.

REQUIRE_DOCKER_ENV_VAR = "REPOLACE_TEST_DOCKER_REQUIRED"
_DOCKER_PROBE_TIMEOUT_SECONDS = 20


@functools.lru_cache(maxsize=1)
def _docker_unavailable() -> str | None:
    """Why the daemon cannot be used, or None if it can. Probed once per session."""
    import subprocess

    binary = os.environ.get("REPOLACE_TEST_DOCKER_BINARY", "docker")
    try:
        probe = subprocess.run(
            [binary, "version", "--format", "{{.Server.Version}}"],
            capture_output=True,
            timeout=_DOCKER_PROBE_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return f"{type(exc).__name__}: {exc}"
    if probe.returncode != 0:
        return probe.stderr.decode("utf-8", errors="replace").strip()[:300]
    return None


# --- sharding ----------------------------------------------------------------

SHARD_ENV_VAR = "REPOLACE_TEST_SHARD"


def parse_shard(raw: str) -> tuple[int, int]:
    """`<index>/<count>`, index from 0. Anything else is an error, never "run everything" or "run nothing"."""
    match = re.fullmatch(r"(\d{1,3})/(\d{1,3})", raw)
    if match is None or not int(match[1]) < int(match[2]):
        raise pytest.UsageError(f"{SHARD_ENV_VAR}={raw!r}: expected <index>/<count> with index below count, e.g. 0/4")
    return int(match[1]), int(match[2])


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Keep one shard of the selected tests, so a long suite can run as parallel processes.

    By test and not by file, because one file is half of the pipeline suite. `trylast`, so `-m` and
    `-k` have already chosen and the shards of one selection are even. Each shard needs its own
    REPOLACE_TEST_DB_SUFFIX: `db_session` truncates every table.
    """
    raw = os.environ.get(SHARD_ENV_VAR)
    if raw is None:
        return
    index, count = parse_shard(raw)
    config.hook.pytest_deselected(items=[item for n, item in enumerate(items) if n % count != index])
    items[:] = items[index::count]


def pytest_runtest_setup(item: pytest.Item) -> None:
    """Skip a `docker`-marked test when no daemon answers.

    In the hook rather than a fixture so the marker itself is what gates the
    test -- a fixture can be forgotten, and a forgotten one here means an
    integration test that quietly never ran.
    """
    if item.get_closest_marker("docker") is None:
        return
    reason = _docker_unavailable()
    if reason:
        _skip_or_fail(f"docker unavailable: {reason}", REQUIRE_DOCKER_ENV_VAR)


def _create_database(admin_dsn: str, name: str) -> None:
    """CREATE DATABASE via asyncpg, in a worker thread.

    In a thread because there is no running event loop there, whatever the
    session-scoped anyio runner is doing. CREATE DATABASE cannot run inside a
    transaction block, and asyncpg autocommits outside an explicit one.
    """
    import asyncpg

    async def go() -> None:
        conn = await asyncpg.connect(admin_dsn)
        try:
            await conn.execute(f'CREATE DATABASE "{name}"')
        except asyncpg.DuplicateDatabaseError:
            pass
        finally:
            await conn.close()

    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(asyncio.run, go()).result()


@pytest.fixture(scope="session")
def postgres_url() -> Iterator[str]:
    """A migrated test database, separate from the development one.

    Synchronous on purpose. `api/alembic/env.py` calls `asyncio.run()` at module
    scope, so `command.upgrade` cannot be invoked from inside a running loop.
    """
    from alembic import command
    from alembic.config import Config
    from pydantic import ValidationError
    from repolace_shared.config import SharedSettings
    from sqlalchemy.engine import make_url

    try:
        dev_url = make_url(SharedSettings().database_url)
    except ValidationError:
        _skip_or_fail("no database configuration (DATABASE_URL unset)")

    test_url = dev_url.set(database=_test_database_name(dev_url.database, TEST_DB_SUFFIX))
    admin_dsn = dev_url.render_as_string(hide_password=False).replace("+asyncpg", "")

    try:
        _create_database(admin_dsn, test_url.database)
    except Exception as exc:  # asyncpg errors, DNS, refused connections
        _skip_or_fail(f"postgres unavailable: {type(exc).__name__}: {exc}")

    rendered = test_url.render_as_string(hide_password=False)
    # The ONLY override that works: api/alembic/env.py unconditionally does
    # `config.set_main_option("sqlalchemy.url", SharedSettings().database_url)`,
    # so a Config-level URL is silently discarded and migrations would run
    # against the development database. SharedSettings is not lru_cached, so it
    # re-reads this. (api/pipeline get_settings() ARE cached -- don't touch them.)
    with mock.patch.dict(os.environ, {"DATABASE_URL": rendered}):
        command.upgrade(Config(str(Path(__file__).parent / "api" / "alembic.ini")), "head")
        yield rendered


@pytest.fixture(scope="session")
async def db_engine(postgres_url: str):
    from sqlalchemy.ext.asyncio import create_async_engine

    # create_async_engine directly rather than db.session.create_engine, which
    # takes no kwargs and so cannot be given a pool class.
    engine = create_async_engine(postgres_url, poolclass=NullPool)
    yield engine
    await engine.dispose()


def _truncate_statement() -> str:
    """Every mapped table, derived rather than hand-listed so a new one cannot leak."""
    from repolace_shared.db import models  # noqa: F401 -- registers the tables on Base.metadata
    from repolace_shared.db.base import Base

    names = ", ".join(f'"{table.name}"' for table in Base.metadata.sorted_tables)
    return f"TRUNCATE TABLE {names} RESTART IDENTITY CASCADE"


@pytest.fixture
async def db_session(db_engine):
    """A session against a freshly emptied database.

    TRUNCATE rather than a wrapping transaction, because the code under test
    commits: `reindex_if_stale` owns its transaction (its advisory lock is
    transaction-scoped), `run_task` opens two concurrent sessions, and `_fail`
    rolls back before it writes. A SAVEPOINT-based fixture cannot represent any
    of that.

    Truncating *before* rather than after means a crashed test still leaves the
    next one a clean slate, and leaves its own rows behind to be inspected.
    """
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import async_sessionmaker

    async with db_engine.connect() as conn:
        await conn.execution_options(isolation_level="AUTOCOMMIT")
        await conn.execute(text(_truncate_statement()))

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session:
        yield session


@pytest.fixture
async def db_session_factory(db_engine, db_session):
    """A factory for code that opens its own sessions, sharing the truncated database.

    `run_task` takes a factory and opens two sessions from it, so a fixture that
    only handed out one session could not exercise it.
    """
    from sqlalchemy.ext.asyncio import async_sessionmaker

    return async_sessionmaker(db_engine, expire_on_commit=False)
