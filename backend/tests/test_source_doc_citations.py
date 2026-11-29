"""Every document a source file cites exists.

Comments that point at a deleted spec send the reader nowhere; process-check
guards the docs' own links, this guards the code's.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SOURCES = [
    *(REPO / "backend" / "selko").rglob("*.py"),
    *(REPO / "frontend" / "src").rglob("*.js"),
    *(REPO / "frontend" / "src").rglob("*.svelte"),
    *(p for p in (REPO / "scripts").iterdir() if p.is_file()),
    *(p for p in (REPO / "script").iterdir() if p.is_file()),
]
CITATION = re.compile(r"\bdocs/[A-Za-z0-9_./-]*[A-Za-z0-9_-]\.md\b")


# Validates: SEL-695
def test_every_cited_document_exists():
    missing = sorted(
        f"{path.relative_to(REPO)}: {cited}"
        for path in SOURCES
        for cited in set(CITATION.findall(path.read_text(encoding="utf-8", errors="replace")))
        if "NNNN" not in cited and not (REPO / cited).is_file()  # NNNN: a template's placeholder
    )
    assert not missing, "citations of documents that do not exist:\n" + "\n".join(missing)
