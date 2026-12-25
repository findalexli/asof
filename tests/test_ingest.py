import numpy as np
import pytest
from asof.ingest import batches, months_in

DAY = 86400


def test_months():
    assert months_in("2024-01") == ["2024-01"]
    assert months_in("2023-11:2024-02") == ["2023-11", "2023-12", "2024-01", "2024-02"]
    for bad in ("2024-1", "2024-01:bad", "2024-13", "2024-02:2024-01"):
        with pytest.raises(SystemExit):
            months_in(bad)


def test_a_sample_is_not_taken_for_the_month(tmp_path, monkeypatch):
    pytest.importorskip("pyarrow")
    from asof import ingest
    from asof._engine import Corpus
    from asof.config import Settings
    from asof.ingest import atlantic

    rows = [(f"https://a.com/{i}", f"page {i}", 10, None) for i in range(30)]
    monkeypatch.setattr(atlantic, "rows", lambda month, ahead: iter(rows))
    settings = Settings(_env_file=None, data_dir=tmp_path, text_dir=tmp_path / "slow")
    for limit, want in ((5, ("2024-01-sample", 5)), (None, ("2024-01", 30))):
        ingest.ingest(settings, "2024-01", "atlantic-cc", limit, 1)
        assert [p[:2] for p in Corpus(tmp_path / "corpus", tmp_path / "slow").parts] == [want]


def test_batches_stop_at_the_limit():
    assert [len(b) for b in batches(iter([()] * 10), 4)] == [4]
    assert [len(b) for b in batches(iter([()] * 10), None)] == [10]


def test_dates_come_from_the_earliest_record_of_a_url(tmp_path):
    from asof.ingest.dates import Dates, entries, merge, save

    urls = [f"https://site{i}.com/{i}" for i in range(5000)]
    save(tmp_path / "a.npy", entries((u, "2024-03-05") for u in urls))
    save(
        tmp_path / "b.npy",
        entries([(u, "2024-03-01T10:00:00") for u in urls[:10]] + [(urls[20], "not a date")]),
    )
    merge([tmp_path / "a.npy", tmp_path / "b.npy"], tmp_path / "dates.bin")
    known = np.datetime64("2024-03-05").astype(int) * DAY
    rows = [(u, "", 0, None) for u in [urls[3], urls[20], urls[4999], "https://other.com"]]
    rows.append((urls[3], "", 0, 123))
    got = [r[3] for r in Dates(tmp_path).fill(rows)]
    assert got == [known - 4 * DAY, known, known, None, 123]


def test_atlantic_url_dates():
    atlantic = pytest.importorskip("asof.ingest.atlantic")
    assert atlantic.url_date("https://a.com/2024/02/29/x") == np.datetime64("2024-02-29").astype(int) * DAY
    assert atlantic.url_date("https://a.com/2024/02/31/x") is None
    assert atlantic.next_month("2023-12") == "2024-01"


def page(body, lang="en", title="Fed raises rates<!-- --> - Example"):
    head = f"""<title>{title}</title><script type="application/ld+json">{{"datePublished": "2026-11-05T14:00:00Z"}}</script>"""
    return f"<html lang={lang}><head>{head}</head><body><nav>Home Sport</nav><article>{body}</article></body></html>".encode()


ENGLISH = """<p>The central bank raised its main interest rate on Thursday, as most economists had expected. Analysts
said the move could slow lending to small firms through the winter, though unions welcomed it. The governor told
reporters that prices were still rising too quickly and that she would not rule out another step in December.</p>"""
ITALIAN = """<p>La banca centrale ha alzato il tasso di interesse, come previsto dalla maggior parte degli economisti.
Secondo gli analisti la decisione potrebbe rallentare i prestiti alle piccole imprese durante l'inverno, mentre i
sindacati l'hanno accolta con favore. La governatrice ha detto ai giornalisti che i prezzi crescono ancora.</p>"""


def test_ccnews_keeps_english_articles():
    pytest.importorskip("resiliparse")
    from asof.ingest.ccnews import page_text

    text, published = page_text(page(ENGLISH))
    assert text.startswith("# Fed raises rates - Example\n\nThe central bank")
    assert published == int(np.datetime64("2026-11-05T14:00").astype("datetime64[s]").astype(int))
    assert page_text(page(ENGLISH, lang="it")) is None
    assert page_text(page(ITALIAN)) is None  # declared English, but is not
    assert page_text(page("<p>Too short.</p>")) is None


def test_ccnews_reads_each_file_once(tmp_path, monkeypatch):
    pytest.importorskip("resiliparse")
    import io

    from asof.ingest import ccnews
    from warcio.statusandheaders import StatusAndHeaders
    from warcio.warcwriter import WARCWriter

    def warc(url, status):
        f = io.BytesIO()
        w = WARCWriter(f, gzip=True)
        http = StatusAndHeaders(status, [("Content-Type", "text/html")], protocol="HTTP/1.1")
        w.write_record(
            w.create_warc_record(
                url,
                "response",
                payload=io.BytesIO(page(ENGLISH)),
                http_headers=http,
                warc_headers_dict={"WARC-Date": "2026-11-05T15:30:00Z"},
            )
        )
        return f.getvalue()

    files = {
        "a/CC-NEWS-20261101-1.warc.gz": warc("https://a.com/1", "200 OK"),
        "a/CC-NEWS-20261102-2.warc.gz": warc("https://a.com/2", "404 Not Found"),
        "a/CC-NEWS-20261103-3.warc.gz": warc("https://a.com/3", "200 OK"),
    }
    asked = []

    def download(url, f):
        asked.append(url)
        f.write(files[url.removeprefix(ccnews.SITE)])
        f.flush()

    monkeypatch.setattr(ccnews, "listing", lambda month: list(files))
    monkeypatch.setattr(ccnews, "download", download)
    saved = int(np.datetime64("2026-11-05T15:30").astype("datetime64[s]").astype(int))
    for _ in range(2):
        assert [(r[0], r[2]) for r in ccnews.rows("2026-11", tmp_path)] == [
            ("https://a.com/1", saved),
            ("https://a.com/3", saved),
        ]
    assert len(asked) == 3
    assert [r[0] for r in ccnews.rows("2026-11", tmp_path, every=3)] == ["https://a.com/1"]
    assert [r[0] for r in ccnews.rows("2026-11", tmp_path, since="2026-11-02")] == ["https://a.com/3"]
