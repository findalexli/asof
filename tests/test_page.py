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


def test_the_readme_describes_the_picture_it_shows():
    months = json.loads((DOCS / "data.json").read_text())["months"]
    until_july_2024 = (2024 - 2016) * 12 + 7 - 8
    assert months["from"] == "2016-08"
    seen, everything = sum(months["pages"][:until_july_2024]), sum(months["pages"])
    readme = (DOCS.parent / "README.md").read_text()
    assert f"{seen / 1e6:.0f} million pages were saved by then" in readme
    assert f"the {(everything - seen) / 1e6:.0f} million saved later" in readme
    assert f"{everything / 1e6:.0f} million" in readme


def test_every_id_is_used_once():
    ids = re.findall(r'\bid="([^"]+)"', (DOCS / "index.html").read_text())
    assert len(ids) == len(set(ids))
