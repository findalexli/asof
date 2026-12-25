import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "forecast"))
import score
import site_data

import forecast


def said(tool, given, text):
    call = {"type": "tool_use", "id": "1", "name": tool, "input": given}
    answer = {"type": "tool_result", "tool_use_id": "1", "content": [{"type": "text", "text": text}]}
    return [
        {"type": "assistant", "message": {"content": [call]}},
        {"type": "user", "message": {"content": [answer]}},
    ]


PAGE = (
    "Fed weighs rate cut\nhttps://a.com/fed\nsaved 2026-11-16T09:30, published 2026-11-16\nThe Fed may cut."
)


def test_what_the_model_saw_is_recorded():
    seen = forecast.read_and_searched(
        said("mcp__asof__search", {"query": "fed"}, PAGE)
        + said("mcp__asof__read", {"url": "https://a.com/fed"}, PAGE),
        "2026-11-17T00:00:00+00:00",
    )
    page = {"title": "Fed weighs rate cut", "url": "https://a.com/fed", "saved": "2026-11-16T09:30"}
    assert seen == {"searches": [{"query": "fed", "pages": [page]}], "opened": ["https://a.com/fed"]}


def test_a_page_from_after_the_date_stops_the_run():
    with pytest.raises(AssertionError, match="was shown as of"):
        forecast.read_and_searched(
            said("mcp__asof__search", {"query": "fed"}, PAGE), "2026-11-16T00:00:00+00:00"
        )


def test_a_page_with_betting_odds_stops_the_run():
    odds = PAGE + " Polymarket puts it at 84%."
    with pytest.raises(AssertionError, match="betting odds"):
        forecast.read_and_searched(said("mcp__asof__read", {"url": "u"}, odds), "2026-11-17T00:00:00+00:00")


def test_scores():
    rows = [
        {"id": "a", "topic": "x", "outcome": 1, "search": 0.9, "memory": 0.5, "market": 0.8},
        {"id": "b", "topic": "y", "outcome": 0, "search": 0.3, "memory": 0.5, "market": 0.2},
    ]
    t = score.table(rows, ["memory", "search", "market"])
    assert t["memory"]["brier"] == 0.25 and t["memory"]["interval"] == [0.25, 0.25]
    assert t["search"]["brier"] == pytest.approx((0.01 + 0.09) / 2)
    assert t["search minus market"]["brier"] == pytest.approx(0.05 - 0.04)
    assert t["search"]["right_side"] == 1
    assert score.calibration(rows, "search") == [
        {"said": 0.3, "happened": 0, "n": 1},
        {"said": 0.9, "happened": 1, "n": 1},
    ]


def test_reasons_that_repeat_their_source_are_found(tmp_path):
    text = "The governor said on Thursday that prices were still rising too quickly and that she would act again."
    file = tmp_path / "t.jsonl"
    file.write_text("\n".join(map(json.dumps, said("mcp__asof__read", {"url": "u"}, text))))
    assert site_data.copied(
        "She said prices were still rising too quickly and that she would act again soon.", file
    )
    assert not site_data.copied(
        "The governor worries about prices, which makes another step likely this winter.", file
    )


def test_headlines_lose_the_name_of_the_site():
    assert site_data.headline("Fed raises rates | Example News") == "Fed raises rates"
