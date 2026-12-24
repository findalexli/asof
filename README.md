# open-timetravel

Time travel for web search. Pick a past date and search the news as it stood that day: every result is a copy
of the page that had been saved by then.

Use it to test a forecasting agent on questions that are already settled, without it reading the answer.
[Try it in your browser](https://lishengzhi.com/open-timetravel/), or see
[how it compares](https://lishengzhi.com/open-timetravel/#others) with Perplexity Time Machine, Exa Snapshot,
Parallel Lookback, General Reasoning BackSearch and Epochal Time Portal.

[![A list of headlines about OpenAI. A red line marks November 17, 2023, and every headline saved after it is blacked out.](docs/og.png)](https://lishengzhi.com/open-timetravel/)

It covers ten years of news and runs on one desktop PC: 207 million pages in 256 GB, full text and search index
together. Finding the ten best takes the engine about 55 ms.

## Quick start

You need [uv](https://docs.astral.sh/uv/) and [Rust](https://rustup.rs). This indexes 20,000 news pages from
January 2024.

```bash
git clone https://github.com/findalexli/open-timetravel
cd open-timetravel
uv sync --extra ingest
uv run asof ingest 2024-01 --limit 20000
uv run asof search "Federal Reserve interest rates" --as-of 2024-01-10T00:00:00Z --mode index
```

`fetch` needs no corpus, because it reads public web archives:

```bash
uv run asof fetch https://en.wikipedia.org/wiki/ChatGPT --as-of 2022-12-08T00:00:00Z
```

## API

```bash
ASOF_ALLOW_ANONYMOUS=true uv run asof serve    # http://localhost:8080 also has a search page
curl localhost:8080/v1/search -H 'content-type: application/json' -d '{
  "query": "Federal Reserve interest rates",
  "snapshot_as_of": "2024-01-10T00:00:00Z",
  "mode": "index"
}'
```

`POST /v1/search`

| Field | Default | |
|---|---|---|
| `query` | | |
| `snapshot_as_of` | now | RFC 3339 time with a time zone |
| `mode` | `hybrid` | `index` searches only your corpus; `hybrid` adds a live search engine |
| `max_results` | 10 | up to 50 |
| `search_domain_filter` | | list of sites, subdomains included |
| `strict` | `false` | drop results that are unverified or mention later dates |
| `max_snippet_chars`, `max_content_chars` | 600, 0 | set the second to get page text with each result |

Each result has a `title`, `url`, `snippet`, `date` (published, if known), `capture_time` (when this copy was
saved), `archive` and `leak_signals` (dates after the cutoff found in the text). `verified` is false when only
the live search engine vouches for the date.

`POST /v1/fetch` takes up to 20 `urls` and a `snapshot_as_of`, and returns each page's last copy at that time
from your corpus, Common Crawl, the Wayback Machine, Arquivo.pt or Wikipedia's history. `"freshness": "fast"`
settles for the first archive that has one.

Set `ASOF_API_KEYS` and send `Authorization: Bearer <key>`. Settings are listed in
[config.py](python/asof/config.py).

## How the cutoff works

**Each copy has a lifespan.** News pages are edited after they are published. A copy is visible from the moment
it was saved until the next copy of the same URL was saved, so a search finds the text as it stood on the date.

**Later months stay closed.** The corpus is stored by month. A search opens the months up to its date, and only
months that had ended by then decide how rare a word is. Adding next month's news cannot change last month's
results.

**Redirects are not trusted.** Asked for a copy it can't show, the Wayback Machine redirects to the nearest
one, which may be from after the cutoff. Every hop is looked up again as of the date. If an archive can't be
reached, the answer is an error and not "no copy".

## How it is stored

A month is two files.

```
data/corpus/
  2024-09.index       word index, dictionary, URLs, dates        328 bytes a page
  2024-09.text.zst    the text of every page, as plain zstd      911 bytes a page
  lifespans           which months belong, and when copies were replaced
```

The full corpus is 206.6 million pages, August 2016 to October 2026. The engine finds and
reads the ten best results in 55 ms (90% finish within 98 ms), or 222 ms (441 ms) when the files have to come from disk. That is the
median of 100 searches, each with its own cutoff, on a 16-core PC that was busy with other work
([eval/speed.py](eval/speed.py)).

Through the API, with page text in the reply and several searches at a time, the median was 0.37 s from the corpus
alone and 1.4 to 1.6 s with live search on (`median_ms` in [eval/results](eval/results)).

`zstdcat 2024-09.text.zst` prints the month. The text can be on another, slower disk (`ASOF_TEXT_DIR`): only
the pages that are returned are read from it.

Most of the space is saved by order. Pages are sorted by URL with the host reversed (`com.example.news/...`), so
the pages of a site, which share menus and phrasing, compress together, and a site filter or a URL lookup is a
binary search. The word index is written for this one job: lists of pages in blocks of 128, packed at whatever
width makes the block smallest, each with the most it could add to a score. A search skips the blocks that can't
matter. Before that, this project used [Tantivy](https://github.com/quickwit-oss/tantivy), which is excellent and
does much more than we needed.

| | |
|---|---|
| [src/part.rs](src/part.rs) | the two files of a month |
| [src/postings.rs](src/postings.rs), [src/codec.rs](src/codec.rs) | word lists |
| [src/search.rs](src/search.rs) | finding the best pages |
| [src/corpus.rs](src/corpus.rs) | lifespans, looking up a URL |
| [src/writer.rs](src/writer.rs) | building a month |
| [python/asof/search.py](python/asof/search.py) | combining the corpus, live search and an optional reranker |
| [python/asof/fetch.py](python/asof/fetch.py) | reading a URL as of a date |
| [python/asof/archives/](python/asof/archives) | one small client per archive |
| [tests/test_engine.py](tests/test_engine.py) | the claims above, checked against a slow and obvious model |

## Does it leak?

| | Pages with a leak | 95% interval |
|---|---|---|
| Prediction markets, corpus only | 0 of 1,000 | 0 to 0.38% |
| Prediction markets, corpus and live search | 0 of 1,000 | 0 to 0.38% |
| News headlines, corpus and live search | 2 of 1,000 | 0.05 to 0.73% |
| Prediction markets, no cutoff | 249 of 300 | 78 to 87% |

[eval/leaks.py](eval/leaks.py) searches 100 settled prediction markets as of a week before they closed, and 100
news headlines as of two days before the article was saved. A language model then reads every page that comes back
and flags anything nobody could have known yet. The last row runs 30 of the markets without a cutoff, to show that
the judge catches leaks when they are there. The live search engine refused 5 of the 230 requests in the last three
rows, so those searches used the corpus alone.

One of the two flagged pages is a real leak: text from the live search engine that is newer than the date the
engine gives it. The other is a typo. A page saved in January 2019 says "late 2019", and
[so does the Wayback Machine's copy](https://web.archive.org/web/20190203005133/https://www.kenya-today.com/news/breaking-hon-moses-kuria-resigns-as-gatundu-south-mp)
from that February. A third of the results with live search on are vouched for only by that engine. They are marked
`"verified": false`, and `strict` leaves them out.

Every search and verdict is in [eval/results](eval/results).

## Build the full corpus

```bash
uv run asof dates                       # optional: publication dates for more pages
uv run asof ingest 2016-08:2026-10
uv run asof ingest 2025-09:2026-08 --from ccnews2024plus
```

The text comes from [Atlantic-CC](https://huggingface.co/datasets/commoncrawl/atlantic-cc-v1.0), which holds
every Common Crawl news crawl as plain text, and
[ccnews2024plus](https://huggingface.co/datasets/AbedGarra/ccnews2024plus) for recent months. An interrupted run
starts again at the month it was on. Over the last year, a month of news took 1.7 GB on average.

Atlantic-CC doesn't record when each page was saved, only which crawl file it is in. We use the time the next
file was started, so a page can appear later than it should. It appeared earlier than it should for 0.003% of
pages, by up to two days, when checked against
[545,450 exact times](https://github.com/findalexli/open-timetravel/blob/v0.1.0/eval/results/atlantic_capture_bound.json).

To put the API on the internet from the same machine, see [scripts/serve-public.sh](scripts/serve-public.sh).

## Limits

- Publishers that block Common Crawl are mostly missing.
- About 15% of the pages it returns have no publication date. All have a save time, which is what the cutoff uses.
- Archive timestamps are trusted. A page stamped too early gets through unless its own text mentions a later date.
- The datasets left out near-duplicates, so some copies of a page that existed are not here.
- Only English is stemmed. Other languages are indexed word for word.
- The Wayback Machine allows about two requests a second, so fetching many old URLs is slow.

## Data

This repository contains code and measurements, not crawled text. What you ingest or fetch remains under its
source's terms: [Common Crawl's](https://commoncrawl.org/terms-of-use), each dataset's license, the Internet
Archive's and Wikipedia's. The code is under the [MIT license](LICENSE).
