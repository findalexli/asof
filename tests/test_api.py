import asyncio
from datetime import UTC, datetime

import pytest
from asof._engine import PartWriter, seal
from asof.api import create_app
from asof.config import Settings
from asof.fetch import Fetched
from asof.keenable import Found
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
    settings = Settings(
        _env_file=None, data_dir=tmp_path, api_keys=["k"], rate_limit_per_min=20, live_seconds=0.3
    )
    with TestClient(create_app(settings), headers={"authorization": "Bearer k"}) as client:
        yield client


def test_search(api):
    def titles(cutoff):
        body = {"query": "Fed rates", "snapshot_as_of": cutoff, "mode": "index"}
        return [r["title"] for r in api.post("/v1/search", json=body).json()["results"]]

    before, after = titles("2024-09-11T00:00:00Z"), titles("2024-09-19T00:00:00Z")
    assert "Fed weighs rate cut" in before and "Fed cuts rates" not in before
    assert "Fed cuts rates" in after and "Fed weighs rate cut" not in after
    assert len(before) == 3  # one from a.com, and at most two of the five from b.com


def test_hybrid_mixes_in_the_live_engine(api, monkeypatch):
    saved = datetime(2024, 9, 1, tzinfo=UTC)

    async def keenable(http, key, query, cutoff):
        return [
            Found(
                "https://c.com/new", "Powell", "A cut is likely, he says.", datetime(2024, 9, 10, tzinfo=UTC)
            ),
            Found("https://d.com/late", "Rates", "The Fed cut.", datetime(2024, 9, 18, tzinfo=UTC)),
            Found("https://a.com/fed", "Fed cuts rates", "The Fed cut.", datetime(2024, 9, 1, tzinfo=UTC)),
            Found(
                "https://e.com/dated-later", "Rates", "The Fed cut.", saved, datetime(2024, 9, 18, tzinfo=UTC)
            ),
        ]

    monkeypatch.setattr("asof.search.keenable", keenable)
    body = {"query": "Fed rates", "snapshot_as_of": "2024-09-11T00:00:00Z", "max_results": 9}
    results = api.post("/v1/search", json=body).json()["results"]
    found = {r["url"]: r for r in results}
    assert results[0]["url"] == "https://a.com/fed"  # in both lists
    assert results[0]["title"] == "Fed weighs rate cut"  # our copy, not the engine's text
    assert not found["https://c.com/new"]["verified"] and results[1]["url"] == "https://c.com/new"
    assert "https://d.com/late" not in found and "https://e.com/dated-later" not in found


def test_live_pages_that_load_slowly_keep_the_engines_text(api, monkeypatch):
    async def keenable(http, key, query, cutoff):
        saved = datetime(2024, 9, 10, tzinfo=UTC)
        return [
            Found("https://fast.com/", "Fast", "Old.", saved),
            Found("https://slow.com/", "Slow", "Old.", saved),
        ]

    async def fetch(self, url, cutoff):
        await asyncio.sleep(0 if "fast" in url else 60)
        return Fetched(url, "ok", final_url=url, title="Fast", content="New.")

    monkeypatch.setattr("asof.search.keenable", keenable)
    monkeypatch.setattr("asof.fetch.Fetcher.fetch", fetch)
    results = api.post("/v1/search", json={"query": "x", "max_content_chars": 99}).json()["results"]
    found = {r["url"]: (r["archive"], r["content"]) for r in results}
    assert found["https://fast.com/"] == ("live", "# Fast\n\nNew.")
    assert found["https://slow.com/"] == ("keenable", "# Slow\n\nOld.")


def test_long_headlines_are_cut(tmp_path):
    w = PartWriter(tmp_path / "corpus", "2024", "test")
    w.add([("https://a.com/x", "# " + "rates " * 900, at(2024, 9, 1), None)])
    w.finish()
    seal(tmp_path / "corpus")
    with TestClient(create_app(Settings(_env_file=None, data_dir=tmp_path, allow_anonymous=True))) as api:
        result = api.post("/v1/search", json={"query": "rates", "mode": "index"}).json()["results"][0]
    assert len(result["title"]) == 300 and result["snippet"].startswith("rates")


def test_fetch_reads_the_corpus(api):
    body = {"urls": ["a.com/fed"], "snapshot_as_of": "2024-09-11T00:00:00Z", "freshness": "fast"}
    page = api.post("/v1/fetch", json=body).json()["results"][0]
    assert page["status"] == "ok" and page["title"] == "Fed weighs rate cut"
    assert page["content"].endswith("may cut rates.") and page["capture_time"] == "2024-09-01T00:00:00Z"


@pytest.mark.parametrize("cutoff", ["2024-09-11", "2099-01-01T00:00:00Z", "soon"])
def test_bad_cutoffs_are_rejected(api, cutoff):
    assert api.post("/v1/search", json={"query": "x", "snapshot_as_of": cutoff}).status_code == 400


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
