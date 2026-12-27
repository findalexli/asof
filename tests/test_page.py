"""The project page in docs/."""

import hashlib
import json
import re
from pathlib import Path

DOCS = Path(__file__).parent.parent / "docs"


def test_a_changed_script_or_style_gets_a_new_address():
    """The web host keeps both for hours, so an old one would be served with a new page."""
    asked = dict(re.findall(r'"(page\.js|style\.css)\?(\w+)"', (DOCS / "index.html").read_text()))
    assert asked == {
        name: hashlib.sha256((DOCS / name).read_bytes()).hexdigest()[:8] for name in ("page.js", "style.css")
    }


def test_the_leaks_it_reports_are_the_measured_ones():
    text = (DOCS / "index.html").read_text().replace("&nbsp;", " ")
    for name, says in (
        ("markets_no_cutoff", "{found} of {of} pages"),
        ("markets", "none of {of:,} pages"),
        ("headlines", "{found} of {of} pages"),
    ):
        summary = json.loads((DOCS.parent / f"eval/results/leaks_{name}.json").read_text())["summary"]
        pages = summary["pages_with_leak"]
        found = round(pages["percent"] * pages["of"] / 100)
        assert says.format(found=found, of=pages["of"]) in text
        assert found or name == "markets"


def test_the_size_of_the_archive_is_the_same_everywhere():
    months = json.loads((DOCS / "data.json").read_text())["months"]
    assert months["from"] == "2016-08"
    size = f"{sum(months['pages']) / 1e6:.0f} million"
    for file in (DOCS / "index.html", DOCS.parent / "README.md"):
        assert f"{size} pages" in file.read_text()


def test_every_id_is_used_once():
    ids = re.findall(r'\bid="([^"]+)"', (DOCS / "index.html").read_text())
    assert len(ids) == len(set(ids))


def test_the_text_stays_small():
    """Large text came back three times. A size that is not listed here is refused."""
    declared = re.findall(r"font(?:-size)?:([^;}]*)", (DOCS / "style.css").read_text())
    sizes = {float(n) for value in declared for n in re.findall(r"([\d.]+)px", value)}
    assert sizes == {12, 13, 14, 16, 20, 24, 30}
    assert not re.search(r"font-size:[\d.]+(em|rem|vw|%)", " ".join(declared))
