import math
import random
import re

import pytest
from asof._engine import Corpus, PartWriter, recency, seal, site

DAY = 86400


def build(path, parts):
    """parts: {name: [(url, text, saved)]}"""
    for name, rows in parts.items():
        w = PartWriter(path, name, "test")
        for i in range(0, len(rows), 700):
            w.add([(url, text, saved, None) for url, text, saved in rows[i : i + 700]])
        w.finish()
    seal(path)
    return Corpus(path)


def texts(corpus, query, day):
    return [p.text for p in corpus.search(query, day * DAY)]


def test_search_returns_the_version_visible_at_the_cutoff(tmp_path):
    url = "https://example.com/election"
    corpus = build(
        tmp_path,
        {
            "2024-01": [(url, "election campaign begins", 1 * DAY), (url, "election polls tighten", 5 * DAY)],
            "2024-02": [(url, "election winner declared", 40 * DAY)],
        },
    )
    assert {t: texts(corpus, "election", t) for t in (0, 1, 4, 5, 39, 40)} == {
        0: [],
        1: ["election campaign begins"],
        4: ["election campaign begins"],
        5: ["election polls tighten"],
        39: ["election polls tighten"],
        40: ["election winner declared"],
    }
    assert corpus.get(url, 0) is None
    assert corpus.get("http://www.example.com/election/#top", 39 * DAY).text == "election polls tighten"
    assert corpus.search("winner", 39 * DAY) == []


@pytest.mark.parametrize("parts", ["aaa", "aba", "abc"])
def test_a_page_that_changes_back_is_seen_to_change_back(tmp_path, parts):
    """Whichever parts the three versions are in."""
    rows = {}
    for part, (text, day) in zip(parts, [("story A", 1), ("story B", 5), ("story A", 9)], strict=True):
        rows.setdefault(part, []).append(("https://example.com/", text, day * DAY))
    corpus = build(tmp_path, rows)
    assert [corpus.get("https://example.com", t * DAY).text for t in (2, 6, 10)] == [
        "story A",
        "story B",
        "story A",
    ]
    assert [texts(corpus, "story", t) for t in (2, 6, 10)] == [["story A"], ["story B"], ["story A"]]


def test_the_same_copy_is_kept_once(tmp_path):
    copy = ("https://example.com/", "same", DAY)
    assert len(build(tmp_path, {"1": [copy, copy, ("https://www.example.com", "same", DAY)]})) == 1


# A slow, obvious version of the engine to compare with.


class Model:
    def __init__(self, parts):
        self.copies = {}
        for name in sorted(parts):
            for url, text, saved in parts[name]:
                self.copies[url, saved] = text

    def search(self, terms, cutoff):
        """{(url, saved): score} of every page found."""
        saved_by_then = [
            (url, saved, t.split()) for (url, saved), t in self.copies.items() if saved <= cutoff
        ]
        weight = {}
        for t in terms:
            n = sum(t in words for _, _, words in saved_by_then)
            weight[t] = math.log(1 + (len(saved_by_then) - n + 0.5) / (n + 0.5)) if n else 0
        current = {}
        for url, saved, words in sorted(saved_by_then, key=lambda c: c[1]):
            current[url] = (saved, words)
        found = {}
        for url, (saved, words) in current.items():
            length = 2 ** (round(16 * math.log2(len(words) + 1)) / 16) - 1
            penalty = 1.2 * (0.25 + 0.75 * length / 400)
            score = sum(weight[t] * words.count(t) / (words.count(t) + penalty) for t in terms)
            if score:
                found[url, saved] = score * recency(saved, cutoff)
        return found


def random_parts(rng, copies, sites, vocabulary, length):
    rows = {}
    while len(rows) < copies:
        url, saved = f"https://site{rng.randrange(sites)}.com/{rng.randrange(30)}", rng.randrange(1, 10**7)
        rows[url, saved] = " ".join(
            rng.choices(vocabulary, range(len(vocabulary), 0, -1), k=rng.randrange(1, length))
        )
    parts = {}
    for (url, saved), text in rows.items():
        parts.setdefault(f"part-{saved // 2_500_000}", []).append((url, text, saved))
    return parts


@pytest.mark.parametrize("copies, sites, length", [(3000, 60, 12), (12000, 300, 60), (300, 5, 400)])
def test_results_match_the_model(tmp_path, copies, sites, length):
    rng = random.Random(copies)
    vocabulary = [f"word{i}x" for i in range(40)]
    parts = random_parts(rng, copies, sites, vocabulary, length)
    corpus, model = build(tmp_path, parts), Model(parts)
    for _ in range(25):
        terms, cutoff = rng.sample(vocabulary, rng.randrange(1, 6)), rng.randrange(1, 10**7)
        want = model.search(terms, cutoff)
        got = corpus.search(" ".join(terms), cutoff, copies)
        assert {(p.url, p.saved) for p in got} == set(want)
        assert [p.score for p in got] == pytest.approx([want[p.url, p.saved] for p in got], rel=1e-5)
        assert [p.score for p in got] == pytest.approx(sorted(want.values(), reverse=True), rel=1e-5)


def test_skipping_never_changes_the_result(tmp_path):
    """A small search must return exactly what an exhaustive one puts first, with ages, sites and versions mixed."""
    rng = random.Random(5)
    vocabulary = [f"w{i}q" for i in range(400)]
    parts = {}
    for i in range(12_000):
        words = rng.choices(
            vocabulary, [1 / (j + 1) for j in range(400)], k=int(rng.lognormvariate(4, 1)) + 1
        )
        text = f"# {' '.join(rng.sample(words, min(5, len(words))))}\n\n{' '.join(words)}"
        url = f"https://a{int(rng.expovariate(0.02))}.com/{i % 9000}"
        part = rng.randrange(4)
        parts.setdefault(f"part{part}", []).append((url, text, (part * 200 + rng.randrange(200)) * DAY))
    corpus = build(tmp_path, parts)
    for _ in range(40):
        query, cutoff = " ".join(rng.sample(vocabulary, rng.randrange(1, 9))), rng.randrange(100, 900) * DAY
        full = [(p.url, p.score) for p in corpus.search(query, cutoff, 12_000)]
        for limit in (1, 10, 100):
            assert [(p.url, p.score) for p in corpus.search(query, cutoff, limit)] == full[:limit]
        seen, spread = {}, []
        for url, score in full:
            seen[site(url)] = seen.get(site(url), 0) + 1
            if seen[site(url)] <= 2:
                spread.append((url, score))
        assert [(p.url, p.score) for p in corpus.search(query, cutoff, 30, per_site=2)] == spread[:30]


def test_later_pages_do_not_change_earlier_results(tmp_path):
    """Neither in later months nor later in the same month."""
    early = [(f"https://a.com/{i}", f"bank rate story number{i}", DAY * (1 + i)) for i in range(20)]
    late = [(f"https://b.com/{i}", "rate rate rate", 21 * DAY + i) for i in range(500)]
    versions = {
        "alone": {"1": early},
        "same month": {"1": early + late},
        "next month": {"1": early, "2": late},
    }
    found = {}
    for name, parts in versions.items():
        hits = build(tmp_path / name, parts).search("bank rate", 20 * DAY, 50)
        found[name] = [(p.url, p.score) for p in hits]
    assert len(found["alone"]) == 20
    assert found["alone"] == found["same month"] == found["next month"]


def test_a_word_on_every_page_still_finds_them(tmp_path):
    corpus = build(tmp_path, {"1": [(f"https://a{i}.com", "quartz " * (i % 3 + 1), 1) for i in range(5000)]})
    assert len(corpus.search("quartz", 2, 6000)) == 5000


def test_pages_from_elsewhere_score_like_pages_in_the_corpus(tmp_path):
    rows = [
        (f"https://a.com/{i}", f"# Bank {i} the\n\nbank rate cut {'filler ' * i}", i * DAY)
        for i in range(1, 30)
    ]
    corpus = build(tmp_path, {"1": rows})
    hits = corpus.search("the bank rate", 40 * DAY, 30)
    again = corpus.score("the bank rate", 40 * DAY, [(h.text, h.saved) for h in hits])
    assert [s for s, _ in again] == [h.score for h in hits]


def test_sites(tmp_path):
    hosts = ["example.com", "news.example.com", "example.community", "notexample.com"]
    rows = [(f"https://{h}/{i}", f"same words {i}", 1) for h in hosts for i in range(5)]
    corpus = build(tmp_path, {"1": rows})
    for sites in (["example.com"], ["WWW.example.com", "news.example.com", "example.com"]):
        found = corpus.search("words", 2, 50, sites)
        assert {p.url.split("/")[2] for p in found} == {"example.com", "news.example.com"} and len(
            found
        ) == 10
    spread = corpus.search("words", 2, 50, per_site=2)
    assert len(spread) == 6  # example.com with its subdomain counts as one site


def test_headlines_and_stopwords(tmp_path):
    pages = {
        "a": "# The Who play\n\nA concert.",
        "b": "# Concert\n\nThe band who played.",
        "c": "# Tax\n\nThe Who, a band.",
    }
    corpus = build(tmp_path, {"1": [(f"https://{k}.com", text, 1) for k, text in pages.items()]})
    assert [p.title for p in corpus.search("The Who", 2)] == ["The Who play"]
    assert [p.title for p in corpus.search("the concert", 2)] == ["Concert", "The Who play"]
    assert corpus.search("?!", 2) == [] and corpus.search("absent", 2) == []


def test_months_appear_only_once_sealed(tmp_path):
    corpus = build(tmp_path, {"1": [("https://a.com", "old", 1)]})
    w = PartWriter(tmp_path, "2", "test")
    w.add([("https://a.com", "new", 5, None), ("https://b.com", "x", 9, 40 * DAY)])
    w.finish()
    assert len(Corpus(tmp_path)) == 1 and Corpus(tmp_path).get("https://a.com", 9).text == "old"
    assert seal(tmp_path) == 1
    corpus = Corpus(tmp_path)
    assert corpus.get("https://a.com", 9).text == "new" and corpus.get("https://a.com", 4).text == "old"
    assert corpus.get("https://b.com", 9).published is None  # "published" a month after it was saved
    with pytest.raises(RuntimeError, match="already in the corpus"):
        PartWriter(tmp_path, "2", "test")
    with pytest.raises(RuntimeError, match="no pages"):
        PartWriter(tmp_path, "3", "test").finish()
    with pytest.raises(RuntimeError, match="no corpus"):
        Corpus(tmp_path / "missing")


def test_text_can_live_on_another_disk(tmp_path):
    fast, slow = tmp_path / "fast", tmp_path / "slow"
    w = PartWriter(fast, "1", "test", slow)
    w.add([("https://a.com", "# Title\n\nréunion ✓", 1, None)])
    w.finish()
    seal(fast, slow)
    assert not list(fast.glob("*.zst"))
    page = Corpus(fast, slow).get("https://a.com", 2)
    assert (page.title, page.text) == ("Title", "# Title\n\nréunion ✓")


def test_mixed_up_or_damaged_files_are_noticed(tmp_path):
    for name in ("x", "y"):
        build(tmp_path / name, {"1": [("https://a.com", f"text {name}", 1)]})
    (tmp_path / "y/1.text.zst").replace(tmp_path / "x/1.text.zst")
    with pytest.raises(RuntimeError, match="damaged or from another build"):
        Corpus(tmp_path / "x").get("https://a.com", 2)
    (tmp_path / "y/1.index").replace(tmp_path / "x/1.index")
    with pytest.raises(RuntimeError, match="has changed since"):
        Corpus(tmp_path / "x")
    lifespans = tmp_path / "x/lifespans"
    lifespans.write_bytes(lifespans.read_bytes()[:-3])
    with pytest.raises(RuntimeError, match="damaged"):
        Corpus(tmp_path / "x")


def test_text_files_are_plain_zstd(tmp_path):
    zstd = pytest.importorskip("compression.zstd")
    rows = [(f"https://a.com/{i}", f"# Page {i}\n\nBody {i}.\n", 1) for i in range(100)]
    build(tmp_path, {"1": rows})
    text = zstd.decompress((tmp_path / "1.text.zst").read_bytes()).decode()
    assert sorted(re.findall(r"# Page (\d+)", text), key=int) == [str(i) for i in range(100)]
