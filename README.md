# asof

Time travel for web search. Pick a past date and search the news as it stood that day: every result is a copy
of the page that had been saved by then.

It is for testing how well an AI predicts events, without waiting for them. Ask it a question whose answer is known by
now, as of a day when nobody knew it, and it gets only the news from before. [Try it in your
browser](https://lishengzhi.com/asof/).

[![A list of headlines about OpenAI. A red line marks November 17, 2023, and every headline saved after it is blacked out.](docs/og.png)](https://lishengzhi.com/asof/)

It covers ten years of news and runs on one desktop PC: 211 million pages in 261 GB, full text and search index
together. Finding the ten best takes the engine about 40 ms. Five companies sell something similar as a hosted API;
[here is how they compare](https://lishengzhi.com/asof/#others).

## What it is for

We gave Claude Opus 5.6 questions about November and December 2026, after its training data ends. It answered each one
on up to three dates, once from memory and once with asof's search. Lower is better, and always saying 50% scores 0.25.

| 196 settled questions | Brier score | 95% interval |
|---|---|---|
| From memory | 0.227 | 0.181 to 0.283 |
| Reading the news of the day | 0.175 | 0.142 to 0.216 |
| The prediction market at that moment | 0.142 | 0.117 to 0.177 |

Reading the news helped by 0.052 (0.019 to 0.091), and the market was still better.
[Play against it](https://lishengzhi.com/asof/#forecast), or read [how the test was built](forecast). Its questions and
rules were public before the first answer. The same scripts test any Claude model, and any other agent can use the
search.

## Quick start

You need [uv](https://docs.astral.sh/uv/) and [Rust](https://rustup.rs). This indexes 20,000 news pages from
January 2024.

```bash
git clone https://github.com/findalexli/asof
cd asof
uv sync --extra ingest
uv run asof ingest 2024-01 --limit 20000
uv run asof search "Federal Reserve interest rates" --as-of 2024-01-10T00:00:00Z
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
  "snapshot_as_of": "2024-01-10T00:00:00Z"
}'
```

`POST /v1/search`

| Field | Default | |
|---|---|---|
| `query` | | |
| `snapshot_as_of` | now | RFC 3339 time with a time zone |
| `days` | | only pages saved in the last so many days before that time |
| `max_results` | 10 | up to 50 |
| `search_domain_filter` | | list of sites, subdomains included |
| `strict` | `false` | drop results that mention later dates |
| `max_snippet_chars`, `max_content_chars` | 600, 0 | set the second to get page text with each result |

Each result has a `title`, `url`, `snippet`, `date` (published, if known), `capture_time` (when this copy was
saved), `archive` and `leak_signals` (dates after the cutoff found in the text). A story that many sites print is
returned once.

`POST /v1/fetch` takes up to 20 `urls` and a `snapshot_as_of`, and returns each page as it was saved by that time.
Pages in your corpus come from there. For others it asks Common Crawl, the Wayback Machine, Arquivo.pt or
Wikipedia's history. `"freshness": "best"` asks all of them every time and returns the newest copy, which takes
seconds.

### For agents

`/mcp/<date>` serves the same two things as [MCP](https://modelcontextprotocol.io) tools, `search` and `read`:

```bash
claude mcp add --transport http news http://localhost:8080/mcp/2024-09-11T00:00:00Z
```

The date is in the address, which you set. The tools have no date to fill in, so an agent can't look past it.

### Keys and settings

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

The full corpus is 211 million pages, August 2016 to December 2026. The engine finds and reads the ten best results in
38 ms (90% finish within 88 ms), or 132 ms (246 ms) the first time a search is made. That is the median of 100
searches, each with its own cutoff, on a 16-core PC ([eval/speed.py](eval/speed.py)).

Through the API, with page text in the reply and several searches at a time, the median was 0.37 s (`median_ms` in
[eval/results](eval/results/leaks_markets.json)).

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
| [python/asof/search.py](python/asof/search.py) | searching the corpus, with an optional reranker |
| [python/asof/fetch.py](python/asof/fetch.py) | reading a URL as of a date |
| [python/asof/archives/](python/asof/archives) | one small client per archive |
| [tests/test_engine.py](tests/test_engine.py) | the claims above, checked against a slow and obvious model |

## Does it leak?

| | Pages with a leak | 95% interval |
|---|---|---|
| Prediction markets | 0 of 1,000 | 0 to 0.38% |
| News headlines | 1 of 660 | 0.03 to 0.85% |
| Prediction markets, no cutoff | 135 of 155 | 81 to 91% |

[eval/leaks.py](eval/leaks.py) searches 100 settled prediction markets as of a week before they closed, and 100
news headlines as of two days before the article was saved. A language model then reads every page that comes back
and flags anything nobody could have known yet. The last row runs 30 of the markets without a cutoff, to show that
the judge catches leaks when they are there.

The one flagged page is a typo. It was saved in January 2019 and says "late 2019", and
[so does the Wayback Machine's copy](https://web.archive.org/web/20190203005133/https://www.kenya-today.com/news/breaking-hon-moses-kuria-resigns-as-gatundu-south-mp)
from that February.

The last two rows were measured with version 0.2, which also asked a live search engine. They count only the pages
that came from the corpus. All three were measured before search began to show each story once.

Every search and verdict is in [eval/results](eval/results).

## Build the full corpus

```bash
uv run asof dates                       # optional: publication dates for more pages
uv run asof ingest 2016-08:2026-10
uv run asof ingest 2025-09:2026-08 --from ccnews2024plus
uv run asof ingest 2026-10 --from cc-news --since 2026-10-14
uv run asof ingest 2026-11:2026-12 --from cc-news
```

The first two sources are text that others have extracted, and they stop some months ago. `cc-news` reads Common
Crawl's raw files, which are a few hours old at most. A month is about 340 files of 1 GB; `--every 4` reads one in
four, and `--replace` builds an unfinished month again, reading only the files that are new.

The text comes from [Atlantic-CC](https://huggingface.co/datasets/commoncrawl/atlantic-cc-v1.0), which holds
every Common Crawl news crawl as plain text, and
[ccnews2024plus](https://huggingface.co/datasets/AbedGarra/ccnews2024plus) for recent months. An interrupted run
starts again at the month it was on. Over the last year, a month of news took 1.7 GB on average.

Atlantic-CC doesn't record when each page was saved, only which crawl file it is in. We use the time the next
file was started, so a page can appear later than it should. It appeared earlier than it should for 0.003% of
pages, by up to two days, when checked against
[545,450 exact times](https://github.com/findalexli/asof/blob/v0.1.0/eval/results/atlantic_capture_bound.json).

To put the API on the internet from the same machine, see [scripts/serve-public.sh](scripts/serve-public.sh).

## Limits

- Publishers that block Common Crawl are mostly missing.
- About 12% of the pages it returns have no publication date. All have a save time, which is what the cutoff uses.
- Archive timestamps are trusted. A page stamped too early gets through unless its own text mentions a later date.
- The datasets left out near-duplicates, so some copies of a page that existed are not here.
- Only English is stemmed. Other languages are indexed word for word.
- The Wayback Machine allows about two requests a second, so fetching many old URLs is slow.

## Data

This repository contains code and measurements, not crawled text. What you ingest or fetch remains under its
source's terms: [Common Crawl's](https://commoncrawl.org/terms-of-use), each dataset's license, the Internet
Archive's and Wikipedia's. The code is under the [MIT license](LICENSE).
