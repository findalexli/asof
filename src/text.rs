//! Text to search terms, for pages and queries alike.

use rust_stemmers::{Algorithm, Stemmer};
use rustc_hash::FxHashSet;

const PASSAGE: usize = 700;

/// Words found on most pages. They are only indexed in headlines, which is enough to find "The Who".
const STOPWORDS: &str = "a about after again all also am an and any are as at be been before being between \
    both but by can could did do does down during each few for from had has have he her here him his how i \
    if in into is it its just me more most my no nor not now of off on once only or other our out over own \
    same she should so some such than that the their them then there these they this those through to too \
    under until up very was we were what when where which while who whom why will with would you your";

/// The first Markdown heading, which in this corpus is the headline. Empty if there is none.
pub fn title(text: &str) -> &str {
    let head = &text[..text.floor_char_boundary(5000)];
    head.lines().find_map(|l| l.strip_prefix("# ")).unwrap_or_default().trim()
}

/// Lowercase words of letters and digits.
pub fn words(text: &str, mut each: impl FnMut(&str)) {
    let mut lower = String::new();
    for word in text.split(|c: char| !c.is_alphanumeric()).filter(|w| !w.is_empty() && w.len() <= 40) {
        lower.clear();
        if word.is_ascii() {
            lower.push_str(word);
            lower.make_ascii_lowercase();
        } else {
            lower.extend(word.chars().flat_map(char::to_lowercase));
        }
        each(&lower);
    }
}

/// A headline word is indexed a second time under this name, so that it can count for more.
pub fn in_headline(term: &str) -> String {
    format!("^{term}")
}

pub struct Language {
    stemmer: Stemmer,
    stopwords: FxHashSet<&'static str>,
}

impl Default for Language {
    fn default() -> Self {
        let stopwords = STOPWORDS.split_whitespace().collect();
        Self { stemmer: Stemmer::create(Algorithm::English), stopwords }
    }
}

impl Language {
    pub fn is_stopword(&self, word: &str) -> bool {
        self.stopwords.contains(word)
    }

    pub fn stem(&self, word: &str) -> String {
        self.stemmer.stem(word).into_owned()
    }

    /// The distinct terms of a query. Stopwords count only if there is nothing else.
    pub fn query(&self, query: &str) -> Vec<String> {
        let mut all = vec![];
        words(query, |w| all.push(w.to_string()));
        let mut terms: Vec<String> =
            all.iter().filter(|w| !self.is_stopword(w)).map(|w| self.stem(w)).collect();
        if terms.is_empty() {
            terms = all.iter().map(|w| self.stem(w)).collect();
        }
        terms.sort();
        terms.dedup();
        terms
    }

    /// The run of paragraphs, about 700 characters long, that mentions the most query terms.
    pub fn best_passage(&self, text: &str, terms: &[String]) -> String {
        let mut passages: Vec<String> = vec![];
        for p in text.lines().map(str::trim).filter(|p| p.len() > 30) {
            match passages.last_mut() {
                Some(last) if last.len() + p.len() < PASSAGE => {
                    last.push('\n');
                    last.push_str(p);
                }
                _ => passages.push(p.chars().take(2 * PASSAGE).collect()),
            }
        }
        let score = |passage: &String| {
            let mut counts = vec![0f32; terms.len()];
            words(passage, |w| {
                // Stemming keeps the first letter, so most words can be ruled out without it.
                if terms.iter().any(|t| t.as_bytes()[0] == w.as_bytes()[0]) {
                    let stem = self.stemmer.stem(w);
                    terms.iter().zip(&mut counts).filter(|(t, _)| **t == stem).for_each(|(_, n)| *n += 1.0);
                }
            });
            counts.iter().map(|n| n / (n + 1.0)).sum::<f32>()
        };
        let best = passages.iter().map(score).enumerate().rev().max_by(|a, b| a.1.total_cmp(&b.1));
        match best {
            Some((i, _)) => passages.swap_remove(i),
            None => text.chars().take(PASSAGE).collect(),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn titles_words_and_queries() {
        assert_eq!(title("menu\n# The headline \ntext"), "The headline");
        assert_eq!(title("no heading"), "");
        let mut got = vec![];
        words("Fed's RATE-cut: 0.25% Été", |w| got.push(w.to_string()));
        assert_eq!(got, ["fed", "s", "rate", "cut", "0", "25", "été"]);
        let language = Language::default();
        assert_eq!(language.query("Will the Fed cut rates? rate"), ["cut", "fed", "rate"]);
        assert_eq!(language.query("The Who"), ["the", "who"]);
        assert!(language.query("?!").is_empty());
    }

    #[test]
    fn passages() {
        let filler = "Nothing of interest happens in this long paragraph of filler text. ".repeat(12);
        let text = format!("{filler}\n\nThe bank raised its interest rate by a quarter point.\n\n{filler}");
        let language = Language::default();
        let found = language.best_passage(&text, &language.query("bank rates"));
        assert!(found.contains("quarter point"));
    }
}
