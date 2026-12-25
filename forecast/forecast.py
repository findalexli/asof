"""Ask a Claude model for the probability of each question, as of each of its dates.

    python forecast/forecast.py questions/test.jsonl --results results/test.jsonl --search http://localhost:8080
    python forecast/forecast.py questions/test.jsonl --results results/test.jsonl

With --search the model gets two tools, search and read, from asof's /mcp/<date> address, and no others. Without it,
the model has only its memory. Runs through the `claude` command line; answers already in the results are kept.
"""

import argparse
import json
import os
import random
import re
import subprocess
import tempfile
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote

INSTRUCTIONS = """You forecast real events. It is {day}, 00:00 UTC, and nothing after that has happened yet.
{means}
Give the probability that the question below resolves Yes under its rules.

Read the rules closely, since they decide more questions than the headline does. Start from how often such things
happen in the time that is left, then adjust for what is particular to this case. Look for the strongest reason you
could be wrong before you settle on a number. You are scored with the Brier score, so say what you believe: neither
hedge toward 50% nor round up to certainty."""
SEARCH = """Your tools search and read the news as it stood at that moment, almost all of it in English. Look up the
current state of affairs, not only the background, and stop when more reading would not change your number. Do not look for or use betting odds or
prediction market prices: your number will be compared with them."""
MEMORY = "You have no tools. Work from what you know."
ANSWER = {
    "type": "object",
    "properties": {
        "probability": {"type": "number", "minimum": 0, "maximum": 1},
        "why": {
            "type": "string",
            "description": "What decided the number, in at most 50 words. Your own words, no quotations.",
        },
    },
    "required": ["probability", "why"],
}
TOOLS = ["mcp__asof__search", "mcp__asof__read"]
# News sites report the odds the model is compared with, so pages that mention them are kept from it.
WITHOUT = [
    "polymarket",
    "kalshi",
    "predictit",
    "prediction market",
    "betting market",
    "betting odds",
    "metaculus",
]


def ask(question: dict, at: str, api: str | None, model: str, effort: str) -> tuple[dict, list[dict]]:
    """The answer, and everything that was said on the way to it."""
    prompt = (
        f"Question: {question['question']}\n\nRules:\n{question['rules']}\n\n"
        f"Opened {question['opened'][:10]}, scheduled to end {question['ends'][:10]}."
    )
    address = f"{api}/mcp/{at.replace('+00:00', 'Z')}?without={quote(','.join(WITHOUT))}"
    servers = {"asof": {"type": "http", "url": address}} if api else {}
    command = [
        *("claude", "-p", "--model", model, "--effort", effort),
        *("--system-prompt", INSTRUCTIONS.format(day=at[:10], means=SEARCH if api else MEMORY)),
        *("--json-schema", json.dumps(ANSWER)),
        *("--mcp-config", json.dumps({"mcpServers": servers}), "--strict-mcp-config"),
        *("--tools", "", "--setting-sources", "", "--no-session-persistence"),
        *("--output-format", "stream-json", "--verbose"),
        *(("--allowedTools", *TOOLS) if api else ()),
    ]
    # Claude Code tells the model today's date, which would give the replay away.
    environment = os.environ | {"CLAUDE_CODE_DISABLE_CURRENT_DATE": "1"}
    with tempfile.TemporaryDirectory() as empty:
        out = subprocess.run(
            command, input=prompt, capture_output=True, text=True, timeout=1800, cwd=empty, env=environment
        )
    said = [json.loads(line) for line in out.stdout.splitlines() if line.startswith("{")]
    end = next((m for m in said if m["type"] == "result"), None)
    if not end or not end.get("structured_output"):
        raise RuntimeError(f"no answer: {(out.stderr or str(end))[-300:]}")
    given = next(m for m in said if m.get("subtype") == "init")["tools"]
    assert sorted(t for t in given if t != "StructuredOutput") == sorted(TOOLS if api else []), given
    return end, said


def read_and_searched(said: list[dict], at: str) -> dict:
    """The searches made, the pages they showed, and the pages opened. Every page must have been saved by the date."""
    calls, searches, opened = {}, [], []
    for m in said:
        for part in m["message"]["content"] if m["type"] in ("assistant", "user") else []:
            if not isinstance(part, dict):
                continue
            if part["type"] == "tool_use" and part["name"] in TOOLS:
                calls[part["id"]] = part
            elif part["type"] == "tool_result" and part["tool_use_id"] in calls:
                call = calls[part["tool_use_id"]]
                body = part["content"]
                text = body if isinstance(body, str) else "".join(b.get("text", "") for b in body)
                shown = "" if text.startswith("Could not read") else text.lower()
                assert not any(w in shown for w in WITHOUT), "a page with betting odds was shown"
                for saved in re.findall(r"^saved (\S{16})", text, re.M):
                    assert saved <= at[:16], f"a page saved {saved} was shown as of {at}"
                if call["name"] == TOOLS[0]:
                    shown = re.findall(r"^(.+)\n(https?://\S+)\nsaved (\S{16})", text, re.M)
                    pages = [{"title": t[:160], "url": u, "saved": s} for t, u, s in shown]
                    searches.append({"query": call["input"].get("query"), "pages": pages})
                else:
                    opened.append(call["input"].get("url"))
    return {"searches": searches, "opened": opened}


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("questions", type=Path, nargs="+")
    p.add_argument("--results", type=Path, required=True)
    p.add_argument(
        "--search", metavar="API", help="address of an asof API; without it the model has no tools"
    )
    p.add_argument("--model", default="claude-opus-5-6")
    p.add_argument("--effort", default="medium")
    p.add_argument(
        "--at", help="ask as of this day instead, such as 2026-12-25: without search, a test of memory"
    )
    p.add_argument("--dates", type=int, help="only the first so many dates of each question")
    p.add_argument("--runs", type=int, default=1, help="ask each question this many times")
    p.add_argument("--sample", type=int, help="only a random so many questions")
    p.add_argument("--workers", type=int, default=4)
    p.add_argument(
        "--transcripts", type=Path, default=Path("data/forecasts"), help="article text; not for sharing"
    )
    a = p.parse_args()

    commit = subprocess.run(
        ["git", "describe", "--always", "--dirty"], capture_output=True, text=True
    ).stdout.strip()
    setting = {"search": bool(a.search), "model": a.model, "effort": a.effort}
    a.results.parent.mkdir(parents=True, exist_ok=True)
    a.transcripts.mkdir(parents=True, exist_ok=True)
    known = [json.loads(line) for line in a.results.read_text().splitlines()] if a.results.exists() else []
    done = Counter((r["id"], r["at"]) for r in known if all(r[k] == v for k, v in setting.items()))
    questions = [json.loads(line) for f in a.questions for line in f.read_text().splitlines()]
    if a.sample:
        questions = random.Random(0).sample(questions, a.sample)
    asked = [(q, x["at"]) for q in questions for x in q["ask"][: a.dates]]
    if a.at:
        asked = [(q, f"{a.at}T00:00:00+00:00") for q in questions if q["ends"][:10] < a.at]
    todo = [(q, at) for q, at in asked for _ in range(a.runs - done[q["id"], at])]
    lock = threading.Lock()

    def run(job: tuple[dict, str]) -> None:
        q, at = job
        start = time.monotonic()
        try:
            end, said = ask(q, at, a.search, a.model, a.effort)
            seen = read_and_searched(said, at)
        except (RuntimeError, subprocess.TimeoutExpired) as e:
            print("FAILED", q["question"][:70], str(e)[:300], flush=True)
            return
        used = end["usage"]
        row = {"id": q["id"], "at": at} | setting | end["structured_output"] | seen
        row |= {
            "seconds": round(time.monotonic() - start),
            "dollars": round(end["total_cost_usd"], 4),
            "tokens_in": used["input_tokens"]
            + used["cache_creation_input_tokens"]
            + used["cache_read_input_tokens"],
            "tokens_out": used["output_tokens"],
            "commit": commit,
        }
        name = f"{q['id']}-{at[:10]}-{'search' if a.search else 'memory'}-{end['session_id'][:8]}.jsonl"
        (a.transcripts / name).write_text("\n".join(map(json.dumps, said)))
        with lock, a.results.open("a") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
        print(
            f"{row['probability']:.2f} {at[:10]} {row['seconds']:4}s ${row['dollars']:.2f}",
            q["question"][:70],
            flush=True,
        )

    with ThreadPoolExecutor(a.workers) as pool:
        list(pool.map(run, todo))


if __name__ == "__main__":
    main()
