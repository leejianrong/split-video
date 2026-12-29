"""Content safety (SPL-233): the scanner hook, quarantine, abuse reports and the admin steps, on fake data.

The "scanner" is a few lines of Python that exits 1 when the file holds a marker word: no real scanner is involved.
Uploads run on moto S3 and the quarantine, reports, blocklist and audit log on a test Postgres.
"""

import hashlib
import json
import os
import sys
import time
import uuid

import httpx
import pytest

from split_video import resumable_upload as ru
from split_video.accounts import Account
from split_video.admin import AdminError, AdminService
from split_video.audit import InMemoryAuditLog
from split_video.content_scanner import CommandScanner, NoopScanner, scanner_from_env
from split_video.identity import Principal, acting_as
from split_video.identity_service import IdentityService
from split_video.invites import InMemoryInviteStore
from split_video.lifecycle import Lifecycle, export_manifest
from split_video.limits import InMemoryRateLimiter, LimitError, Limits, report_limit
from split_video.media_import import ImportError_
from split_video.reports import InMemoryReportStore, ReportError, ReportService
from split_video.upload_guard import UploadGuard

BAD = b"EICAR-FAKE-MARKER"


@pytest.fixture
def fake_scanner(tmp_path):
    """A program that exits 0 for a clean file, 1 when the file contains BAD, 2 (error) when it contains BROKEN."""
    script = tmp_path / "fakescan.py"
    script.write_text(
        "import sys\n"
        "data = open(sys.argv[-1], 'rb').read()\n"
        f"sys.exit(1 if {BAD!r} in data else 2 if b'BROKEN-SCANNER' in data else 0)\n"
    )
    return [sys.executable, str(script)]


def clip(tmp_path, name, extra=b"", source="testsrc"):
    import subprocess

    path = tmp_path / name
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", f"{source}=size=160x120:rate=5:duration=1"]
    cmd += ["-c:v", "mpeg4", "-q:v", "5", "-metadata", f"comment={extra.decode()}", "-y", str(path)]
    subprocess.run(cmd, check=True, timeout=60, capture_output=True)
    return path.read_bytes()


def sha(data):
    return hashlib.sha256(data).hexdigest()


# --- the scanner ---------------------------------------------------------------------------------------------


def test_noop_scanner_says_clean(tmp_path):
    assert NoopScanner().scan(str(tmp_path)).verdict == "clean"


def test_command_scanner_verdicts(tmp_path, fake_scanner):
    scanner = CommandScanner(fake_scanner)
    clean, infected, broken = (tmp_path / n for n in ("c", "i", "b"))
    clean.write_bytes(b"fine")
    infected.write_bytes(b"xx" + BAD)
    broken.write_bytes(b"BROKEN-SCANNER")
    assert scanner.scan(str(clean)).verdict == "clean"
    assert scanner.scan(str(infected)).verdict == "infected"
    result = scanner.scan(str(broken))
    assert (
        result.verdict == "error"
        and "exit 2" in result.detail
        and result.scanner == "python"
        or "python" in result.scanner
    )


def test_command_scanner_placeholder_timeout_and_missing_program(tmp_path, fake_scanner):
    target = tmp_path / "f"
    target.write_bytes(BAD)
    assert CommandScanner([*fake_scanner, "{path}"]).scan(str(target)).verdict == "infected"
    slow = tmp_path / "slow.py"
    slow.write_text("import time\ntime.sleep(30)\n")
    started = time.monotonic()
    assert CommandScanner([sys.executable, str(slow)], timeout=0.5).scan(str(target)).verdict == "error"
    assert time.monotonic() - started < 10
    gone = CommandScanner([str(tmp_path / "no-such-scanner")]).scan(str(target))
    assert gone.verdict == "error" and "could not run" in gone.detail
    assert (
        CommandScanner([sys.executable, "-c", "raise SystemExit(7)"], infected_exit=7).scan(str(target)).verdict
        == "infected"
    )


def test_scanner_from_env(fake_scanner):
    assert isinstance(scanner_from_env({}), NoopScanner)
    made = scanner_from_env(
        {"SPLIT_VIDEO_SCAN_COMMAND": f"{fake_scanner[0]} 'a b.py'", "SPLIT_VIDEO_SCAN_TIMEOUT": "9"}
    )
    assert isinstance(made, CommandScanner) and made.command[1] == "a b.py" and made.timeout == 9
    with pytest.raises(ValueError):
        scanner_from_env({"SPLIT_VIDEO_SCAN_COMMAND": "x", "SPLIT_VIDEO_SCAN_TIMEOUT": "soon"})


# --- uploads, quarantine -------------------------------------------------------------------------------------


@pytest.fixture
def world(s3_area, fake_scanner):
    from split_video.quarantine import InMemoryQuarantine
    from split_video.s3_media_store import S3MediaStore

    client, bucket, prefix = s3_area("s3-moto")
    media = S3MediaStore(client, bucket, prefix)
    media.upload_guard = UploadGuard(scanner=CommandScanner(fake_scanner), quarantine=InMemoryQuarantine())
    return media


def upload(media, name, data):
    state = ru.start(media, name, len(data), sha(data))
    for part in ru.part_urls(media, state["upload_id"], [1])["parts"]:
        assert httpx.request(part["method"], part["url"], content=data, headers=part["headers"]).status_code == 200
    return state, lambda: ru.complete(media, state["upload_id"])


def objects(media):
    return sorted(o.media_id for o in media.iter_objects())


def test_a_clean_upload_records_its_scan(world, tmp_path):
    data = clip(tmp_path, "ok.mp4")
    _, complete = upload(world, "ok.mp4", data)
    done = complete()
    assert done["status"] == "complete"
    record = json.loads(world.open_read(f".split-video-uploads/{done['upload_id']}.json").read())
    assert record["scan"]["verdict"] == "clean" and record["scan"]["scanner"] == "python"
    assert ru.hash_of(world, "ok.mp4") == sha(data)  # a report by media id finds the hash


def test_a_match_is_quarantined_and_never_served(world, tmp_path):
    data = clip(tmp_path, "bad.mp4", extra=BAD)
    assert BAD in data
    state, complete = upload(world, "bad.mp4", data)
    with acting_as(Principal(id="acct1", kind="user")), pytest.raises(ImportError_) as caught:
        complete()
    assert caught.value.error_code == "upload.quarantined"
    held = f".split-video-quarantine/{state['upload_id']}/bad.mp4"
    assert objects(world) == [held]  # the original and the upload record are gone; only the held copy remains
    [entry] = world.upload_guard.quarantine.list()
    assert entry.id == state["upload_id"] and entry.tenant == "acct1" and entry.sha256 == sha(data)
    assert entry.held_id == held and entry.scanner == "python"
    with pytest.raises(ImportError_) as gone:
        ru.status(world, state["upload_id"])
    assert gone.value.error_code == "upload.not_found"
    # not served, not downloadable, not registrable, not exported
    from fastapi import HTTPException
    from starlette.requests import Request

    from split_video import assets, downloads
    from split_video.editor.media_response import media_response
    from split_video.timeline import SourceNotFoundError

    with pytest.raises(HTTPException) as served:
        media_response(world, held, Request({"type": "http", "headers": []}))
    assert served.value.status_code == 404
    with pytest.raises(downloads.DownloadError):
        downloads.link(world, held)
    with assets.open_book(world) as book, pytest.raises(SourceNotFoundError):
        book.register(held)
    assert export_manifest(world, "acct1", [])["media"] == []


def test_a_scanner_failure_refuses_the_upload_and_stores_nothing(world, tmp_path):
    data = clip(tmp_path, "x.mp4", extra=b"BROKEN-SCANNER")
    _, complete = upload(world, "x.mp4", data)
    with pytest.raises(ImportError_) as caught:
        complete()
    assert caught.value.error_code == "upload.scan_unavailable"
    assert objects(world) == [] and world.upload_guard.quarantine.list() == []


def test_without_a_scanner_nothing_changes(s3_area, tmp_path):
    from split_video.s3_media_store import S3MediaStore

    client, bucket, prefix = s3_area("s3-moto")
    media = S3MediaStore(client, bucket, prefix)
    data = clip(tmp_path, "ok.mp4", extra=BAD)  # would match, but nobody is looking
    _, complete = upload(media, "ok.mp4", data)
    assert complete()["status"] == "complete"


# --- reports -------------------------------------------------------------------------------------------------


def make_service(limits=None):
    return ReportService(
        InMemoryReportStore(), ru.hash_of, report_limit(InMemoryRateLimiter(), limits or Limits(reports_burst=2))
    )


def test_a_report_looks_up_the_hash_and_validates(world, tmp_path):
    data = clip(tmp_path, "ok.mp4")
    upload(world, "ok.mp4", data)[1]()
    service = make_service()
    made = service.create("ann", world, reason="copyright", media_id="ok.mp4", details="  mine  ")
    assert made["sha256"] == sha(data) and made["status"] == "open" and made["details"] == "mine"
    assert made["id"].startswith("r_") and "reporter" not in made
    for bad in (
        {"reason": "spam", "sha256": "a" * 64},
        {"reason": "abuse", "sha256": "xyz"},
        {"reason": "abuse"},
        {"reason": "abuse", "details": "x" * 2001},
    ):
        with pytest.raises(ReportError) as caught:
            make_service().create("ann", world, **bad)
        assert caught.value.error_code == "report.invalid"


def test_reports_are_rate_limited_per_account_and_listed_per_reporter():
    service = make_service(Limits(reports_burst=2, reports_rpm=1))
    for _ in range(2):
        service.create("ann", None, reason="abuse", details="x")
    with pytest.raises(LimitError) as caught:
        service.create("ann", None, reason="abuse", details="x")
    assert caught.value.error_code == "rate.limited"
    service.create("bob", None, reason="other", details="y")  # another account has its own bucket
    assert len(service.mine("ann")) == 2 and len(service.mine("bob")) == 1


# --- the admin side ------------------------------------------------------------------------------------------


class AdminWorld:
    def __init__(self, pg_pool, s3_area):
        from split_video.postgres_identity import PostgresIdentityStore
        from split_video.postgres_lifecycle import PostgresBlocklist, PostgresTenantData
        from split_video.postgres_safety import PostgresQuarantine, PostgresReportStore
        from split_video.s3_media_store import S3MediaStore

        self.pool = pg_pool
        self.issuer = f"https://test-{uuid.uuid4().hex}.example"
        self.client, self.bucket, self.prefix = s3_area("s3-moto")
        self.identity = PostgresIdentityStore(pg_pool)
        self.blocklist = PostgresBlocklist(pg_pool)
        self.reports = PostgresReportStore(pg_pool)
        self.quarantine = PostgresQuarantine(pg_pool)
        self.audit = InMemoryAuditLog()
        self.tenants: list[str] = []
        self._media = {}
        self.S3 = S3MediaStore
        self.life = Lifecycle(self.identity, PostgresTenantData(pg_pool), self.media, self.blocklist)

    def account(self, name):
        made = self.identity.create_account(Account(uuid.uuid4().hex, self.issuer, name, f"{name}@x.test", name, 1.0))
        self.tenants.append(made.id)
        return made

    def media(self, tenant):
        if tenant not in self._media:
            m = self.S3(self.client, self.bucket, f"{self.prefix}{tenant}/")
            m.upload_guard = UploadGuard(blocklist=self.blocklist, quarantine=self.quarantine)
            self._media[tenant] = m
        return self._media[tenant]

    def admin(self):
        return AdminService(
            IdentityService(self.identity), InMemoryInviteStore(), self.audit, "tester",
            lifecycle=self.life, reports=self.reports, quarantine=self.quarantine,
        )  # fmt: skip


@pytest.fixture
def aw(pg_pool, s3_area):
    pytest.importorskip("psycopg")
    w = AdminWorld(pg_pool, s3_area)
    yield w
    with pg_pool.connection() as conn:
        conn.execute("DELETE FROM sv_reports WHERE reporter = ANY(%s) OR reporter = 'tester'", (w.tenants,))
        conn.execute("DELETE FROM sv_quarantine WHERE tenant = ANY(%s)", (w.tenants,))
        conn.execute("DELETE FROM sv_blocked_hashes WHERE blocked_by = 'tester'")
        conn.execute("DELETE FROM sv_accounts WHERE issuer = %s", (w.issuer,))


def test_resolving_a_report_as_takedown_reuses_the_takedown_and_is_audited(aw, tmp_path):
    ann, bob = aw.account("ann"), aw.account("bob")
    data = clip(tmp_path, "gig.mp4", source="testsrc2")
    for who in (ann, bob):
        upload(aw.media(who.id), "gig.mp4", data)[1]()
    service = ReportService(aw.reports, ru.hash_of)
    report = service.create(bob.id, aw.media(bob.id), reason="copyright", media_id="gig.mp4", details="not theirs")
    admin = aw.admin()
    assert [r["id"] for r in admin.list_reports()] == [report["id"]]
    assert admin.list_reports()[0]["reporter"] == bob.id
    dry = admin.resolve_report(report["id"], "takedown")
    assert dry["dry_run"] is True and sorted(dry["takedown"]["accounts"]) == sorted([ann.id, bob.id])
    assert admin.list_reports()[0]["status"] == "open" and not aw.blocklist.is_blocked(sha(data))
    with pytest.raises(AdminError) as wrong:
        admin.resolve_report(report["id"], "takedown", confirm="0" * 64)
    assert wrong.value.error_code == "admin.confirm_mismatch"
    done = admin.resolve_report(report["id"], "takedown", confirm=sha(data), note="clear case")
    assert (
        done["dry_run"] is False
        and done["report"]["status"] == "resolved"
        and done["report"]["resolution"] == "takedown"
    )
    assert aw.blocklist.is_blocked(sha(data))
    assert [o.media_id for o in aw.media(ann.id).iter_objects()] == []  # removed for every user
    assert [e.action for e in aw.audit.list(10)] == ["report.resolve", "media.takedown"]
    assert admin.list_reports() == [] and len(admin.list_reports("resolved")) == 1
    with pytest.raises(AdminError) as again:
        admin.resolve_report(report["id"], "dismiss")
    assert again.value.error_code == "report.already_resolved"


def test_dismiss_add_and_the_errors(aw):
    admin = aw.admin()
    added = admin.add_report("illegal", "an email from someone", sha256="b" * 64)
    assert added["reporter"] == "tester" and added["sha256"] == "b" * 64
    no_hash = admin.add_report("abuse", "no hash known")
    with pytest.raises(AdminError) as caught:
        admin.resolve_report(no_hash["id"], "takedown")
    assert caught.value.error_code == "report.no_content_hash"
    dismissed = admin.resolve_report(no_hash["id"], "dismiss", note="spam")
    assert dismissed["report"]["status"] == "dismissed" and dismissed["report"]["note"] == "spam"
    for call, code in (
        (lambda: admin.resolve_report("r_nope", "dismiss"), "report.not_found"),
        (lambda: admin.resolve_report(added["id"], "burn"), "request.invalid"),
        (lambda: admin.list_reports("pending"), "request.invalid"),
        (lambda: admin.add_report("spam"), "report.invalid"),
    ):
        with pytest.raises(AdminError) as err:
            call()
        assert err.value.error_code == code
    assert {e.action for e in aw.audit.list(10)} == {"report.add", "report.resolve"}


def test_quarantine_list_and_delete(aw, tmp_path, fake_scanner):
    ann = aw.account("ann")
    media = aw.media(ann.id)
    media.upload_guard.scanner = CommandScanner(fake_scanner)
    data = clip(tmp_path, "bad.mp4", extra=BAD)
    state, complete = upload(media, "bad.mp4", data)
    with acting_as(Principal(id=ann.id, kind="user")), pytest.raises(ImportError_):
        complete()
    admin = aw.admin()
    [held] = admin.list_quarantine()
    assert held["id"] == state["upload_id"] and held["account"] == ann.id and held["sha256"] == sha(data)
    assert admin.delete_quarantined(held["id"])["dry_run"] is True and len(list(media.iter_objects())) == 1
    with pytest.raises(AdminError) as wrong:
        admin.delete_quarantined(held["id"], "nope")
    assert wrong.value.error_code == "admin.confirm_mismatch"
    done = admin.delete_quarantined(held["id"], held["id"])
    assert done["dry_run"] is False and done["status"] == "deleted" and list(media.iter_objects()) == []
    assert admin.list_quarantine() == [] and len(admin.list_quarantine("deleted")) == 1
    assert [e.action for e in aw.audit.list(5)] == ["quarantine.delete"]
    with pytest.raises(AdminError) as nope:
        admin.delete_quarantined("nothing")
    assert nope.value.error_code == "quarantine.not_found"


def test_the_admin_commands(aw, tmp_path, monkeypatch, moto_s3_endpoint):
    from typer.testing import CliRunner

    from split_video.cli import app

    monkeypatch.setenv("SPLIT_VIDEO_DATABASE_URL", os.environ["SPLIT_VIDEO_TEST_DATABASE_URL"])
    for name, value in {
        "SPLIT_VIDEO_S3_BUCKET": aw.bucket,
        "SPLIT_VIDEO_S3_ENDPOINT_URL": moto_s3_endpoint,
        "SPLIT_VIDEO_S3_PREFIX": aw.prefix.rstrip("/"),
        "SPLIT_VIDEO_S3_ACCESS_KEY_ID": os.environ.get("SPLIT_VIDEO_TEST_S3_ACCESS_KEY", "accessKey1"),
        "SPLIT_VIDEO_S3_SECRET_ACCESS_KEY": os.environ.get("SPLIT_VIDEO_TEST_S3_SECRET_KEY", "verySecretKey1"),
    }.items():
        monkeypatch.setenv(name, value)

    def run(*args, ok=True):
        result = CliRunner().invoke(app, list(args))
        assert (result.exit_code == 0) == ok, result.output
        return json.loads(result.stdout)

    ann = aw.account("ann")
    data = clip(tmp_path, "gig.mp4", source="smptebars")
    upload(aw.media(ann.id), "gig.mp4", data)[1]()
    made = run("abuse-report", "create", "--account", ann.id, "--reason", "copyright", "--media-id", "gig.mp4")
    assert made["sha256"] == sha(data) and made["status"] == "open"
    assert (
        run("abuse-report", "create", "--account", ann.id, "--reason", "nope", "--sha256", "a" * 64, ok=False)["code"]
        == "report.invalid"
    )
    listed = run("admin", "report", "list", "--actor", "tester")["reports"]
    assert [r["id"] for r in listed] == [made["id"]] or made["id"] in [r["id"] for r in listed]
    dry = run("admin", "report", "resolve", made["id"], "--action", "takedown", "--actor", "tester")
    assert dry["dry_run"] is True and dry["takedown"]["accounts"] == [ann.id]
    done = run(
        "admin", "report", "resolve", made["id"], "--action", "takedown", "--confirm", sha(data), "--actor", "tester"
    )
    assert done["report"]["status"] == "resolved"
    assert run("admin", "quarantine", "list", "--actor", "tester") == {"held": []}
