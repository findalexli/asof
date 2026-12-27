# asof

Time travel for web search. asof is an open-source search API that takes a date. It finds and reads news pages as they
were saved by then, so an AI agent can work on a past question without seeing how it ended.

Today's web knows how everything turned out. Ask an agent about something that is already over, and its first search is
likely to find the result. With a date on the request, you can score its forecasts on questions that have since been
settled, check a trading idea against the news of the day, give every run of an evaluation the same pages to search, or
compare what a page said on two dates.

It covers ten years and 211 million pages, and it runs on one desktop PC. [Try it in your
browser](https://lishengzhi.com/asof/).

[![A search for “OpenAI Sam Altman” as of November 17, 2023. It returns pages saved before that day. Beside them are pages it did not return, saved later, such as “Sam Altman fired as CEO of OpenAI”.](docs/og.png)](https://lishengzhi.com/asof/)

## How we built it

1. Common Crawl has saved news pages since 2016. We took ten years of them, mostly from
   [Atlantic-CC](https://huggingface.co/datasets/commoncrawl/atlantic-cc-v1.0), an open dataset of their text.
2. Our own search engine, written in Rust, packs the text and the index into 261 GB, [two files for each
   month](#how-it-is-stored).
3. A search sees only what had been saved by your date, [in the version that was current then](#how-the-cutoff-works).
4. We checked. A language model read 1,000 search results for past dates and found
   [nothing from after the date](#does-it-leak) in any of them.

Finding the ten best pages takes the engine about 40 ms. Other open projects search dated news too, and six companies
sell something similar as a hosted API. See [related work](#related-work), or [compare them in one
table](https://lishengzhi.com/asof/#others).

## How to use it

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

### API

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
| `strict` | `false` | drop results whose text reports something dated more than two days later |
| `max_snippet_chars`, `max_content_chars` | 600, 0 | set the second to get page text with each result |

Each result has a `title`, `url`, `snippet`, `date` (published, if known), `capture_time` (when this copy was
saved), `archive` and `leak_signals` (dates after the cutoff found in the text). A story that many sites print is
returned once.

`POST /v1/fetch` takes up to 20 `urls` and a `snapshot_as_of`, and returns each page as it was saved by that time. Pages
in your corpus come from there. For others it asks Common Crawl (the six crawls before the date), the Wayback Machine or
Arquivo.pt. `"freshness": "best"` compares all of them and returns the newest copy, which takes seconds the first time.
Wikipedia articles always come from Wikipedia's own history. What the archives answer for a date more than two weeks
back is kept for 30 days.

`content` is text without links, whatever the source. With `"links": true` you also get `links`, a list of `{"text",
"url"}`. The corpus holds only text, so the page then comes from an archive. If none has a copy, you get the text from
the corpus and `links` is `null`. To follow a link, fetch its `url` with the same date.

### For agents

`/mcp/<date>` serves the same two things as [MCP](https://modelcontextprotocol.io) tools, `search` and `read`:

```bash
claude mcp add --transport http news http://localhost:8080/mcp/2024-01-10T00:00:00Z
```

The date is in the address, which you set. The tools have no date to fill in, so with them an agent can't look past it.
One that can also run commands could call another address, so give it only these tools if that matters.

### Keys and settings

Set `ASOF_API_KEYS` and send `Authorization: Bearer <key>`. Settings are listed in
[config.py](python/asof/config.py).

## Use case: how well can an AI predict the news?

You could ask it about the future and wait months to find out. Or you could go back to a past day, and let it read only
the news saved by then.

We did that with Claude Opus 5.6, on questions about November and December 2026, after its training data ends. It
answered each one on up to three dates, from memory and with asof's search, some of them three times. Lower is better,
and always saying 50% scores 0.25.

| 196 settled questions | Brier score | 95% interval |
|---|---|---|
| From memory | 0.227 | 0.181 to 0.283 |
| Reading the news of the day | 0.175 | 0.142 to 0.216 |
| The prediction market at that moment | 0.142 | 0.117 to 0.177 |

Reading the news helped by 0.052 (0.019 to 0.091), and the market was still better.
[Play against it](https://lishengzhi.com/asof/#forecast), or read [how the test was built](forecast). Its questions and
rules were public before the first answer. The same scripts test any other Claude model, and any other agent can use the
search.

## How the cutoff works

**Each copy has a lifespan.** News pages are edited after they are published. A copy is visible from the moment
it was saved until the next copy of the same URL was saved, so a search finds the text as it stood on the date.

**Later pages play no part.** Only pages saved by the date can be found, and only they decide how rare a word is and
which page comes first. Adding next month's news cannot change last month's results.

**Redirects are not trusted.** Asked for a copy it can't show, the Wayback Machine redirects to the nearest one, which
may be from after the cutoff. Every hop is looked up again as of the date, and a copy is used only if the archive
confirms when it was saved. If an archive can't be reached or can't show its copy, and no other has one, the answer is
an error and not "no copy".

**Publication dates are the exception.** Most of the text comes without them. `asof dates` adds them from two other
datasets, which may have read them from a later copy of the page. They are shown with a result and never used to find
it, and a date after the day of the copy is left out.

## How it is stored

A month is two files.

```
data/corpus/
  2024-09.index       word index, dictionary, URLs, dates        327 bytes a page
  2024-09.text.zst    the text of every page, as plain zstd      909 bytes a page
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

[eval/leaks.py](eval/leaks.py) searches 100 settled prediction markets as of a week before they closed, and 100 news
headlines as of two days before the article was saved. A language model then reads the first 6,000 characters of every
page that comes back and flags anything nobody could have known yet. A market's answer can be known before it closes:
Hunter Biden had been pardoned for six weeks when we searched for whether he would be. That is no leak. Some pages came
back for several markets, so the 1,000 are 927 different ones. The last row runs 30 of the markets without a cutoff, to
show that the judge catches leaks when they are there.

The one flagged page is a typo. It was saved in January 2019 and says "late 2019", and [so does the Wayback Machine's
copy](https://web.archive.org/web/20190203005133/https://www.kenya-today.com/news/breaking-hon-moses-kuria-resigns-as-gatundu-south-mp)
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

The text comes from [Atlantic-CC](https://huggingface.co/datasets/commoncrawl/atlantic-cc-v1.0), which has the
plain text of the news pages its classifiers judged useful, and
[ccnews2024plus](https://huggingface.co/datasets/AbedGarra/ccnews2024plus) for recent months. An interrupted run
starts again at the month it was on. Over the last year, a month of news took 1.7 GB on average.

Atlantic-CC doesn't record when each page was saved, only which crawl file it is in. We use the time the next file was
started, so a page can appear later than it should, by an hour in the median. We found none that appears too early: not
among 4.5 million pages of late 2026 whose exact times we have, nor among the last pages of one file from every month
since August 2016 ([eval/capture_times.py](eval/capture_times.py)).

To put the API on the internet from the same machine, see [scripts/serve-public.sh](scripts/serve-public.sh).

## Limits

- Publishers that block Common Crawl are mostly missing.
- About 12% of the pages it returns have no publication date. All have a save time, which is what the cutoff uses.
- Archive timestamps are trusted. A page stamped too early gets through. `strict` catches it if its text mentions a
  later date.
- The datasets left out near-duplicates and pages their filters judged poor, so not every page Common Crawl saved is
  here.
- Nearly all pages are in English. Only English is stemmed; other languages are indexed word for word.
- The Wayback Machine allows about two requests a second, so fetching many old URLs is slow.

## Related work

asof is built on two open datasets. If you use the corpus, please cite them too:

- Atlantic-CC: Ryan et al., [Generative Curation Yields Bigger and Better Data for Pretraining
  LLMs](https://arxiv.org/abs/2612.02061), 2026.
- CCNews-Plus (`ccnews2024plus`): Fesenko et al., [Forecasting Cybersecurity Incidents Using Geopolitical Data and Large
  Language Models](https://arxiv.org/abs/2610.04798), 2026.

Four other open projects start from the same Common Crawl news. Like asof, they search the text of each page, not its
HTML.

| | What it is for | Articles you can search |
|---|---|---|
| [Infini-News](https://infini-news.uni-graz.at/) ([paper](https://arxiv.org/abs/2605.18337)) | Media research: how often a phrase appears, where it came from, how a story spreads between countries | 1.37 billion in many languages, repeats included, by exact phrase |
| [FutureSim](https://openforecaster.github.io/futuresim/) ([paper](https://arxiv.org/abs/2605.15188)) | An agent lives through three months of news a day at a time and keeps its forecasts up to date | 7.9 million |
| [FABench](https://github.com/decision-points/fabench) | 287 questions asked as of July 1, 2026, scored against the outcome and, for some, the market price | 20 million, and 684 Wikipedia pages |
| [Forecast-Dojo](https://github.com/Forecast-Dojo/Forecast-Dojo) ([paper](https://arxiv.org/abs/2609.28876)) | Testing and training forecasters on 1,568 settled Polymarket events | 18.8 million, which you index yourself |

FutureSim's authors ran their latest results on Exa's hosted search instead. They say it covers more than Common Crawl's
news.

## Data

This repository contains code and measurements, not crawled text. What you ingest or fetch remains under its
source's terms: [Common Crawl's](https://commoncrawl.org/terms-of-use), each dataset's license, the Internet
Archive's and Wikipedia's. The code is under the [MIT license](LICENSE).
