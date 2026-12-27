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
    text = (DOCS / "index.html").read_text()
    for name, says in (("markets_no_cutoff", "{found} of {of} pages"), ("markets", "none of {of:,}")):
        summary = json.loads((DOCS.parent / f"eval/results/leaks_{name}.json").read_text())["summary"]
        pages = summary["pages_with_leak"]
        found = round(pages["percent"] * pages["of"] / 100)
        assert says.format(found=found, of=pages["of"]) in text
        assert found or name == "markets"


def test_the_request_at_the_top_returned_what_it_says():
    text = re.sub("</?mark>", "", (DOCS / "index.html").read_text())
    example = json.loads((DOCS / "data.json").read_text())["example"]
    first = example["asof"][0]
    for shown in (
        example["query"],
        f'"{example["cutoff"]}T00:00:00Z"',
        first["title"],
        first["capture_time"],
    ):
        assert shown in text


def test_every_id_is_used_once():
    ids = re.findall(r'\bid="([^"]+)"', (DOCS / "index.html").read_text())
    assert len(ids) == len(set(ids))
