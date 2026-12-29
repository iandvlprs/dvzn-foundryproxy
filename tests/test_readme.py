"""README.md stays navigable: every link in it goes somewhere."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
README = ROOT / "README.md"


def _without_code(text: str) -> list[str]:
    lines, in_code = [], False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            in_code = not in_code
            continue
        if not in_code:
            lines.append(line)
    return lines


def github_slug(heading: str) -> str:
    """The anchor GitHub gives a heading: lowercase, punctuation dropped, spaces to dashes."""
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", heading)  # [text](link) -> text
    text = text.strip().lower()
    text = re.sub(r"[^\w\- ]", "", text)
    return text.replace(" ", "-")


def anchors(text: str) -> set[str]:
    seen: dict[str, int] = {}
    out = set()
    for line in _without_code(text):
        m = re.match(r"#{1,6}\s+(.*)", line)
        if not m:
            continue
        slug = github_slug(m.group(1))
        n = seen.get(slug, 0)
        out.add(slug if n == 0 else f"{slug}-{n}")
        seen[slug] = n + 1
    return out


def links(text: str) -> list[str]:
    body = "\n".join(_without_code(text))
    body = re.sub(r"`[^`]*`", "", body)  # inline code isn't a link
    return re.findall(r"\]\(([^)\s]+)\)", body)


def test_slug_rules():
    assert github_slug("10. Signing in to Azure (AUTH_MODE)") == "10-signing-in-to-azure-auth_mode"
    assert github_slug("The launcher: scripts/run_local.py") == "the-launcher-scriptsrun_localpy"
    assert github_slug("12. Settings reference: .env") == "12-settings-reference-env"


def test_every_internal_link_has_a_heading():
    text = README.read_text(encoding="utf-8")
    have = anchors(text)
    missing = [link for link in links(text) if link.startswith("#") and link[1:] not in have]
    assert not missing, f"README links to headings that don't exist: {missing}"


def test_every_file_link_exists():
    text = README.read_text(encoding="utf-8")
    local = [link.split("#")[0] for link in links(text) if not re.match(r"[a-z]+:|#", link)]
    missing = [link for link in local if not (ROOT / link).exists()]
    assert not missing, f"README links to files that don't exist: {missing}"


def test_contents_lists_every_numbered_section_in_order():
    text = README.read_text(encoding="utf-8")
    sections = [github_slug(m) for m in re.findall(r"^## (\d+\. .*)$", text, flags=re.M)]
    contents = text.split("## Contents", 1)[1].split("\n---", 1)[0]
    listed = [link[1:] for link in re.findall(r"^\d+\. \[[^\]]*\]\((#[^)]+)\)", contents, flags=re.M)]
    assert sections and listed == sections
    numbers = [int(s.split("-", 1)[0]) for s in sections]
    assert numbers == list(range(1, len(numbers) + 1))
