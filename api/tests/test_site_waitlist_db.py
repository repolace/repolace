"""The waitlist insert against Postgres, as the role the site connects with in production."""

import re
import uuid
from pathlib import Path

import pytest
from repolace_api.site.waitlist import SqlWaitlistStore
from repolace_shared.db.models import WaitlistSignup
from sqlalchemy import event, select, text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

pytestmark = [pytest.mark.anyio, pytest.mark.db]

INIT_SQL = Path(__file__).resolve().parents[2] / "infra" / "aws" / "site-db" / "init.sql"


@pytest.fixture
async def site_factory(postgres_url, db_engine, db_session):
    """Sessions with exactly the grants `init.sql` gives the site, under a role name of this test's own."""
    role = f"waitlist_test_{uuid.uuid4().hex[:12]}"
    grants = re.findall(r"^GRANT .+;$", INIT_SQL.read_text(), re.MULTILINE)
    assert len(grants) == 2
    async with db_engine.begin() as conn:
        await conn.execute(text(f"CREATE ROLE {role} NOLOGIN"))
        for grant in grants:
            await conn.execute(text(grant.replace("repolace_site", role)))
    engine = create_async_engine(postgres_url, poolclass=NullPool)

    @event.listens_for(engine.sync_engine, "begin")
    def become_the_site(conn):
        conn.exec_driver_sql(f"SET LOCAL ROLE {role}")

    yield async_sessionmaker(engine)
    await engine.dispose()
    async with db_engine.begin() as conn:
        await conn.execute(text(f"DROP OWNED BY {role}"))
        await conn.execute(text(f"DROP ROLE {role}"))


async def test_a_signup_is_stored_once(site_factory, db_session):
    store = SqlWaitlistStore(site_factory)
    await store.add("ada@example.com")
    await store.add("ada@example.com")

    (row,) = (await db_session.scalars(select(WaitlistSignup))).all()
    assert (row.email, row.consent, row.source) == ("ada@example.com", True, "site")


async def test_the_site_cannot_read_the_list(site_factory):
    async with site_factory() as session:
        with pytest.raises(ProgrammingError, match="permission denied"):
            await session.execute(select(WaitlistSignup.email))
