import subprocess

import pytest


def _make_clip(path, specs):
    """Build a small video+audio clip by concatenating lavfi tone/silence segments.

    `specs` is a list of (kind, duration) where kind is "tone" or "silence".
    """
    inputs = []
    filter_parts = []
    for i, (kind, duration) in enumerate(specs):
        if kind == "tone":
            inputs += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={duration}"]
        else:
            inputs += ["-f", "lavfi", "-i", f"anullsrc=duration={duration}"]
        filter_parts.append(f"[{i}:a]")
    inputs += ["-f", "lavfi", "-i", f"color=c=black:size=320x240:duration={sum(d for _, d in specs)}"]
    video_index = len(specs)

    concat_filter = "".join(filter_parts) + f"concat=n={len(specs)}:v=0:a=1[aout]"

    cmd = [
        "ffmpeg",
        "-y",
        *inputs,
        "-filter_complex",
        concat_filter,
        "-map",
        f"{video_index}:v",
        "-map",
        "[aout]",
        "-shortest",
        "-c:v",
        "libx264",
        "-g",
        "25",
        "-keyint_min",
        "25",
        "-c:a",
        "aac",
        str(path),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


@pytest.fixture
def three_songs_clip(tmp_path):
    path = tmp_path / "three_songs.mp4"
    _make_clip(
        path,
        [
            ("tone", 5),
            ("silence", 3),
            ("tone", 5),
            ("silence", 3),
            ("tone", 5),
        ],
    )
    return path


@pytest.fixture
def quiet_bridge_clip(tmp_path):
    # One song with a brief quiet bridge in the middle that dips below
    # threshold but is too short to count as a real gap between songs.
    path = tmp_path / "quiet_bridge.mp4"
    _make_clip(
        path,
        [
            ("tone", 5),
            ("silence", 0.5),
            ("tone", 5),
        ],
    )
    return path


@pytest.fixture
def leading_trailing_silence_clip(tmp_path):
    path = tmp_path / "leading_trailing.mp4"
    _make_clip(
        path,
        [
            ("silence", 2),
            ("tone", 5),
            ("silence", 3),
            ("tone", 5),
            ("silence", 2),
        ],
    )
    return path


@pytest.fixture
def two_songs_clip(tmp_path):
    # Shorter than `three_songs_clip` and in the same directory, so tests can
    # open both from one browse root.
    path = tmp_path / "two_songs.mp4"
    _make_clip(path, [("tone", 4), ("silence", 3), ("tone", 4)])
    return path


# --- hosted identity: a fake OIDC provider and an app that signs people in through it --------------------------------

HOSTED_ORIGIN = "https://sv.test"


@pytest.fixture
def idp():
    from fake_oidc import FakeProvider

    return FakeProvider()


@pytest.fixture
def hosted(idp):
    """`HostedAuth` over an in-memory identity store; ann, bob and cat@example.test may sign up, nobody else."""
    from split_video.accounts import EmailAllowList, InMemoryIdentityStore
    from split_video.audit import InMemoryAuditLog
    from split_video.editor.identity_auth import HostedAuth
    from split_video.identity_service import IdentityService
    from split_video.invites import InMemoryInviteStore, InviteGate
    from split_video.shares import InMemoryShareStore, ShareService

    invites = InMemoryInviteStore()
    gate = EmailAllowList(["ann@example.test", "bob@example.test", "cat@example.test"])
    service = IdentityService(InMemoryIdentityStore(), InviteGate(gate, invites))
    return HostedAuth(
        service,
        idp.client(),
        b"x" * 32,
        origin=HOSTED_ORIGIN,
        default_return="/app/",
        invites=invites,
        audit=InMemoryAuditLog(),
        shares=ShareService(InMemoryShareStore(), service),
    )


def hosted_defaults():
    from split_video.editor.schemas import StateParams

    return StateParams(silence_threshold=-35.0, min_silence_duration=2.0, min_song_length=2.0, padding=0.15)


@pytest.fixture
def hosted_client(tmp_path, hosted):
    from fastapi.testclient import TestClient

    from split_video.editor.app import create_app

    app = create_app(tmp_path, hosted_defaults(), identity=hosted)
    return TestClient(app, base_url=HOSTED_ORIGIN, follow_redirects=False)
