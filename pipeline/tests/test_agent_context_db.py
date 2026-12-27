"""The agent's search tool against Postgres: its own repository only, on a session closed before files are read."""

import uuid

import pytest
from pipeline_support import seed_task, write
from repolace_pipeline.agent_context import make_search
from repolace_shared.db.models import CodeChunk, RegisteredRepo

pytestmark = [pytest.mark.anyio, pytest.mark.db, pytest.mark.usefixtures("embedder")]

SOURCE = "def parse_config(path):\n    return {}\n"


async def test_a_search_returns_this_repositorys_code_and_closes_its_session(
    db_session, db_session_factory, tmp_path, embedder
):
    task = await seed_task(db_session)
    mine = await db_session.get(RegisteredRepo, task.repo_id)
    other = RegisteredRepo(
        id=uuid.uuid4(), installation_id=mine.installation_id, github_repo_id=100, owner="acme", name="other",
        full_name="acme/other", default_branch="main", private=True,
    )
    db_session.add(other)
    await db_session.flush()
    for repo_id, path in ((mine.id, "src/app.py"), (other.id, "secret/app.py")):
        db_session.add(
            CodeChunk(
                repo_id=repo_id, file_path=path, chunk_type="function", symbol_name="parse_config", start_line=1,
                end_line=2, content=SOURCE, commit_sha="a" * 40, embedding=embedder.embed_texts([SOURCE])[0],
            )
        )
    await db_session.commit()
    write(tmp_path / "src" / "app.py", SOURCE)
    opened = []

    def factory():
        opened.append(db_session_factory())
        return opened[-1]

    search = make_search(factory, mine.id, tmp_path, strategy="truncate", max_lines=50)
    hits = await search("parse_config", 8)

    assert [h.file_path for h in hits] == ["src/app.py"]
    assert "def parse_config" in hits[0].snippet
    assert len(opened) == 1 and not opened[0].in_transaction()
    assert await search("  ", 8) == () and len(opened) == 1, "a blank query costs no session"
