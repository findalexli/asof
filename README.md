# open-timetravel

**Search the web as it was.** Give a query a date, and every result is a copy of the page that had been
saved by then. Self-hosted, built from Common Crawl and public web archives, MIT-licensed.

[![ci](https://github.com/findalexli/open-timetravel/actions/workflows/ci.yml/badge.svg)](https://github.com/findalexli/open-timetravel/actions/workflows/ci.yml)
[![license: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)

**[Interactive demo site](https://lishengzhi.com/open-timetravel/)**

Ask "Will the Fed cut rates in September 2024?" The decision came on September 18.

| Ordinary search, today | `snapshot_as_of: 2024-09-11` |
|---|---|
| Jul 16 · Traders see the odds of a Fed rate cut by September at 100% | Sep 6 · Here's What a Federal Reserve Rate Cut in September Will Mean to You |
| **Oct 9 · Fed officials were divided on whether to cut rates by half a point in September, minutes show** | Sep 9 · Prediction: The Federal Reserve Will Cut Rates In September… |
| Mar 18, 2026 · Will the Federal Reserve cut interest rates in 2026? | Aug 21 · Fed minutes: Most officials favored a rate cut in September if inflation continued to cool *(unverified: no archived copy)* |

The left column already contains the answer. The right column contains only pages saved before
September 11. From [`eval/blog_examples.py`](eval/blog_examples.py), run on 2026-12-08.

Fetch follows the same rule. Two Wikipedia pages, each read at two instants:

| URL | `snapshot_as_of` | What comes back |
|---|---|---|
| `wiki/ChatGPT` | 2022-11-29 | `no_content`: the article did not exist yet |
| `wiki/ChatGPT` | 2022-12-08 | The revision saved Dec 7, 22:56 UTC, 4,379 characters |
| `wiki/Joe_Biden_2024_presidential_campaign` | 2024-07-21 | The revision saved Jul 20, 18:55 UTC. "On July 21" appears 0 times, the Harris endorsement 0 times |
| `wiki/Joe_Biden_2024_presidential_campaign` | 2024-07-23 | The revision saved Jul 22, 21:58 UTC. "On July 21" appears 3 times, the Harris endorsement twice |

You can use this to score a forecasting agent on questions that have since resolved, or to compute an RL
reward without look-ahead.

The request shape follows the `snapshot_as_of` parameter of Perplexity's Time Machine. This project is
independent and not affiliated with Perplexity. The Python package and CLI are called `asof`.

## Results

We measured the three metrics Perplexity published for Time Machine on our deployment of 206.6 million
news pages. An LLM judge reads every returned page and flags any that contain information only knowable
after the cutoff.

![Leakage metrics vs Perplexity Time Machine](docs/metrics.svg)

| Metric | Prediction markets, index mode<br>(100 queries, 1,000 pages) | News headlines, hybrid mode<br>(100 queries, 867 pages) | Perplexity (reported) |
|---|---|---|---|
| Pages flagged as post-cutoff | **0%** (95% CI 0–0.38) | **0.12%** (0.02–0.65) | 0.21–0.44% |
| Queries with a flagged page | **0%** (0–3.7) | **1%** (0.18–5.45) | 1.8–3.8% |
| Pages with a publication date | 86.1% (83.8–88.1) | 85.2% (82.7–87.4) | 98.8–99.5% |

The prediction-market queries are 100 resolved Polymarket markets with at least $200,000 in volume, with
the cutoff 7 days before each market closed. The news queries are headlines of stored articles, with the
cutoff 2 days before each was captured, so the article itself must not come back. Without a
cutoff, the same judge flags 55% of 299 pages (30 of the market queries, hybrid mode), so it does catch
leaks; hybrid mode with the cutoff flagged 0 of 976 (100 queries).

This is not like for like: the queries, the judge and the corpus differ from Perplexity's. We are behind
on dates: 85–86% of our pages have one, against about 99% for Perplexity. Scripts and raw results are in [`eval/`](eval/).

## Quickstart

About two minutes and 50 MB of disk.

```bash
git clone https://github.com/findalexli/open-timetravel && cd open-timetravel
uv venv -p 3.13 && uv pip install -e '.[ingest]'
export ASOF_DATA_DIR=$PWD/data ASOF_ALLOW_ANONYMOUS=true      # dev only: no API key

# Index ~20k news articles from January 2024 (Common Crawl's CC-NEWS, via Hugging Face): ~1 minute
.venv/bin/asof ingest-atlantic --months 2024-01 --max-units 2 --workers 2
.venv/bin/asof serve --port 8080 &

curl -s localhost:8080/v1/search -H 'content-type: application/json' \
  -d '{"query": "Federal Reserve interest rates", "snapshot_as_of": "2024-01-10T00:00:00Z", "mode": "index"}'
curl -s localhost:8080/v1/fetch -H 'content-type: application/json' \
  -d '{"urls": ["https://www.reuters.com/world/"], "snapshot_as_of": "2024-01-10T00:00:00Z"}'
```

`mode: index` searches only what you ingested. The default `hybrid` mode also asks a live search engine
for URLs and swaps each one for an archived copy from before the cutoff; results with no such copy are
marked `verified: false`, and `strict: true` drops them. `fetch` needs no ingest at all, because it reads
the archives directly. `localhost:8080/` serves a small browser UI.

## How it works

Each verified result is one stored copy of a page, saved at or before the cutoff. We match on capture
time because publishers edit pages after the publication date, and many pages carry no reliable date.

```mermaid
flowchart LR
  Q[request + snapshot_as_of] --> S{search}
  Q --> F{fetch}
  S -->|mode: index| I[(Tantivy BM25<br/>capture_ts ≤ cutoff)]
  S -->|mode: hybrid| L[live engine<br/>proposes URLs]
  I --> V[latest version<br/>before the cutoff]
  L --> R
  F --> R[capture resolver]
  R --> A[(Common Crawl · Wayback<br/>Arquivo · Wikipedia · local store)]
  A --> G[extract text<br/>+ leak guard]
  V --> K[rerank]
  G --> K
  K --> O[results: capture_time,<br/>date, archive, verified]
```

| Where a leak could enter | What we do |
|---|---|
| The index | Every stored version is its own document, stamped with its capture time. A query filters `capture_ts ≤ cutoff`, swaps each hit for the URL's latest version before the cutoff, and reranks on that old text. Only BM25 term statistics come from the whole index. |
| Choosing a copy | The newest capture at or before the cutoff wins, across Common Crawl (its ZipNum index read directly from `data.commoncrawl.org`), the Wayback Machine, Arquivo.pt, Wikipedia's revision history and the local store. |
| Redirects | Each archived redirect target is re-resolved against the cutoff. Archive-side redirects are never followed: Wayback answers a 301 capture with "found capture at", and that capture can postdate the cutoff. |
| Wikipedia | Old revisions are rendered from wikitext, because the API's HTML expands templates at their current version. |
| Live discovery | The live engine (Keenable's `query_time` search by default) only proposes URLs. We never store its text or trust its timestamps; in our eval it returned pages stamped before the cutoff that already reported the outcome. |
| Page text | A guard flags explicit later dates in reporting context. We keep a publication date only if it is at most one day after the capture. |
| Failures | If an archive couldn't be asked (timeout, throttling), the result is `error`, never a false "no content". |

Built on Tantivy, trafilatura, htmldate, warcio, surt and mwparserfromhell, with an optional
`BAAI/bge-reranker-v2-m3` cross-encoder via sentence-transformers.

## How we built the reference deployment

Every result above comes from one desktop PC (16 cores, 47 GB RAM, Linux under WSL2, an 885 GB disk)
serving the API to the internet through a Cloudflare tunnel. Apart from the tunnel and the public
archives, no cloud services are involved.

![206.6 million news pages by month of capture](docs/corpus.svg)

### 1. Stream all of CC-NEWS from Atlantic-CC (195.3M pages)

Common Crawl's [`atlantic-cc-v1.0`](https://huggingface.co/datasets/commoncrawl/atlantic-cc-v1.0) on
Hugging Face holds the extracted text of every CC-NEWS crawl. Ingest reads its parquet row groups over
HTTP and keeps only zstd-compressed text and the index, so nothing is downloaded in bulk.

```bash
asof ingest-atlantic --months 2016-08:2026-10 --workers 12
```

The final pass covered 20,717 row groups and took 24.5 hours, resuming after earlier runs. Ingest skips
row groups it has already stored, so it can be stopped and restarted.

Atlantic-CC rows carry no per-record capture time, so we stamp each with the start time of the *next*
WARC file. Checked against 545,450 exact WARC dates, that stamp was at or after the true capture for
99.997% of records ([`eval/atlantic_capture_bound.py`](eval/atlantic_capture_bound.py)). A late stamp
can only hide a page, never leak one. For the other 0.003%, the true capture was up to 2.0 days after
the stamp.

### 2. Add the newest months from ccnews2024plus (11.3M pages)

[`AbedGarra/ccnews2024plus`](https://huggingface.co/datasets/AbedGarra/ccnews2024plus) is gzipped JSONL,
one folder per month.

```bash
hf download AbedGarra/ccnews2024plus --repo-type dataset --include '2025_09/*' --local-dir <dir>
asof ingest-hfnews --root <dir> --months 2025_09,2025_10
```

### 3. Recover publication dates by URL join (77.0M pages dated)

Atlantic-CC keeps text only, so the metadata carrying a publication date is gone. Two other CC-NEWS
derivatives kept it: [`stanford-oval/ccnews`](https://huggingface.co/datasets/stanford-oval/ccnews)
(we read only its URL and date columns: 475M URLs in 87 minutes) and `ccnews2024plus` (27.8M URLs in
58 minutes). We copy their dates to our pages by exact URL and accept a date only if it is no later than
the capture day plus one.

```bash
uv pip install -e '.[dates]'
for step in fetch-stanford fetch-abed export join apply; do .venv/bin/python -m asof.ingest.pubdates $step; done
```

On the pages returned in our evaluation, this raised the share with a date from 57–66% to 81–86%
([`eval/redate_pages.py`](eval/redate_pages.py)).

### 4. Serve it from the same machine

[`scripts/serve-public.sh`](scripts/serve-public.sh) runs the API on localhost behind a
[Cloudflare quick tunnel](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/),
with no open ports and no Cloudflare account. It needs
[`cloudflared`](https://github.com/cloudflare/cloudflared/releases) on the PATH, keeps anonymous access
off, and a watchdog restarts the server or the tunnel if either exits or stops answering.

```bash
mkdir -p run && openssl rand -hex 16 > run/api_key
scripts/serve-public.sh start     # public URL appears in run/public_url
```

A quick tunnel's URL changes whenever it restarts. For a fixed hostname on a domain you have on Cloudflare,
create a named tunnel once and put its name and hostname in `.env`:

```bash
cloudflared tunnel login && cloudflared tunnel create asof && cloudflared tunnel route dns asof api.example.com
printf 'ASOF_TUNNEL=asof\nASOF_PUBLIC_HOST=api.example.com\n' >> .env
```

### 5. Check it end to end

[`eval/e2e.py`](eval/e2e.py) passed 82 of 82 checks against the public URL
([`eval/results/e2e_public.json`](eval/results/e2e_public.json)), and
[`eval/leak_eval.py`](eval/leak_eval.py) produced the results above.

### What it costs

About 540 GB of disk: 296 GB of text packs, 95 GB of index, and the SQLite tables
([`eval/results/corpus_stats.json`](eval/results/corpus_stats.json)). Over all 206.6M pages, the median
search took 2.2 s in index mode (p90 2.9 s; 3.3 s with the reranker) and 8.5–9.5 s in hybrid mode. The
first query after a restart is slower.

The [`Dockerfile`](Dockerfile) and [`deploy/docker-compose.yml`](deploy/docker-compose.yml) describe an
API, indexer and recorder on one volume, reading `.env.production` (copy `.env.example` and set
`ASOF_API_KEYS`). CI does not test them.

## API

| Endpoint | Parameters |
|---|---|
| `POST /v1/search` | `query`, `snapshot_as_of`, `max_results` (≤50), `mode` (`hybrid`, `index`, `discover`), `search_domain_filter`, `strict`, `max_snippet_chars`, `max_content_chars` |
| `POST /v1/fetch` | `urls`, `snapshot_as_of`, `format` (`markdown`, `text`, `html`), `freshness` (`best`, `fast`) |
| `GET /v1/captures` | `url`, `snapshot_as_of`: which archives hold a copy, and when it was captured |
| `GET /v1/stats`, `/healthz`, `/metrics` | Store size, liveness, Prometheus metrics |

`snapshot_as_of` is an RFC 3339 instant with a time zone. The server rejects future instants; omit the
field for the live web.

| Result field | Meaning |
|---|---|
| `capture_time` | When this copy was saved |
| `date` | The page's own publication date, day precision, so up to one day after the capture; we drop anything later |
| `archive` | Where the copy came from |
| `verified` | Search only: `true` when the copy comes from an archive and was captured at or before the cutoff |
| `leak_signals` | Explicit dates after the cutoff found in the text |

Send `Authorization: Bearer <key>` with a key from `ASOF_API_KEYS`. The server refuses requests without a
key unless `ASOF_ALLOW_ANONYMOUS=true`. Every setting in
[`src/asof/config.py`](src/asof/config.py) is an `ASOF_*` environment variable, also read from `.env`.
For example, `ASOF_SOURCES='["cc","arquivo","wikipedia"]'` runs without the Wayback Machine: index-mode
search is unaffected, and fetch loses pages that only Wayback saved.

## Evaluation

| Script | Measures |
|---|---|
| [`eval/leak_eval.py`](eval/leak_eval.py) | The three leakage metrics, including the no-cutoff control. The judge runs through the `codex` CLI. |
| [`eval/e2e.py`](eval/e2e.py) | 82 checks over every endpoint and search followed by fetch: auth, cutoff bounds, redirects, Wikipedia, excluded sites |
| [`eval/redate_pages.py`](eval/redate_pages.py) | The date metric on saved results, before and after the date join |
| [`eval/date_join_multi.py`](eval/date_join_multi.py), [`eval/text_dates.py`](eval/text_dates.py) | Which date sources to trust, checked against dates written in URLs |
| [`eval/corpus_stats.py`](eval/corpus_stats.py), [`eval/corpus_months.py`](eval/corpus_months.py) | Documents, capture range and date coverage, per source and month |

Outputs are in [`eval/results/`](eval/results/), with URLs, timestamps and verdicts but no page text.
[`docs/make_figures.py`](docs/make_figures.py) redraws the figures from them.

```bash
uv pip install -e '.[dev]'
.venv/bin/pytest -q                                   # cutoff invariants, no network
.venv/bin/ruff check . && .venv/bin/ruff format --check .
```

## Limits

- Coverage is the archives plus what you ingest. Some major publishers block Common Crawl and are
  excluded from the Wayback Machine; they exist here only from the day the recorder starts capturing them.
- In hybrid mode a live engine decides which URLs to propose, even though the text served is old. Use
  `mode: index` when that matters.
- About 15% of returned news pages still have no publication date we trust, against about 1% for
  Perplexity.
- We trust archive timestamps. The guard catches a mis-stamped copy only when its text contains an
  explicit later date.
- The Wayback Machine is rate-limited, by default to 2 requests per second. `freshness: "fast"` asks
  Common Crawl and the local store first.

## Data and terms

This repository holds code and evaluation results only; it does not redistribute crawled text. Text you
ingest or fetch stays subject to its source's terms: the
[Common Crawl terms of use](https://commoncrawl.org/terms-of-use), each Hugging Face dataset's license,
and the Internet Archive's and Wikipedia's terms.

MIT licensed. See [LICENSE](LICENSE).
