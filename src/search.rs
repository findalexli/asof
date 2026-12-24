//! The best pages for a query among those visible at a cutoff.
//!
//! A page's score is BM25, reduced with its age at the cutoff. The parts are searched by all threads at once,
//! newest first. Each is scanned in windows of 2,048 pages, and for a window the index knows the most each
//! term can add. If all of them together cannot reach the worst page in the top k so far, the window is
//! skipped. Otherwise the terms that matter are added up in a small array, and the others are looked up only
//! for pages that can still make it.
//!
//! Scores are integers while they are added, so the result does not depend on the order of adding.

use std::cmp::Reverse;
use std::collections::BinaryHeap;
use std::ops::Range;
use std::sync::atomic::{AtomicU64, AtomicUsize, Ordering};

use anyhow::Result;
use rayon::prelude::*;
use rustc_hash::FxHashMap;

use crate::corpus::{Corpus, Page};
use crate::part::Part;
use crate::postings::{Entry, List, impact, length_code};
use crate::text::{Language, in_headline, title, words};
use crate::url;

const WINDOW: usize = 2048;
/// What a word in the headline adds, next to 1 for the same word in the text. Chosen with eval/known_item.py.
const HEADLINE: f64 = 0.25;
/// Scores add up to at most 2^40, which leaves a term that is on every page still worth something.
const FULL_SCORE: f64 = (1u64 << 40) as f64;

pub struct Hit {
    pub score: f32,
    pub page: Page,
    pub passage: String,
}

pub struct Query<'a> {
    pub text: &'a str,
    pub cutoff: i64,
    pub limit: usize,
    pub sites: &'a [String],
    pub per_site: usize, // most results from one site, 0 for any number
}

/// BM25 has no sense of time, and a query is usually about what was news at the cutoff. Pages lose up to 40%
/// of their score as they age, half of that in the first year.
pub fn recency(saved: i64, cutoff: i64) -> f64 {
    let years = (cutoff - saved) as f64 / (365 * 86_400) as f64;
    0.6 + 0.4 * 0.5f64.powf(years)
}

/// A query term: its share of the score and where its postings are in each part.
struct Term {
    text: String,
    headline: bool, // matches or does not, however often the word occurs
    weight: f64,
    entries: Vec<Option<Entry>>,
}

/// How well a page matches a term, from 0 to 1.
fn matches(headline: bool, count: u32, penalty: f32) -> f32 {
    if headline { 1.0 } else { impact(count, penalty) }
}

/// (score, part, page). Ties go to the newer part, then to the earlier page, so that results are repeatable.
type Ranked = (u64, Reverse<usize>, Reverse<u32>);

impl Corpus {
    pub fn search(&self, q: &Query) -> Result<Vec<Hit>> {
        let wanted = Language::default().query(q.text);
        let (terms, unit) = self.terms(&wanted, q.cutoff);
        let ranges = self.page_ranges(q)?;
        for (part, entry) in terms.iter().flat_map(|t| self.parts.iter().zip(&t.entries)) {
            entry.iter().for_each(|e| part.prefetch(e));
        }
        let mut wide = q.limit * if q.per_site > 0 { 3 } else { 1 };
        let best = loop {
            let found = self.top(&terms, &ranges, q.cutoff, wide);
            let exhausted = found.len() < wide;
            let kept = self.spread(found, q.per_site)?;
            if exhausted || kept.len() >= q.limit {
                break kept;
            }
            wide *= 4; // a few sites hold most of the first places
        };
        let best = &best[..best.len().min(q.limit)];
        let pages = self.load(&best.iter().map(|r| (r.1.0, r.2.0)).collect::<Vec<_>>())?;
        let hits = pages.into_par_iter().zip(best).map_init(Language::default, |language, (page, ranked)| {
            let passage = language.best_passage(&page.text, &wanted);
            Hit { score: (ranked.0 as f64 * unit) as f32, page, passage }
        });
        Ok(hits.collect())
    }

    /// Drop pages beyond the first `per_site` of a site.
    fn spread(&self, mut found: Vec<Ranked>, per_site: usize) -> Result<Vec<Ranked>> {
        if per_site > 0 {
            let urls = self.urls(&found.iter().map(|r| (r.1.0, r.2.0)).collect::<Vec<_>>())?;
            let mut sites = urls.iter().map(|u| url::site(u));
            let mut seen: FxHashMap<String, usize> = FxHashMap::default();
            found.retain(|_| {
                let n = seen.entry(sites.next().unwrap()).or_default();
                *n += 1;
                *n <= per_site
            });
        }
        Ok(found)
    }

    /// Weigh the terms by how rare they are among the pages saved by the cutoff. Also returns what one unit of
    /// an integer score is worth.
    fn terms(&self, words: &[String], cutoff: i64) -> (Vec<Term>, f64) {
        // A month that the cutoff falls in is counted page by page, so that nothing later plays a part.
        let saved = |part: &Part, page: u32| part.saved(page) as i64 <= cutoff;
        let over = |part: &Part| part.last as i64 <= cutoff;
        let reached: Vec<&Part> = self.parts.iter().filter(|p| p.first as i64 <= cutoff).collect();
        let count = |p: &&Part| {
            if over(p) { p.pages as usize } else { (0..p.pages).filter(|x| saved(p, *x)).count() }
        };
        let pages: usize = reached.par_iter().map(count).sum();

        let headlines = words.iter().map(|w| (in_headline(w), true));
        let names: Vec<(String, bool)> = words.iter().map(|w| (w.clone(), false)).chain(headlines).collect();
        let mut terms: Vec<Term> = names
            .into_par_iter()
            .map(|(text, headline)| {
                let find = |p: &Part| {
                    let entry = p.find(&text).filter(|_| p.first as i64 <= cutoff)?;
                    let mut n = if over(p) { entry.size } else { 0 };
                    if !over(p) {
                        p.list(&entry).each(&(0..p.pages), |page, _| n += saved(p, page) as usize);
                    }
                    Some((entry, n))
                };
                let found: Vec<Option<(Entry, usize)>> = self.parts.par_iter().map(find).collect();
                let on: usize = found.iter().flatten().map(|(_, n)| n).sum();
                let rarity = (((pages - on) as f64 + 0.5) / (on as f64 + 0.5)).ln_1p();
                let weight = if on == 0 { 0.0 } else { rarity * if headline { HEADLINE } else { 1.0 } };
                Term { text, headline, weight, entries: found.into_iter().map(|f| Some(f?.0)).collect() }
            })
            .collect();
        terms.retain(|t| t.weight > 0.0);
        let unit = terms.iter().map(|t| t.weight).sum::<f64>() / FULL_SCORE;
        terms.iter_mut().for_each(|t| t.weight /= unit);
        (terms, unit)
    }

    /// The pages to search in each part: none if it is from after the cutoff, else all or those of some sites.
    fn page_ranges(&self, q: &Query) -> Result<Vec<Vec<Range<u32>>>> {
        let bounds: Vec<(String, String)> = q.sites.iter().map(|s| url::domain_range(s)).collect();
        let ranges = |p: &Part| {
            if p.first as i64 > q.cutoff {
                return Ok(vec![]);
            }
            if q.sites.is_empty() {
                return Ok(std::iter::once(0..p.pages).collect());
            }
            let mut all: Vec<Range<u32>> =
                bounds.iter().map(|(a, b)| Ok(p.first_from(a)?..p.first_from(b)?)).collect::<Result<_>>()?;
            all.sort_by_key(|r| r.start);
            let mut apart: Vec<Range<u32>> = vec![]; // one site may be part of another
            for r in all {
                match apart.last_mut().filter(|last| r.start <= last.end) {
                    Some(last) => last.end = last.end.max(r.end),
                    None => apart.push(r),
                }
            }
            Ok(apart)
        };
        self.parts.par_iter().map(ranges).collect()
    }

    fn top(&self, terms: &[Term], ranges: &[Vec<Range<u32>>], cutoff: i64, limit: usize) -> Vec<Ranked> {
        if limit == 0 {
            return vec![];
        }
        let bar = Bar { limit, score: AtomicU64::new(0) };
        let next = AtomicUsize::new(0);
        let mut top: Vec<Ranked> = rayon::broadcast(|_| {
            let mut best = BinaryHeap::new();
            loop {
                let i = next.fetch_add(1, Ordering::Relaxed);
                if i >= self.parts.len() {
                    return best.into_iter().map(|Reverse(r)| r).collect::<Vec<Ranked>>();
                }
                self.scan(i, terms, &ranges[i], cutoff, &bar, &mut best);
            }
        })
        .concat();
        top.sort_unstable_by(|a, b| b.cmp(a));
        top.truncate(limit);
        top
    }

    fn scan(
        &self,
        i: usize,
        terms: &[Term],
        ranges: &[Range<u32>],
        cutoff: i64,
        bar: &Bar,
        best: &mut BinaryHeap<Reverse<Ranked>>,
    ) {
        let part = &self.parts[i];
        let mut lists: Vec<(List, &Term)> =
            terms.iter().filter_map(|t| Some((part.list(t.entries[i].as_ref()?), t))).collect();
        if lists.is_empty() {
            return;
        }
        let lengths = part.lengths();
        let worth = |t: &Term, page: u32, n: u32| {
            matches(t.headline, n, self.penalties[lengths[page as usize] as usize])
        };
        // Scores below are before age is taken into account. In this part, age leaves at most this share.
        let youngest = recency((part.last as i64).min(cutoff), cutoff);
        let needed = || (bar.score.load(Ordering::Relaxed) as f64 / youngest) as u64;

        let mut sums = vec![0u64; WINDOW];
        let mut order: Vec<(u64, usize)> = vec![]; // (most it can add, list), smallest first
        let mut running: Vec<(u32, u64)> = vec![]; // (page, score so far)
        for window in ranges
            .iter()
            .flat_map(|r| r.clone().step_by(WINDOW).map(|start| start..r.end.min(start + WINDOW as u32)))
        {
            order.clear();
            for (l, (list, term)) in lists.iter_mut().enumerate() {
                let most = list.bound(&window, |page, n| worth(term, page, n));
                if most > 0.0 {
                    order.push(((term.weight * most as f64) as u64 + 2, l)); // 2 covers rounding
                }
            }
            order.sort_unstable();
            // Terms that together cannot lift a page to the bar are not worth scanning for.
            let (mut minor, mut rest, wanted) = (0, 0, needed());
            while minor < order.len() && rest + order[minor].0 < wanted {
                rest += order[minor].0;
                minor += 1;
            }
            if minor == order.len() {
                continue;
            }
            for (_, l) in &order[minor..] {
                let (list, term) = &mut lists[*l];
                list.each(&window, |page, n| {
                    sums[(page - window.start) as usize] +=
                        (term.weight * worth(term, page, n) as f64) as u64;
                });
            }
            running.clear();
            let enough = wanted.saturating_sub(rest).max(1);
            let summed = sums.iter().enumerate().filter(|(_, sum)| **sum >= enough);
            running.extend(summed.map(|(p, sum)| (window.start + p as u32, *sum)));
            sums.fill(0);
            for (most, l) in order[..minor].iter().rev() {
                let (list, term) = &mut lists[*l];
                list.join(
                    &mut running,
                    |r| r.0,
                    |(page, score), n| {
                        *score += (term.weight * worth(term, *page, n) as f64) as u64;
                    },
                );
                rest -= most;
                let wanted = needed();
                running.retain(|(_, score)| score + rest >= wanted);
            }
            for (page, score) in &running {
                if *score >= needed() && self.is_visible(i, *page, cutoff) {
                    let aged = (*score as f64 * recency(part.saved(*page) as i64, cutoff)) as u64;
                    bar.offer(best, (aged, Reverse(i), Reverse(*page)));
                }
            }
        }
    }

    /// Score pages found elsewhere, given as (text, saved), exactly as if they were in the corpus.
    pub fn score(&self, query: &str, cutoff: i64, pages: &[(String, i64)]) -> Vec<(f32, String)> {
        let language = Language::default();
        let wanted = language.query(query);
        let (terms, unit) = self.terms(&wanted, cutoff);
        pages
            .iter()
            .map(|(text, saved)| {
                let (counts, length) = count(&language, text);
                let penalty = self.penalties[length_code(length) as usize];
                let share = |t: &Term| {
                    counts
                        .get(&t.text)
                        .map_or(0, |n| (t.weight * matches(t.headline, *n, penalty) as f64) as u64)
                };
                let aged = (terms.iter().map(share).sum::<u64>() as f64 * recency(*saved, cutoff)) as u64;
                ((aged as f64 * unit) as f32, language.best_passage(text, &wanted))
            })
            .collect()
    }
}

/// The score a page must reach to be among the best, shared by all threads.
struct Bar {
    limit: usize,
    score: AtomicU64,
}

impl Bar {
    fn offer(&self, best: &mut BinaryHeap<Reverse<Ranked>>, page: Ranked) {
        if best.len() == self.limit {
            if best.peek().is_some_and(|worst| page < worst.0) {
                return;
            }
            best.pop();
        }
        best.push(Reverse(page));
        if best.len() == self.limit {
            self.score.fetch_max(best.peek().unwrap().0.0, Ordering::Relaxed);
        }
    }
}

/// Term counts and length of a text, as writer.rs puts them in the index.
fn count(language: &Language, text: &str) -> (FxHashMap<String, u32>, usize) {
    let (mut counts, mut length) = (FxHashMap::default(), 0);
    words(title(text), |w| *counts.entry(in_headline(&language.stem(w))).or_insert(0) += 1);
    words(text, |w| {
        if !language.is_stopword(w) {
            *counts.entry(language.stem(w)).or_insert(0) += 1;
            length += 1;
        }
    });
    counts.values_mut().for_each(|n| *n = (*n).min(255));
    (counts, length)
}
