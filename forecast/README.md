# Forecasting with asof

Questions that have since been settled are put to a language model as of a day when they were still open, with search
that ends on that day. Its odds are scored against what happened and against the market price of the same moment.

**The question.** Does news make Claude Opus 5.6 (medium effort) a better forecaster of events after its training data
ends, and how far is it from the market?

**Answer.** Reading the news helps, and the market is still better. The questions and the design below were
[published](https://github.com/findalexli/asof/tree/3469701/forecast) before any of the test forecasts were made. You can
[play the same questions yourself](https://lishengzhi.com/asof/#forecast).

| 196 settled questions, 87 stories | Brier score | 95% interval |
|---|---|---|
| Opus 5.6 from memory | 0.227 | 0.181 to 0.283 |
| Opus 5.6 reading the news | 0.175 | 0.142 to 0.216 |
| The market at the same moment | 0.142 | 0.117 to 0.177 |
| **News minus memory** | **-0.052** | -0.091 to -0.019 |
| **News minus market** | **+0.033** | 0.005 to 0.065 |

Lower is better, and always saying 50% scores 0.25. On some dates the answer was all but public and the market said so.
Leaving out the dates with a price above 95% or below 5% changes little: -0.049 (-0.088 to -0.016) against memory, +0.030
(0.001 to 0.062) against the market.

The market's price is the last one before the moment Opus was asked. Does its lead hang on that moment? Averaged over the
day before, the lead is 0.028 (-0.000 to 0.060), and over the week before 0.024 (-0.004 to 0.059). So the market looks
better, but chance is not ruled out. We added this check after seeing the results. ForecastBench's questions come without
past prices and keep the one price.

## What else the answers show

These were not the main result, so take them as leads.

- **News was worth more as the end came closer.** On the 147 questions asked 14, 7 and 3 days ahead, the gain was 0.021,
  0.048 and 0.066. The growth is 0.045 (0.011 to 0.090). Two weeks ahead, no gain at all is still possible.
- **The market's lead is in the busy questions.** Where $5,000 or more was traded it led Opus by 0.073 (0.022 to 0.141,
  86 questions). On the 85 quieter ones Opus was level with it (-0.010, from -0.044 to 0.023), perhaps because their
  prices are poor. We set the $5,000 after seeing the volumes, which are today's and not those of the day of asking.
- **Averaging Opus with the market gained nothing**: 0.145, against 0.142 for the market alone.
- **After reading, Opus was too sure of "probably".** Of the 65 answers it put between 60% and 80%, 49% came true. The
  worst misses were next steps in a busy story, such as another strike or another attack within two weeks.
- **It did not know the outcomes.** Asked again as of December 25 without search, it scored 0.245. On questions from
  May 2026, inside its training data, it scored 0.091, against 0.174 for the market.
- **Asking again usually gives the same odds.** Over three runs of 39 questions the median standard deviation was 1.5
  points. The largest was 19.

An answer took 7.8 searches, 2.8 opened pages and $0.27 on average. No search returned a page saved after the question's
date; `forecast.py` stops if one does. Search has since stopped repeating a story that several sites print, so a new run
sees slightly different results.

## The test

206 questions, none of them used while this was built. 28 come from
[ForecastBench](https://www.forecastbench.org), whose authors drew them before anybody knew the answers, and 178 from
Polymarket, picked by [a rule](questions.py) that looks only at what was known on the day of asking. They fall into
91 stories, such as the Spanish election, whose questions are right or wrong together. Ten had not settled on
December 25 and are left out of the scores for now.

| | |
|---|---|
| Main result | Brier score with search minus without: the dates of a question averaged, then the questions |
| Second | Brier score with search minus the market's |
| Everything else | exploratory: each date by itself, kinds of question, calibration, the average of model and market |

**What it can show.** In the pilot, on 90 other questions, search improved the score by 0.056 (95% interval 0.005 to
0.11), and by 0.035 (-0.02 to 0.09) on their first dates alone. With the spread seen there, this test would detect an
effect of about 0.06 four times out of five. Published effects run from nothing to 0.04, so an
interval that includes zero is quite possible, and would be reported as such. It cannot show that a model beats the
market: the best one in [Prophet Arena](https://arxiv.org/abs/2510.17638) led by 0.003.

## Choices, and whom they follow

| Choice | Follows |
|---|---|
| Forecast 14, 7 and 3 days before the **scheduled** end | Counting back from the day a question settled gives the answer away, since what settles early mostly settled Yes ([Halawi et al.](https://arxiv.org/abs/2402.18563)). Nobody has shown one set of dates to be best; these are among those used to study [market prices](https://arxiv.org/abs/2612.15568). ForecastBench's questions keep its own dates, 8 to 40 days ahead. |
| No forecast before November 1, 2026 | The model's training data ends in October. Telling a model to forget what it knows [does not work](https://www.ijcai.org/proceedings/2026/0650.pdf). |
| Without search too, on every question, and again as of December 25 | A model that remembered the outcomes would score far better than 0.25 in the second. |
| Pages limited by the moment they were **saved** | Date filters on ordinary search engines [let the answer through](https://aclanthology.org/2026.acl-short.65.pdf) for 41% of questions, because pages change after their date. |
| Pages that mention betting odds are kept from the model | [ForecastGym](https://arxiv.org/abs/2611.23045) hides them too: the market is the yardstick, not a source. |
| One question per event, at most four per story and end date | ForecastGym, for the first half |
| Questions that ended without settling stay in, as pending | Dropping them favours [events that came early](https://arxiv.org/abs/2512.07575). |
| Runs, then dates, then questions are averaged | Halawi et al.; [FutureSim](https://arxiv.org/abs/2605.15188) |
| Intervals draw whole stories, on the difference between two forecasters | [Forecast-Dojo](https://github.com/Forecast-Dojo/Forecast-Dojo) does so by event. Drawing settlement days is the check, and the wider interval counts. |
| More questions instead of repeated answers | In Forecast-Dojo, events vary far more than runs do. 40 random questions are asked three times to measure it here. |

The model is not told what day it is by accident: Claude Code adds today's date to every conversation, and `forecast.py`
turns that off.

**Known weaknesses.** Polymarket's scheduled ends and trading volumes are read today, not as they stood on the day of
asking. Many of the questions traded little, so their prices are a weaker yardstick. News is in English, from the sites
that Common Crawl follows.

## Run it

You need an asof server with a corpus that reaches the dates you ask about, and the
[Claude Code](https://claude.com/claude-code) command line.

```bash
ASOF_ALLOW_ANONYMOUS=true ASOF_ARCHIVES='[]' uv run asof serve

cd forecast
Q="questions/forecastbench.jsonl questions/test.jsonl"
uv run python forecast.py $Q --results results/test.jsonl --search http://localhost:8080
uv run python forecast.py $Q --results results/test.jsonl
uv run python score.py $Q --results results/test.jsonl
```

Any agent that speaks MCP can use the same tools, at `http://localhost:8080/mcp/<date>`.

## Files

| | |
|---|---|
| `questions/test.jsonl` | 178 Polymarket questions scheduled to end between November 15 and December 24, 2026 |
| `questions/forecastbench.jsonl` | 28 questions from ForecastBench, under its licence, CC BY-SA 4.0 |
| `questions/clean.jsonl` | the pilot: 107 questions from the same weeks |
| `questions/remembered.jsonl` | 107 questions from May 2026, which the model's training data covers |
| `questions/open.jsonl` | 25 questions that nobody could answer when they were asked |
| `results/index.json` | what the search index held during the test, and the commit the server ran from |
| `results/*_summary.json` | the scores, as `score.py` wrote them |
| `results/*.jsonl` | every forecast: odds, reason, searches, pages shown, tokens, and the commit it ran from |
