"""Moving projects between sidecar files and the Postgres store: the documents travel unchanged (public formats), and
the Postgres-specific behaviour (tenants, the schema, revisions across store instances)."""

import json

import pytest
from typer.testing import CliRunner

from split_video import timeline
from split_video.cli import app
from split_video.errors import RevisionConflictError
from split_video.local_store import LocalProjectStore
from split_video.store import SavedSegment
from split_video.timeline import ProjectExistsError


def _sidecars(root):
    """Every JSON file under root (sidecars and undo logs), parsed, keyed by relative path; locks are not data."""
    return {
        p.relative_to(root).as_posix(): json.loads(p.read_text())
        for p in sorted(root.rglob("*.json"))
        if ".split-video-locks" not in p.parts
    }


@pytest.fixture
def workspace(tmp_path):
    """A workspace with every kind of project: a legacy split, a video's own timeline, two named timelines."""
    root = tmp_path / "ws"
    (root / "sub").mkdir(parents=True)
    (root / "gig.mp4").write_bytes(b"x")
    (root / "sub" / "song.mp4").write_bytes(b"x")
    store = LocalProjectStore(root)
    store.save_split("gig.mp4", [SavedSegment(0.0, 5.0, label="intro")])
    store.save_split("sub/song.mp4", [SavedSegment(1.0, 2.0)])
    store.update_video_timeline("sub/song.mp4", lambda p: p or timeline.empty_project())
    store.create_timeline("show")
    store.update_timeline("show", lambda p: p, label="Touch")
    store.update_timeline("show", lambda p: p, label="Touch again")
    store.create_timeline("empty")
    return root


def test_export_documents_classify_the_sidecars(workspace):
    docs = {(d.kind, d.project_id): d for d in LocalProjectStore(workspace).export_documents()}
    assert set(docs) == {
        ("split", "gig.mp4"),
        ("split", "sub/song.mp4"),
        ("video", "sub/song.mp4"),
        ("timeline", "show"),
        ("timeline", "empty"),
    }
    assert docs[("timeline", "show")].data["revision"] == 2
    assert docs[("timeline", "show")].history is not None
    assert docs[("timeline", "empty")].history is None


def test_files_to_postgres_and_back_gives_the_same_files(workspace, tmp_path, make_project_store):
    pg = make_project_store("postgres")
    assert pg.import_documents(LocalProjectStore(workspace).export_documents()) == 5
    assert pg.list_timelines() == ["empty", "show"]
    assert pg.load_timeline("show").revision == 2
    assert pg.history_state("timeline", "show").undo_label == "Touch again"

    out = tmp_path / "out"
    out.mkdir()
    LocalProjectStore(out).import_documents(pg.export_documents())
    before, after = _sidecars(workspace), _sidecars(out)
    assert after == before  # the same public documents and undo logs, key for key


def test_an_imported_project_continues_its_revisions_and_undo(workspace, make_project_store):
    pg = make_project_store("postgres")
    pg.import_documents(LocalProjectStore(workspace).export_documents())
    assert pg.update_timeline("show", lambda p: p, base_revision=2, label="Third").revision == 3
    with pytest.raises(RevisionConflictError):
        pg.update_timeline("show", lambda p: p, base_revision=2)
    assert pg.load_split_versioned("gig.mp4").value == [SavedSegment(0.0, 5.0, label="intro")]
    assert pg.load_video_timeline("sub/song.mp4").revision == 2  # its own, after the legacy split's 1


def test_import_refuses_to_replace_unless_asked_and_then_never_lowers_a_revision(workspace, make_project_store):
    pg = make_project_store("postgres")
    local = LocalProjectStore(workspace)
    pg.import_documents(local.export_documents())
    for _ in range(3):
        pg.update_timeline("show", lambda p: p)  # the database is now at revision 5, the files at 2
    with pytest.raises(ProjectExistsError):
        pg.import_documents(local.export_documents())
    assert pg.load_timeline("show").revision == 5  # nothing was written
    pg.import_documents(local.export_documents(), overwrite=True)
    assert pg.load_timeline("show").revision == 6  # the files' content, as a revision a stale client still conflicts on


def test_local_import_refuses_to_overwrite_files(workspace):
    local = LocalProjectStore(workspace)
    with pytest.raises(ProjectExistsError):
        local.import_documents(local.export_documents())
    assert local.import_documents(local.export_documents(), overwrite=True) == 5


def test_tenants_cannot_see_each_others_projects(make_project_store, pg_pool):
    from split_video.postgres_store import PostgresProjectStore

    mine = make_project_store("postgres")
    theirs = PostgresProjectStore(pg_pool, mine._tenant + "-other")
    try:
        mine.create_timeline("secret")
        mine.save_split("v.mp4", [SavedSegment(0.0, 1.0)])
        assert theirs.list_timelines() == [] and not theirs.timeline_exists("secret")
        assert theirs.load_split("v.mp4") is None and theirs.peek_revisions(["v.mp4"]) == {("split", "v.mp4"): 0}
        theirs.create_timeline("secret")  # the same name is a different project
        assert next(iter(theirs.export_documents())).project_id == "secret"
        assert len(list(mine.export_documents())) == 2
    finally:
        with pg_pool.connection() as conn:
            conn.execute("DELETE FROM sv_projects WHERE tenant = %s", (theirs._tenant,))


def test_a_second_store_instance_sees_commits_and_conflicts_like_another_server_replica(make_project_store, pg_pool):
    from split_video.postgres_store import PostgresProjectStore

    a = make_project_store("postgres")
    b = PostgresProjectStore(pg_pool, a._tenant)
    a.create_timeline("t")
    assert b.timeline_exists("t")
    b.update_timeline("t", lambda p: p)
    with pytest.raises(RevisionConflictError) as caught:
        a.save_timeline("t", timeline.empty_project(), base_revision=0)
    assert (caught.value.current, caught.value.base) == (1, 0)


def test_migrate_is_repeatable(pg_pool):
    from split_video.postgres_store import MIGRATIONS, migrate

    assert migrate(pg_pool) == migrate(pg_pool) == len(MIGRATIONS)


def test_a_change_may_read_the_store_without_taking_a_second_connection(make_project_store):
    pg = make_project_store("postgres")
    pg.create_timeline("t")
    seen = []
    pg.update_timeline("t", lambda p: (seen.append(pg.load_timeline("t").revision), p)[1])
    assert seen == [0]


def test_the_db_commands_move_projects(workspace, tmp_path, monkeypatch, make_project_store, pg_pool):
    import os

    pg = make_project_store("postgres")
    monkeypatch.setenv("SPLIT_VIDEO_DATABASE_URL", os.environ["SPLIT_VIDEO_TEST_DATABASE_URL"])
    runner = CliRunner()
    result = runner.invoke(app, ["db", "import", str(workspace), "--tenant", pg._tenant, "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == {"imported": 5, "tenant": pg._tenant}
    assert runner.invoke(app, ["db", "import", str(workspace), "--tenant", pg._tenant]).exit_code != 0  # exists
    out = tmp_path / "exported"
    out.mkdir()
    result = runner.invoke(app, ["db", "export", str(out), "--tenant", pg._tenant, "--json"])
    assert result.exit_code == 0, result.output
    assert _sidecars(out) == _sidecars(workspace)


def test_the_db_commands_need_the_connection_string_from_the_environment(tmp_path, monkeypatch):
    monkeypatch.delenv("SPLIT_VIDEO_DATABASE_URL", raising=False)
    pytest.importorskip("psycopg_pool", reason="the hosted extra is not installed")
    result = CliRunner().invoke(app, ["db", "migrate"])
    assert result.exit_code != 0 and "SPLIT_VIDEO_DATABASE_URL" in result.output
