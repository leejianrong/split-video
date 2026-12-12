"""Redact the confirmed secret findings of a recording in a timeline project, as one undoable edit.

`apply_confirmed` reads the asset's findings (`secret_scan.load`), turns the CONFIRMED ones into `add_redaction` ops
(`redactions.from_findings`) and applies them with `edit_ops.apply_ops`: one revision, one undo step, all or none, with a
dry run. A flagged or dismissed finding is never redacted, so a human decision always comes first. The result is the
`apply_ops` result plus `redacted`: `{asset, count, by_kind, pad, finding_revision}`.
"""

from __future__ import annotations

from typing import Any

from split_video import assets, edit_ops, redactions, secret_scan
from split_video.media_store import MediaStore
from split_video.store import ProjectStore


def apply_confirmed(
    media: MediaStore,
    store: ProjectStore,
    name: str,
    asset: str,
    *,
    pad: float = redactions.DEFAULT_PAD,
    region: dict[str, Any] | None = None,
    screen_kind: str = "blur",
    spoken: str = "mute",
    dry_run: bool = False,
    base_revision: int | None = None,
    target: edit_ops.OpsTarget | None = None,
) -> dict[str, Any]:
    """Apply the confirmed findings of library asset `asset` to timeline project `name`. `region` is `{x, y, w, h}`
    (fractions of the frame) for the picture redactions; the text scan knows when a secret was on screen, not where,
    so the default is the whole frame. `RuleViolation` for a bad pad or kind, `SecretScanError` when nothing is confirmed, `edit_ops.OpsInvalidError` /
    `RevisionConflictError` as for `apply_ops`."""
    doc = secret_scan.load(media, assets.get_asset(media, asset).id)
    ops = redactions.from_findings(doc, pad=pad, region=region, screen_kind=screen_kind, spoken=spoken)
    by_kind: dict[str, int] = {}
    for op in ops:
        by_kind[op["kind"]] = by_kind.get(op["kind"], 0) + 1
    if not ops:
        raise secret_scan.SecretScanError(
            f"asset {doc['asset']} has no confirmed findings to redact; review them first (review_secrets, status confirmed)"
        )
    result = edit_ops.apply_ops(
        media,
        store,
        {"schema_version": 1, "project": name, "ops": ops},
        dry_run=dry_run,
        base_revision=base_revision,
        target=target,
    )
    result["redacted"] = {
        "asset": doc["asset"],
        "count": len(ops),
        "by_kind": by_kind,
        "pad": pad,
        "finding_revision": doc["revision"],
    }
    return result
