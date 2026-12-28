"""Work as data (`SpecWork`), the handler registry and the worker's context, none of which needs Postgres."""

import re

import pytest
from typer.testing import CliRunner

from split_video.cli import app
from split_video.job_specs import HANDLERS, SpecWork, UnknownHandlerError, handler_for, register_handler
from split_video.job_worker import WorkerContext
from split_video.jobs import InProcessJobQueue, JobCancelledError


def test_spec_work_still_runs_on_the_in_process_queue():
    q = InProcessJobQueue(synchronous=True)
    job_id = q.submit("demo", SpecWork("demo", {"n": 2}, lambda ctx: {"double": 4}))
    assert q.result(job_id) == {"double": 4}


def test_register_handler_refuses_a_duplicate_and_unknown_names_say_so(monkeypatch):
    monkeypatch.setattr("split_video.job_specs.HANDLERS", dict(HANDLERS))
    register_handler("t-dup")(lambda env, payload: lambda ctx: 1)
    with pytest.raises(ValueError, match="already registered"):
        register_handler("t-dup")(lambda env, payload: lambda ctx: 2)
    assert handler_for("t-dup")
    with pytest.raises(UnknownHandlerError, match="t-missing"):
        handler_for("t-missing")


def test_worker_context_runs_cancel_callbacks_once_and_at_once_when_already_stopped():
    ctx = WorkerContext("j", total=10)
    calls = []
    remove = ctx.on_cancel(lambda: calls.append("a"))
    ctx.on_cancel(lambda: calls.append("b"))
    remove()
    ctx.progress(3, message="three")
    assert ctx.snapshot() == (3, 10, "three", None, True)
    assert ctx.snapshot()[-1] is False  # nothing changed since
    ctx.raise_if_cancelled()
    ctx.stop("cancelled")
    ctx.stop("timeout")
    assert calls == ["b"] and ctx.reason == "cancelled"
    ctx.on_cancel(lambda: calls.append("late"))
    assert calls == ["b", "late"]
    with pytest.raises(JobCancelledError):
        ctx.raise_if_cancelled()


def test_the_worker_command_exists_and_needs_a_database(monkeypatch):
    monkeypatch.delenv("SPLIT_VIDEO_DATABASE_URL", raising=False)
    runner = CliRunner()
    # CI renders colour, which splits option names with escape codes.
    help_text = re.sub(r"\x1b\[[0-9;]*m", "", runner.invoke(app, ["worker", "--help"]).output)
    assert "--concurrency" in help_text
    result = runner.invoke(app, ["worker"])
    assert result.exit_code != 0 and "SPLIT_VIDEO_DATABASE_URL" in result.output
    bad = runner.invoke(app, ["worker", "--kind-limit", "render"])
    assert bad.exit_code != 0 and "KIND=NUMBER" in bad.output
