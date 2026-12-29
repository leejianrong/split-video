"""The static privacy and terms pages the sign-in screen links to are rendered from docs/hosted (SPL-234)."""

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _script():
    spec = importlib.util.spec_from_file_location("export_legal", ROOT / "scripts" / "export_legal.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_committed_pages_match_the_markdown():
    assert _script().main(["--check"]) == 0, "run `python scripts/export_legal.py`"


def test_both_documents_carry_the_draft_banner_and_the_pages_keep_it():
    script = _script()
    for name in script.PAGES:
        assert "DRAFT for legal review" in (ROOT / "docs" / "hosted" / f"{name}.md").read_text()
        assert "DRAFT for legal review" in script.render(name)


def test_the_retention_numbers_are_the_ones_the_code_uses():
    from split_video.lifecycle import CLOSED_DAYS, DERIVED_DAYS, RENDER_DAYS, TRASH_DAYS

    text = (ROOT / "docs" / "hosted" / "privacy.md").read_text()
    assert (RENDER_DAYS, DERIVED_DAYS, CLOSED_DAYS, TRASH_DAYS) == (30, 30, 30, 7)
    assert "**30 days**" in text and "**7 days in the trash**" in text and "**30 days after you close it**" in text
