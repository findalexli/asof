# open-timetravel — a time machine for web search

[![ci](https://github.com/findalexli/open-timetravel/actions/workflows/ci.yml/badge.svg)](https://github.com/findalexli/open-timetravel/actions/workflows/ci.yml)

Search and read the web **as it was at any past instant**. Pass `snapshot_as_of` and every verified
result is a copy of the page saved at or before that time. In `index` mode the candidate set and the text
are bounded by the cutoff too; only corpus-wide term statistics (BM25 IDF) come from the whole index.

Built for:

- backtesting agents;
- forecasting and RL training without look-ahead leakage;
- evals that must not see the answer.

The request shape follows the `snapshot_as_of` parameter of Perplexity's Time Machine search. This is
an independent, self-hosted implementation made from public archives and open-source components, and is
not affiliated with Perplexity. The Python package and CLI are called `asof`.

```bash
curl -s $ASOF/v1/search -H "authorization: Bearer $KEY" -H 'content-type: application/json' -d '{
  "query": "Federal Reserve interest rates", "snapshot_as_of": "2024-01-10T00:00:00Z", "max_results": 3}'
```
```json
{"query": "Federal Reserve interest rates", "snapshot_as_of": "2024-01-10T00:00:00Z", "mode": "hybrid",
 "results": [{"url": "https://www.businessinsider.com/rate-cut-outlook-fed-not-cutting-anytime-soon-...",
              "date": "2024-01-03T00:00:00Z", "capture_time": "2024-01-03T16:51:50Z",
              "archive": "ccnews-atl", "verified": true, "title": "...", "snippet": "...",
              "leak_signals": {"later_dates": [], ...}},
             ...]}
```

## How well it holds the cutoff

We ran the three metrics Perplexity publishes for its Time Machine on our own deployment
(206.6M CC-NEWS documents). An LLM judge reads every returned page and flags any that contain information
only knowable after the cutoff.

As a positive control, the same Polymarket queries run *without* a cutoff get 55% of pages
flagged. So the judge does catch leaks.

![Leakage metrics vs Perplexity Time Machine](docs/metrics.svg)

| Metric | Polymarket markets, index mode<br>(100 queries, 1000 pages) | News headlines, hybrid mode<br>(100 queries, 867 pages) | Perplexity (published) |
|---|---|---|---|
| Pages flagged as post-cutoff | **0%** (95% CI 0–0.38) | **0.12%** (0.02–0.65) | 0.21–0.44% |
| Queries with ≥1 flagged page | **0%** (0–3.7) | **1%** (0.18–5.45) | 1.8–3.8% |
| Pages with a publication date | 86.1% (83.8–88.1) | 85.2% (82.7–87.4) | 98.8–99.5% |

How the queries were built:

- **Polymarket:** resolved high-volume markets; the cutoff is 7 days before each market's end.
- **News:** headlines of stored articles; the cutoff is 2 days before each article's capture, so the
  article itself must not come back.

This is not a like-for-like comparison with Perplexity: the queries, the judge and the corpus all differ.
Raw results and the scripts that produced them are in [`eval/`](eval/).

## Quickstart (about 2 minutes, 50 MB)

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

- **`mode: index`** searches only what you ingested.
- **The default `hybrid` mode** also asks a live search engine for URLs. It then replaces each URL with an
  archived copy from before the cutoff. Results that have no such copy are marked `verified: false` and
  still take part in ranking; `strict: true` drops them.
- **`fetch` works without ingesting anything.** It reads the archives directly.
- **`localhost:8080/`** serves a small browser UI.

## API

| Endpoint | What it does |
|---|---|
| `POST /v1/search` | `query`, `snapshot_as_of`, `max_results` (≤50), `mode` (`hybrid` \| `index` \| `discover`), `search_domain_filter`, `strict`, `max_snippet_chars`, `max_content_chars` |
| `POST /v1/fetch` | `urls`, `snapshot_as_of`, `format` (`markdown` \| `text` \| `html`), `freshness` (`best` \| `fast`) |
| `GET /v1/captures` | `url`, `snapshot_as_of`: which archives hold a copy, and when it was captured |
| `GET /v1/stats`, `/healthz`, `/metrics` | store size, liveness, Prometheus metrics |

**`snapshot_as_of`**
- Must be an RFC 3339 instant with a timezone.
- Future instants are rejected.
- Omit it to get the live web.

**Result fields** (search results and fetch results)
- `capture_time`: when the copy was saved.
- `date`: the page's own publication date. Dates are day-precision, so a date can be up to one day after
  the capture; anything later is discarded.
- `archive`: where the copy came from.
- `leak_signals`: explicit dates after the cutoff found in the text.

Search results also carry `verified`: `true` when the copy comes from an archive and was captured at or
before the cutoff. Every fetch result is an archive copy, so fetch has no such field.

**Other options**
- `strict: true` drops unverified and suspicious results.

**Authentication**
- Send `Authorization: Bearer <key>`. Accepted keys are listed in `ASOF_API_KEYS`.
- Requests without a key are refused unless `ASOF_ALLOW_ANONYMOUS=true` is set.

All settings are in [`src/asof/config.py`](src/asof/config.py). Each one is an `ASOF_*` environment variable, which can also be set in `.env`.

## How the cutoff is enforced

| Layer | Guarantee |
|---|---|
| Index | Every stored version is a separate document stamped with its capture time. A query filters `capture_ts ≤ cutoff`, swaps each hit for the URL's latest version from before the cutoff, and reranks on that old text. |
| Capture selection | Takes the latest capture with save time ≤ cutoff across Common Crawl (its ZipNum index read directly from `data.commoncrawl.org`), the Wayback Machine, Arquivo.pt, Wikipedia revision history and the local store. |
| Redirects | Each archived 3xx target is re-resolved against the cutoff. Archive-side redirects are never followed, because Wayback answers a 301 capture with "found capture at <ts>", which can be after the cutoff. |
| Wikipedia | Old revisions are rendered from wikitext, because the API's HTML expands templates at their *current* version. |
| Live discovery | A live engine (Keenable's `query_time` search by default) only *proposes* URLs. Its text is never stored, and its timestamps are not trusted: in our eval it returned pages stamped before the cutoff that already reported the outcome. Each proposed URL is re-read from an archive copy from before the cutoff, or marked unverified. |
| Content guard | Flags explicit dates after the cutoff that appear in reporting context. A publication date is only kept when it is at most one day after the capture time. |
| Errors | If an archive could not be asked (timeout, throttling), the result is `error`, never a false "no content". |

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

Open-source components:
- Tantivy for the index.
- trafilatura and htmldate for text and date extraction.
- warcio for reading WARC files.
- surt for URL keys.
- mwparserfromhell for wikitext.
- An optional cross-encoder reranker, `BAAI/bge-reranker-v2-m3`, via sentence-transformers.

## How we built the reference deployment

The results in this README come from one deployment: a single desktop PC (16 cores, 47 GB RAM, Linux
under WSL2) with an 885 GB disk, serving the API to the internet through a Cloudflare tunnel. No cloud
services are involved apart from the tunnel and the public archives. These are the steps, in order.

![206.6 million news pages by month of capture](docs/corpus.svg)

**1. Stream all of CC-NEWS from Atlantic-CC (195.3M pages).** Common Crawl's
[`atlantic-cc-v1.0`](https://huggingface.co/datasets/commoncrawl/atlantic-cc-v1.0) on Hugging Face holds
the extracted text of every CC-NEWS crawl. Ingest reads its parquet row groups over HTTP and keeps only
zstd-compressed text and the index, so nothing is downloaded in bulk.

```bash
asof ingest-atlantic --months 2016-08:2026-10 --workers 12
```

The final pass covered 20,717 units (row groups), resumed after earlier runs, and took 24.5 hours. Ingest
is resumable: units already stored are skipped.

**2. Add the newest months from ccnews2024plus (11.3M pages).**
[`AbedGarra/ccnews2024plus`](https://huggingface.co/datasets/AbedGarra/ccnews2024plus) is gzipped JSONL,
one folder per month. Download it, then ingest:

```bash
hf download AbedGarra/ccnews2024plus --repo-type dataset --include '2025_09/*' --local-dir <dir>
asof ingest-hfnews --root <dir> --months 2025_09,2025_10
```

**3. Recover publication dates by URL join (77.0M pages dated).** Atlantic-CC keeps text only, so the page
metadata that carries a publication date is gone. Two other CC-NEWS derivatives kept it:
[`stanford-oval/ccnews`](https://huggingface.co/datasets/stanford-oval/ccnews) (only its URL and date
columns are read: 475M URLs, 87 minutes) and `ccnews2024plus` (27.8M URLs, 58 minutes). Their dates are
copied to our pages by exact URL, and a date is accepted only if it is no later than the capture day + 1.

```bash
uv pip install -e '.[dates]'
for step in fetch-stanford fetch-abed export join apply; do .venv/bin/python -m asof.ingest.pubdates $step; done
```

On the pages returned in our evaluation, this raised the share with a date from 57–66% to 81–86%
([`eval/redate_pages.py`](eval/redate_pages.py)). [`eval/date_join_multi.py`](eval/date_join_multi.py)
compares five candidate date sources.

**4. Serve it from the same machine.** [`scripts/serve-public.sh`](scripts/serve-public.sh) runs the API
on localhost behind a [Cloudflare quick tunnel](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/):
no open ports and no Cloudflare account. It needs
[`cloudflared`](https://github.com/cloudflare/cloudflared/releases) on the PATH. Anonymous access is off,
and the server and the tunnel both restart if they exit.

```bash
mkdir -p run && openssl rand -hex 16 > run/api_key
scripts/serve-public.sh start     # public URL appears in run/public_url
```

**5. Check it end to end.** [`eval/e2e.py`](eval/e2e.py) passed 82 of 82 checks against the public URL
([`eval/results/e2e_public.json`](eval/results/e2e_public.json)), and
[`eval/leak_eval.py`](eval/leak_eval.py) produced the metrics above.

**What it costs.** The store is about 540 GB: 296 GB of zstd text packs, 95 GB of index, and the SQLite
tables ([`eval/results/corpus_stats.json`](eval/results/corpus_stats.json)). Over all 206.6M pages, the
median search took 2.2 s in index mode (p90 2.9 s; 3.3 s with the reranker) and 8.5–9.5 s in hybrid mode,
measured during the evaluation runs. The first query after a restart is slower.

**Capture times are bounded, not guessed.** Atlantic-CC rows carry no per-record date. We use the start
time of the *next* WARC file as an upper bound on the capture time. Checked against 545,450 exact WARC
dates, it was never earlier than the true capture for 99.997% of records
([`eval/atlantic_capture_bound.py`](eval/atlantic_capture_bound.py)). For those, the stored capture time is
later than the truth, which can only hide a page, never leak one. For the other 0.003%, the true capture
was up to 2.0 days later than the stored time.

**Containers.** The [`Dockerfile`](Dockerfile) and [`deploy/docker-compose.yml`](deploy/docker-compose.yml)
describe an API + indexer + recorder layout on one volume. Compose reads `.env.production`: copy it from
`.env.example` and set `ASOF_API_KEYS`. These files are not exercised by CI.

## Evaluation

| Script | Measures |
|---|---|
| [`eval/leak_eval.py`](eval/leak_eval.py) | The three leakage metrics above, including the no-cutoff control. The judge runs through the `codex` CLI. |
| [`eval/e2e.py`](eval/e2e.py) | 82 checks over every endpoint and the search → fetch flow (auth, cutoff bounds, redirects, Wikipedia, excluded sites). |
| [`eval/redate_pages.py`](eval/redate_pages.py) | Recomputes the date metric on saved results after new dates are applied. |
| [`eval/date_join_multi.py`](eval/date_join_multi.py), [`eval/text_dates.py`](eval/text_dates.py) | Which date sources to trust, and how often each agrees with dates written in the URL. |
| [`eval/corpus_stats.py`](eval/corpus_stats.py) | Documents, capture range and date coverage, per source. |

Each script writes its output to [`eval/results/`](eval/results/). The committed results keep URLs, timestamps and
verdicts. The judge's quotes from page text are removed.

```bash
uv pip install -e '.[dev]'
.venv/bin/pytest -q                                   # cutoff invariants, no network
.venv/bin/ruff check . && .venv/bin/ruff format --check .
```

## Known limits

- **Coverage is the archives plus what you ingest.** Some major publishers block Common Crawl *and* are
  excluded from the Wayback Machine. They exist only from the day the recorder starts capturing them.
- **Hybrid discovery is partly live.** A live engine decides *which* URLs to propose, even though the text
  served is from before the cutoff. Use `mode: index` to avoid this.
- **Dated pages are 85–86%, not 99%.** The remaining news pages have no machine-readable date in the
  extracted text.
- **Archive timestamps are trusted.** The guard catches a mis-stamped copy only when its text contains
  an explicit later date. Atlantic-CC capture times are estimated from WARC file names (see above).
- **The Wayback Machine is rate-limited**, by default to 2 requests per second. `freshness: "fast"` prefers
  Common Crawl and the local store.

## Data and terms

This repository contains code and evaluation results only; it does not redistribute crawled text. Text you
ingest or fetch remains subject to the terms of its source: the
[Common Crawl terms of use](https://commoncrawl.org/terms-of-use), each Hugging Face dataset's license,
and the Internet Archive's and Wikipedia's terms.

## License

MIT
