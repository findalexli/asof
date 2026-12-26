from datetime import UTC, datetime

import pytest
from asof._engine import PartWriter, seal
from asof.api import create_app
from asof.config import Settings
from fastapi.testclient import TestClient


def at(*ymd):
    return int(datetime(*ymd, tzinfo=UTC).timestamp())


@pytest.fixture
def api(tmp_path):
    w = PartWriter(tmp_path / "corpus", "2024", "test")
    w.add(
        [
            ("https://a.com/fed", "# Fed weighs rate cut\n\nThe Fed may cut rates.", at(2024, 9, 1), None),
            ("https://a.com/fed", "# Fed cuts rates\n\nThe Fed cut rates.", at(2024, 9, 18), None),
            *((f"https://b.com/{i}", f"Fed rates note {i}.", at(2024, 8, 1), None) for i in range(5)),
        ]
    )
    w.finish()
    seal(tmp_path / "corpus")
    settings = Settings(_env_file=None, data_dir=tmp_path, api_keys=["k"], rate_limit_per_min=20)
    with TestClient(create_app(settings), headers={"authorization": "Bearer k"}) as client:
        yield client


def test_search(api):
    def titles(cutoff):
        body = {"query": "Fed rates", "snapshot_as_of": cutoff}
        return [r["title"] for r in api.post("/v1/search", json=body).json()["results"]]

    before, after = titles("2024-09-11T00:00:00Z"), titles("2024-09-19T00:00:00Z")
    assert "Fed weighs rate cut" in before and "Fed cuts rates" not in before
    assert "Fed cuts rates" in after and "Fed weighs rate cut" not in after
    assert len(before) == 3  # one from a.com, and at most two of the five from b.com


def test_each_story_is_shown_once(tmp_path):
    def page(url, headline, *day):
        return f"https://{url}", f"# {headline}\n\nThe Fed cut rates.", at(2024, *day), None

    story, column = "Fed cuts rates by half a point", "Fed rates today: what to know"
    long = "Fed cuts rates for the first time in four years, by half"  # only its first ten words are compared
    pages = [
        *(page(f"{s}.com/fed", f"{story} | {s}", 9, 18) for s in ("wabc", "wdef", "wghi")),
        page("wabc.com/again", f"{story} | wabc", 9, 18),  # a second address
        page("late.com/fed", story, 10, 18),  # a month later it is another story
        page("daily.com/1", column, 9, 1),
        page("daily.com/2", column, 9, 2),
        page("npr.com/long", long, 9, 19),
        page("station.com/long", f"{long} | WXYZ, Public Radio for the Whole of Northern Michigan", 9, 19),
        page("other.com/long", f"{long}: what economists say now", 9, 24),
    ]
    w = PartWriter(tmp_path / "corpus", "2024", "test")
    w.add(pages)
    w.finish()
    seal(tmp_path / "corpus")
    with TestClient(create_app(Settings(_env_file=None, data_dir=tmp_path, allow_anonymous=True))) as api:
        results = api.post("/v1/search", json={"query": "Fed cuts rates today"}).json()["results"]
    urls = {r["url"].removeprefix("https://") for r in results}
    assert len(results) == 6 and {"late.com/fed", "daily.com/1", "daily.com/2", "other.com/long"} < urls


def test_searching_without_a_corpus_says_so(tmp_path):
    with TestClient(create_app(Settings(_env_file=None, data_dir=tmp_path, allow_anonymous=True))) as api:
        reply = api.post("/v1/search", json={"query": "rates"})
    assert reply.status_code == 503 and "asof ingest" in reply.json()["detail"]


def test_long_headlines_are_cut(tmp_path):
    w = PartWriter(tmp_path / "corpus", "2024", "test")
    w.add([("https://a.com/x", "# " + "rates " * 900, at(2024, 9, 1), None)])
    w.finish()
    seal(tmp_path / "corpus")
    with TestClient(create_app(Settings(_env_file=None, data_dir=tmp_path, allow_anonymous=True))) as api:
        result = api.post("/v1/search", json={"query": "rates"}).json()["results"][0]
    assert len(result["title"]) == 300 and result["snippet"].startswith("rates")


def test_fetch_reads_the_corpus_before_asking_anyone(api, monkeypatch):
    asked = []

    async def lookup(self, archive, *_):
        asked.append(archive.name)

    monkeypatch.setattr("asof.fetch.Fetcher._lookup", lookup)
    body = {"urls": ["a.com/fed"], "snapshot_as_of": "2024-09-11T00:00:00Z"}
    page = api.post("/v1/fetch", json=body).json()["results"][0]
    assert "commoncrawl" not in asked and "wayback" not in asked
    assert page["status"] == "ok" and page["title"] == "Fed weighs rate cut"
    assert page["content"].endswith("may cut rates.") and page["capture_time"] == "2024-09-01T00:00:00Z"


@pytest.mark.parametrize("cutoff", ["2024-09-11", "2099-01-01T00:00:00Z", "soon"])
def test_bad_cutoffs_are_rejected(api, cutoff):
    assert api.post("/v1/search", json={"query": "x", "snapshot_as_of": cutoff}).status_code == 400


def test_a_misspelled_date_is_an_error_and_not_a_search_of_today(api):
    late = {"as_of": "2024-09-11T00:00:00Z"}
    assert api.post("/v1/search", json={"query": "x"} | late).status_code == 422
    assert api.post("/v1/fetch", json={"urls": ["a.com/fed"]} | late).status_code == 422


def test_keys_and_rate_limit(api):
    assert api.get("/v1/stats", headers={"authorization": "Bearer wrong"}).status_code == 401
    assert api.get("/healthz", headers={"authorization": ""}).status_code == 200
    assert api.get("/v1/stats").json()["pages"] == 7
    codes = [api.get("/v1/stats").status_code for _ in range(25)]
    assert codes[0] == 200 and codes[-1] == 429


def test_refuses_to_start_open(tmp_path):
    with pytest.raises(SystemExit):
        create_app(Settings(_env_file=None, data_dir=tmp_path))


def test_strict_leaves_out_pages_that_mention_later_dates(tmp_path):
    late = "It happened on October 1, 2025. Then on October 2, 2025 it ended."
    w = PartWriter(tmp_path / "corpus", "2024", "test")
    w.add([(f"https://a{i}.com", f"rates {late if i < 40 else ''}", at(2024, 9, 1), None) for i in range(60)])
    w.finish()
    seal(tmp_path / "corpus")
    with TestClient(create_app(Settings(_env_file=None, data_dir=tmp_path, allow_anonymous=True))) as api:
        body = {"query": "rates", "snapshot_as_of": "2024-09-11T00:00:00Z", "max_results": 20, "strict": True}
        results = api.post("/v1/search", json=body).json()["results"]
    assert len(results) == 20 and not any(r["leak_signals"]["suspicious"] for r in results)


def test_an_agent_cannot_see_past_the_date_in_the_address(api):
    def ask(date, method, **params):
        body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        headers = {"accept": "application/json, text/event-stream", "mcp-protocol-version": "2025-06-18"}
        return api.post(f"/mcp/{date}", json=body, headers=headers)

    def call(date, name, **arguments):
        return ask(date, "tools/call", name=name, arguments=arguments).json()["result"]["content"][0]["text"]

    before, after = "2024-09-11T00:00:00Z", "2024-09-19T00:00:00Z"
    tools = ask(before, "tools/list").json()["result"]["tools"]
    assert [t["name"] for t in tools] == ["search", "read"]
    assert not any("date" in p or "time" in p for t in tools for p in t["inputSchema"]["properties"])

    assert "Fed weighs rate cut" in call(before, "search", query="Fed rates")
    assert "Fed cuts rates" not in call(before, "search", query="Fed rates")
    assert "may cut rates" in call(before, "read", url="https://a.com/fed")
    assert "The Fed cut rates" in call(after, "read", url="https://a.com/fed")
    assert "Nothing found" in call("2024-01-01T00:00:00Z", "search", query="Fed rates")
    assert "Fed weighs rate cut" in call(before, "search", query="Fed rates", days=30)
    assert "Nothing found" in call("2025-09-11T00:00:00Z", "search", query="Fed rates", days=30)

    blocked = call(f"{before}?without=polymarket,May%20Cut", "search", query="Fed rates")
    assert "Fed rates note" in blocked and "Fed weighs rate cut" not in blocked
    assert "blocked" in call(f"{before}?without=may%20cut", "read", url="https://a.com/fed")
    assert "Fed weighs rate cut" in call(f"{before}?without=polymarket", "search", query="Fed rates")

    assert ask("yesterday", "tools/list").status_code == 400
    assert api.post(f"/mcp/{before}", json={}, headers={"authorization": "Bearer wrong"}).status_code == 401
