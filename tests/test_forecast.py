import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "forecast"))
import questions
import score
import site_data
from asof.search import headline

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


def question(id, topic, outcome, prices, settled="2026-12-02T00:00:00+00:00"):
    ask = [{"at": f"2026-11-{17 + 7 * i}T00:00:00+00:00", "market": p} for i, p in enumerate(prices)]
    row = {
        "id": id,
        "topic": topic,
        "outcome": outcome,
        "ask": ask,
        "opened": "2026-10-20",
        "ends": "2026-12-01",
    }
    return row | {"settled": settled if outcome is not None else None}


def answer(id, day, search, probability):
    return {"id": id, "at": f"2026-11-{day}T00:00:00+00:00", "search": search, "probability": probability}


def test_runs_then_dates_then_questions_are_averaged():
    asked = [question("a", "x", 1, [0.8, 0.9]), question("b", "y", 0, [0.2])]
    results = [
        *(answer("a", 17, True, 0.9), answer("a", 17, True, 0.5), answer("a", 24, True, 1.0)),
        *(answer("a", 17, False, 0.5), answer("a", 24, False, 0.5)),
        *(answer("b", 17, True, 0.3), answer("b", 17, False, 0.5)),
    ]
    rows, missing = score.collect(asked, results)
    assert set(missing.values()) == {0} and [r["ahead"] for r in rows] == [14, 7, 14]
    assert rows[0]["loss"]["search"] == pytest.approx((0.01 + 0.25) / 2)  # each run, not the average answer
    t = score.table(score.by_question(rows))
    assert t["questions"] == t["stories"] == 2
    assert t["memory"]["brier"] == 0.25 and t["memory"]["interval"] == [0.25, 0.25]
    assert t["search"]["brier"] == pytest.approx(((0.13 + 0) / 2 + 0.09) / 2, abs=1e-4)
    assert t["search minus market"]["brier"] == pytest.approx((0.065 + 0.09 - 0.025 - 0.04) / 2, abs=1e-4)


def test_answers_given_after_the_end_test_memory():
    late = answer("a", 17, False, 0.9) | {"at": "2026-12-25T00:00:00+00:00"}
    asked = [question("a", "x", 1, [0.8])]
    assert score.after_the_end(asked, [late, answer("a", 17, False, 0.2)])["brier"] == pytest.approx(0.01)
    assert not score.after_the_end(asked, [answer("a", 17, False, 0.2)])


def test_what_cannot_be_scored_is_counted():
    asked = [
        question("a", "x", None, [0.8]),
        question("b", "y", 0, [None]),
        question("c", "z", 0, [0.4, 0.3]),
    ]
    results = [answer(i, 17, s, 0.5) for i in "abc" for s in (True, False)]
    rows, missing = score.collect(asked, results)
    assert [r["id"] for r in rows] == ["c"]
    assert missing == {"not settled": 1, "no market price": 1, "not answered": 1}


def test_questions_of_one_story_count_as_one():
    values, together, apart = [1.0] * 8 + [0.0] * 8, ["x"] * 8 + ["y"] * 8, [str(i) for i in range(16)]
    assert score.interval(values, together) == [0, 1]
    low, high = score.interval(values, apart)
    assert 0.2 < low < high < 0.8
    assert score.flips([1.0] * 12, apart[:12]) < 0.01 and score.flips([1.0] * 12, ["x"] * 12) == 1


def test_calibration():
    assert score.calibration([(0.3, 0), (0.9, 1), (1.0, 0)]) == [
        {"said": 0.3, "happened": 0, "n": 1},
        {"said": 0.95, "happened": 0.5, "n": 2},
    ]


def test_one_question_per_event_and_few_per_story():
    def q(id, event, price):
        return {
            "id": id,
            "url": event,
            "topic": "war",
            "ends": "2026-12-01T00:00:00",
            "ask": [{"market": price}],
        }

    candidates = [q("1", "a", 0.9), q("2", "a", 0.6), q("3", "b", 0.3), q("4", "c", 0.2), q("5", "d", 0.97)]
    assert [r["id"] for r in questions.pick(candidates, [], 4)] == ["2", "3", "4"]
    assert [r["id"] for r in questions.pick(candidates, [], 2)] == ["2", "3"]
    assert [r["id"] for r in questions.pick(candidates, [q("9", "b", 0.5)], 2)] == ["2"]


def test_stories():
    assert (
        questions.story("Will PP win the most seats in Jaén?", "Spain General Election: Jaén")
        == "Spanish election"
    )
    assert (
        questions.story("Will the unemployment rate be 4.5%?", "November Unemployment Rate") == "US economy"
    )
    assert (
        questions.story("Will Geolier compete?", "Sanremo 2027 Participants") == "Sanremo 2027 Participants"
    )


def test_reasons_that_repeat_their_source_are_found(tmp_path):
    text = "The governor said on Thursday that prices were still rising too quickly and that she would act again."
    file = tmp_path / "t.jsonl"
    file.write_text("\n".join(map(json.dumps, said("mcp__asof__read", {"url": "u"}, text))))
    assert site_data.copied(
        "She said prices were still rising too quickly and that she would act again soon.", [file]
    )
    assert not site_data.copied(
        "The governor worries about prices, which makes another step likely this winter.", [file]
    )


def test_headlines_lose_the_name_of_the_site():
    assert headline("Fed raises rates | Example News") == "Fed raises rates"


def test_a_smoothed_price_uses_only_the_days_before():
    day = 86_400
    asked = {"at": "1970-01-11T00:00:00+00:00", "market": 0.9}
    curve = [[7 * day, 0.0], [9.5 * day, 0.4], [10 * day, 0.6], [10.5 * day, 1.0]]
    questions = [{"id": "1", "curve": curve, "ask": [asked]}, {"id": "2", "ask": [asked]}]
    (one, two), changed = score.smoothed(questions, 1)
    assert one["ask"][0]["market"] == 0.5 and two["ask"][0]["market"] == 0.9 and changed == 1
    assert asked["market"] == 0.9


def test_the_published_numbers_are_the_measured_ones():
    scores = {name: site_data.score(name) for name in ("test", "dates", "remembered")}

    def find(name, start):
        return next(v for k, v in scores[name].items() if k.startswith(start))

    def written(*summaries):
        return [f"{abs(x):.3f}" for s in summaries for x in (s["brier"], *s["interval"])]

    main, week = find("test", "main"), find("test", "market price averaged over a week")
    news = written(main["search minus memory"])
    each = written(main["memory"], main["search"], main["market"])
    rest = written(main["search minus market"])
    rest += [written(find("dates", f"date {i},")["search minus memory"])[0] for i in (1, 2, 3)]
    rest += [written(s)[0] for s in (week["search minus market"], main["memory"], main["search"])]
    rest += [written(find("remembered", "first date")[who])[0] for who in ("memory", "market")]
    pages = {
        "docs/index.html": news + rest,
        "README.md": news + each,
        "forecast/README.md": news + each + rest,
    }
    for page, numbers in pages.items():
        text = (Path(__file__).parent.parent / page).read_text()
        assert not [n for n in numbers if n not in text], page
