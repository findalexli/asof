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
