"""Draw the README figures (docs/metrics.svg, docs/corpus.svg) from the committed results in eval/results/.

python docs/make_figures.py
"""

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RES = ROOT / "eval/results"
OUT = ROOT / "docs"

# Perplexity Time Machine launch post (2026-11-25): prediction-market and news query sets.
PPLX = {
    "flag": {"Prediction markets": 0.44, "News": 0.21},
    "qflag": {"Prediction markets": 3.8, "News": 2.0},
    "dated": {"Prediction markets": 99.5, "News": 99.0},
}
RUNS = {
    "Prediction markets": "polymarket_index_asof_n100_s1_full_norerank.json",
    "News": "news_hybrid_asof_n100_s1_full.json",
}

STYLE = """<style>
text{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Helvetica,Arial,sans-serif;fill:#191919}
.mute{fill:#666666}.grid{stroke:#e2e2e2}.axis{stroke:#bdbdbd}.ci{stroke:#191919}
.s1{fill:#257de0}.s2{fill:#f47230}.ref{fill:#b8b8b8}.bg{fill:#ffffff}
@media (prefers-color-scheme: dark){
text{fill:#efefef}.mute{fill:#9c9c9c}.grid{stroke:#333333}.axis{stroke:#555555}.ci{stroke:#efefef}
.s1{fill:#338ced}.s2{fill:#e76624}.ref{fill:#6b6b6b}.bg{fill:#0d1117}}
</style>"""


def svg(w, h, body):
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}">{STYLE}'
        f'<rect class="bg" width="{w}" height="{h}" rx="8"/>{body}</svg>\n'
    )


def bar(x, y, w, h, cls):
    """Horizontal bar with a 4px rounded data end, square at the baseline."""
    if w <= 0:
        return f'<rect class="{cls}" x="{x}" y="{y}" width="1.5" height="{h}"/>'
    r = min(4, w / 2, h / 2)
    return (
        f'<path class="{cls}" d="M{x},{y} H{x + w - r} Q{x + w},{y} {x + w},{y + r} V{y + h - r} '
        f'Q{x + w},{y + h} {x + w - r},{y + h} H{x} Z"/>'
    )


def metrics():
    ours = {}
    for name, f in RUNS.items():
        m = json.loads((RES / f).read_text())["metrics"]
        d = json.loads((RES / "redate_pages.json").read_text())[f]
        ours[name] = {
            "flag": (m["pct_pages_flagged"], m["pct_pages_flagged_ci95"], m["pages"]),
            "qflag": (m["pct_queries_with_flag"], m["pct_queries_with_flag_ci95"], m["queries"]),
            "dated": (d["with_date_after_pct"], d["after_ci95"], d["pages"]),
        }
    panels = [
        ("flag", "Pages flagged as post-cutoff", "lower is better", 1.0, lambda v: f"{v:.2f}%"),
        ("qflag", "Queries with a flagged page", "lower is better", 6.0, lambda v: f"{v:.1f}%"),
        ("dated", "Pages with a publication date", "higher is better", 100.0, lambda v: f"{v:.1f}%"),
    ]
    W, pw, gap, left = 960, 280, 40, 24
    track, bh = 170, 14
    o = []
    o.append(
        f'<text x="{left}" y="34" font-size="17" font-weight="600">Leakage metrics vs Perplexity Time Machine</text>'
    )
    o.append(
        f'<text class="mute" x="{left}" y="56" font-size="13">100 queries per set; whiskers are 95% Wilson intervals. '
        "Perplexity's figures are as reported, on its own 1,000-query sets: not like for like.</text>"
    )
    lx = left
    for cls, lab in (("s1", "open-timetravel"), ("ref", "Perplexity (reported)")):
        o.append(f'<rect class="{cls}" x="{lx}" y="70" width="12" height="12" rx="2"/>')
        o.append(f'<text x="{lx + 18}" y="81" font-size="13">{lab}</text>')
        lx += 150 if cls == "s1" else 170
    for i, (k, title, sub, mx, fmt) in enumerate(panels):
        x0 = left + i * (pw + gap)
        o.append(f'<text x="{x0}" y="118" font-size="14" font-weight="600">{title}</text>')
        o.append(f'<text class="mute" x="{x0}" y="136" font-size="12">{sub}</text>')
        y = 160
        for name in RUNS:
            v, ci, n = ours[name][k]
            o.append(f'<text x="{x0}" y="{y}" font-size="13" font-weight="600">{name}</text>')
            y += 10
            bx = x0
            o.append(f'<line class="axis" x1="{bx}" x2="{bx}" y1="{y - 2}" y2="{y + 2 * bh + 10}"/>')
            o.append(bar(bx, y, v / mx * track, bh, "s1"))
            cx0, cx1, cy = bx + ci[0] / mx * track, bx + min(ci[1], mx) / mx * track, y + bh / 2
            o.append(f'<g class="ci" stroke-width="1.5"><line x1="{cx0}" x2="{cx1}" y1="{cy}" y2="{cy}"/>')
            o.append(
                f'<line x1="{cx0}" x2="{cx0}" y1="{cy - 5}" y2="{cy + 5}"/><line x1="{cx1}" x2="{cx1}" y1="{cy - 5}" y2="{cy + 5}"/></g>'
            )
            o.append(f'<text x="{bx + track + 10}" y="{y + 11}" font-size="13" font-weight="600">{fmt(v)}</text>')
            y += bh + 6
            pv = PPLX[k][name]
            o.append(bar(bx, y, pv / mx * track, bh, "ref"))
            o.append(f'<text class="mute" x="{bx + track + 10}" y="{y + 11}" font-size="13">{fmt(pv)}</text>')
            y += bh + 26
    return svg(W, 305, "".join(o))


def corpus():
    rows = json.loads((RES / "corpus_months.json").read_text())
    months = sorted({r["month"] for r in rows})
    by = {(r["month"], r["source"]): r["docs"] for r in rows}
    tot = {m: sum(by.get((m, s), 0) for s in ("ccnews-atl", "ccnews-hf")) for m in months}
    all_docs = sum(tot.values())
    W, H, left, right, top, bottom = 960, 330, 56, 24, 96, 48
    pw, ph = W - left - right, H - top - bottom
    ymax = 4.0e6
    step = pw / len(months)
    bw = max(1.0, step - 2)
    o = []
    o.append(
        f'<text x="24" y="34" font-size="17" font-weight="600">{all_docs / 1e6:.1f} million news pages, '
        "by month of capture</text>"
    )
    o.append(
        '<text class="mute" x="24" y="56" font-size="13">Common Crawl CC-NEWS via two Hugging Face mirrors, '
        "ingested into one local store (eval/results/corpus_months.json).</text>"
    )
    lx = 24
    for cls, lab in (("s1", "commoncrawl/atlantic-cc-v1.0"), ("s2", "AbedGarra/ccnews2024plus")):
        o.append(f'<rect class="{cls}" x="{lx}" y="68" width="12" height="12" rx="2"/>')
        o.append(f'<text x="{lx + 18}" y="79" font-size="13">{lab}</text>')
        lx += 240
    for t in range(0, 5):
        y = top + ph - t * 1e6 / ymax * ph
        o.append(f'<line class="grid" x1="{left}" x2="{W - right}" y1="{y}" y2="{y}"/>')
        o.append(f'<text class="mute" x="{left - 8}" y="{y + 4}" font-size="12" text-anchor="end">{t}M</text>')
    for i, m in enumerate(months):
        x = left + i * step
        y = top + ph
        for s, cls in (("ccnews-atl", "s1"), ("ccnews-hf", "s2")):
            v = by.get((m, s), 0)
            if not v:
                continue
            h = v / ymax * ph
            gap = 2 if y < top + ph else 0
            o.append(
                f'<rect class="{cls}" x="{x:.1f}" y="{y - h + gap:.1f}" width="{bw:.1f}" height="{max(0, h - gap):.1f}"/>'
            )
            y -= h
        if m.endswith("-01"):
            o.append(f'<text class="mute" x="{x:.1f}" y="{top + ph + 18}" font-size="12">{m[:4]}</text>')
    o.append(f'<line class="axis" x1="{left}" x2="{W - right}" y1="{top + ph}" y2="{top + ph}"/>')
    return svg(W, H, "".join(o))


if __name__ == "__main__":
    (OUT / "metrics.svg").write_text(metrics())
    (OUT / "corpus.svg").write_text(corpus())
    print("wrote", OUT / "metrics.svg", OUT / "corpus.svg")
