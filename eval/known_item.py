"""Does search find a page we know is there?

Draws random articles, searches for half the words of each headline, or for a sentence from the middle
of the text, and checks whether a page with the same headline is in the top 10.

    python eval/known_item.py data/corpus --n 500
"""

import argparse
import json
import random
import re
from pathlib import Path

from asof._engine import Corpus

WORDS = "said government people company police president court school market team city health".split()


def sample(corpus: Corpus, n: int, rng: random.Random) -> list:
    """Articles spread over the whole corpus: random days, random common words, random ranks."""
    months = [p for p in corpus.parts if p[1] > 1000]
    out = []
    while len(out) < n:
        _, _, first, last = rng.choice(months)
        t = rng.randrange(first, last)
        found = corpus.search(rng.choice(WORDS), t, 50)
        page = rng.choice(found) if found else None
        if page and len(page.title.split()) >= 6 and page.title.isascii():
            out.append((page, t))
    return out


def headline_words(page, rng) -> str:
    words = page.title.split()
    kept = sorted(rng.sample(range(len(words)), max(3, len(words) // 2)))
    return " ".join(words[i] for i in kept)


def middle_sentence(page, rng) -> str | None:
    sentences = [
        s
        for s in re.split(r"(?<=[.!?])\s+", page.text)
        if 60 < len(s) < 200 and s.isascii() and "\n" not in s
    ]
    return sentences[len(sentences) // 2] if len(sentences) > 3 else None


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("corpus")
    p.add_argument("--n", type=int, default=500)
    a = p.parse_args()
    corpus, rng = Corpus(a.corpus), random.Random(1)
    pages, out = sample(corpus, a.n, rng), {"pages_searched": len(corpus)}
    for name, make in (("headline words", headline_words), ("sentence from the text", middle_sentence)):
        ranks = []
        for page, t in pages:
            if query := make(page, rng):
                titles = [h.title for h in corpus.search(query, t, 10)]
                ranks.append(titles.index(page.title) + 1 if page.title in titles else None)
        found = [r for r in ranks if r]
        out[name] = {
            "queries": len(ranks),
            "first": round(sum(r == 1 for r in found) / len(ranks), 3),
            "in_top_10": round(len(found) / len(ranks), 3),
        }
    (Path(__file__).parent / "results/known_item.json").write_text(json.dumps(out, indent=1))
    print(json.dumps(out, indent=1))


if __name__ == "__main__":
    main()
