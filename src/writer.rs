//! Building a month.

use std::fs;
use std::io::{BufWriter, Write};
use std::path::{Path, PathBuf};

use anyhow::{Result, ensure};
use rayon::prelude::*;
use rustc_hash::FxHashMap;
use xxhash_rust::xxh3::xxh3_64;

use crate::codec::{put_str, put_varint};
use crate::disk::Partial;
use crate::part::{IndexWriter, Section, about, text_frame_entry};
use crate::postings::{DictionaryWriter, encode, impact, length_code, penalties};
use crate::text::{Language, in_headline, title, words};
use crate::url;

const DAY: i64 = 86_400;
const TEXT_FRAME: usize = 4 << 20;
const URL_FRAME: usize = 64 << 10;
const CHUNK: usize = 16_384; // pages indexed together by one thread

pub struct Row {
    pub url: String,
    pub text: String,
    pub saved: i64,
    pub published: Option<i64>,
}

/// A page waiting for the rest of its month, lightly compressed.
struct Draft {
    key: String,
    url: String,
    saved: u32,
    published: u16,
    hash: u64,
    text: Box<[u8]>, // boxed: a Vec would keep the room it was compressed in
}

pub struct PartWriter {
    index: PathBuf,
    text: PathBuf,
    source: String,
    level: i32,
    drafts: Vec<Draft>,
}

impl PartWriter {
    /// `level` is zstd's, up to 19. Higher levels take longer to write but no longer to read.
    pub fn create(index: &Path, text: &Path, name: &str, source: &str, level: i32) -> Result<Self> {
        ensure!(!name.is_empty() && !name.contains(['/', '.']), "{name:?} is not a name for a part");
        fs::create_dir_all(index)?;
        fs::create_dir_all(text)?;
        let (index, text) = (index.join(format!("{name}.index")), text.join(format!("{name}.text.zst")));
        ensure!(!index.exists(), "{name} is already in the corpus");
        Ok(Self { index, text, source: source.to_string(), level, drafts: vec![] })
    }

    pub fn add(&mut self, rows: Vec<Row>) -> Result<()> {
        let drafts = rows.into_par_iter().map(|r| {
            ensure!((0..u32::MAX as i64).contains(&r.saved), "{} has an impossible save time", r.url);
            // A page cannot have been published after it was saved. One day is allowed for time zones.
            let published = r.published.filter(|p| *p <= r.saved + DAY).map_or(0, |p| p / DAY);
            Ok(Draft {
                key: url::key(&r.url),
                saved: r.saved as u32,
                published: u16::try_from(published).unwrap_or(0),
                hash: xxh3_64(r.text.as_bytes()),
                text: zstd::bulk::compress(r.text.as_bytes(), 1)?.into_boxed_slice(),
                url: r.url.replace(['\n', '\r'], ""),
            })
        });
        self.drafts.extend(drafts.collect::<Result<Vec<_>>>()?);
        Ok(())
    }

    /// Write the month and return its number of pages.
    pub fn finish(self) -> Result<usize> {
        let mut pages = self.drafts;
        ensure!(!pages.is_empty(), "no pages to write to {}", self.index.display());
        ensure!(pages.len() < 1 << 31, "too many pages for one part");
        let order = |d: &Draft| (d.saved, d.hash);
        pages.par_sort_by(|a, b| a.key.cmp(&b.key).then(order(a).cmp(&order(b))));
        pages.dedup_by(|b, a| a.key == b.key && order(a) == order(b));

        let (index, index_file) = Partial::create(&self.index)?;
        let (text, text_file) = Partial::create(&self.text)?;
        let mut texts = BufWriter::new(text_file);
        let (mut frames, mut chunks) = (vec![], vec![]);
        for batch in pages.chunks_mut(CHUNK * rayon::current_num_threads()) {
            let done: Vec<_> =
                batch.par_chunks_mut(CHUNK).map(|drafts| build(drafts, self.level)).collect::<Result<_>>()?;
            for (compressed, table, chunk) in done {
                texts.write_all(&compressed)?;
                frames.extend(table);
                chunks.push(chunk);
            }
        }

        let mut out = IndexWriter::new(index_file);
        let lengths: Vec<u8> = chunks.iter().flat_map(|c| &c.lengths).copied().collect();
        write_postings(&chunks, &lengths, &mut out)?;
        drop(chunks);
        write_urls(&pages, self.level, &mut out)?;
        out.write(&frames)?;
        out.end(Section::TextFrames);
        out.write(&pages.iter().flat_map(|p| p.saved.to_le_bytes()).collect::<Vec<_>>())?;
        out.end(Section::Saved);
        out.write(&pages.iter().flat_map(|p| p.published.to_le_bytes()).collect::<Vec<_>>())?;
        out.end(Section::Published);
        out.write(&lengths)?;
        out.end(Section::Lengths);
        let first = pages.iter().map(|p| p.saved).min().unwrap_or(0);
        let last = pages.iter().map(|p| p.saved).max().unwrap_or(0);
        out.write(&about(&self.source, pages.len(), first, last))?;
        out.end(Section::About);
        let index_file = out.finish()?;
        text.publish(texts.into_inner()?)?;
        index.publish(index_file)?; // last: a month counts once its index is there
        Ok(pages.len())
    }
}

/// Postings of up to 16,384 pages, by term.
struct Chunk {
    terms: Vec<String>, // sorted
    starts: Vec<u32>,
    pages: Vec<u16>,
    counts: Vec<u8>,
    lengths: Vec<u8>,
}

/// Compress and index a run of pages: (text frames, their entries in the frame table, postings).
fn build(drafts: &mut [Draft], level: i32) -> Result<(Vec<u8>, Vec<u8>, Chunk)> {
    let texts: Vec<String> = drafts
        .iter_mut()
        .map(|d| Ok(String::from_utf8(zstd::decode_all(&*std::mem::take(&mut d.text))?)?))
        .collect::<Result<_>>()?;
    // Even frames, so that a run does not end in a small one that compresses badly.
    let total: usize = texts.iter().map(String::len).sum();
    let target = total.div_ceil(total.div_ceil(TEXT_FRAME).max(1));
    let (mut compressed, mut table, mut frame, mut start) = (vec![], vec![], String::new(), 0);
    for (i, text) in texts.iter().enumerate() {
        frame += text;
        if frame.len() >= target || i + 1 == texts.len() {
            let bytes = zstd::bulk::compress(frame.as_bytes(), level)?;
            let sizes: Vec<usize> = texts[start..=i].iter().map(String::len).collect();
            text_frame_entry(&bytes, &sizes, &mut table);
            compressed.extend(bytes);
            frame.clear();
            start = i + 1;
        }
    }
    Ok((compressed, table, invert(&texts)))
}

/// Gives every distinct term a number and remembers which one each word belongs to.
#[derive(Default)]
struct Terms {
    ids: FxHashMap<String, u32>,
    by_word: FxHashMap<String, Option<u32>>, // None for a stopword
    by_headline_word: FxHashMap<String, u32>,
}

impl Terms {
    fn id(&mut self, term: String) -> u32 {
        let next = self.ids.len() as u32;
        *self.ids.entry(term).or_insert(next)
    }

    fn of_word(&mut self, word: &str, language: &Language) -> Option<u32> {
        if let Some(known) = self.by_word.get(word) {
            return *known;
        }
        let id = (!language.is_stopword(word)).then(|| self.id(language.stem(word)));
        self.by_word.insert(word.to_string(), id);
        id
    }

    fn of_headline_word(&mut self, word: &str, language: &Language) -> u32 {
        if let Some(known) = self.by_headline_word.get(word) {
            return *known;
        }
        let id = self.id(in_headline(&language.stem(word)));
        self.by_headline_word.insert(word.to_string(), id);
        id
    }
}

fn invert(texts: &[String]) -> Chunk {
    let language = Language::default();
    let mut known = Terms::default();
    let mut latest: Vec<(u32, u32)> = vec![]; // per term: the last page it was on and that posting's place
    let mut postings: Vec<(u32, u16, u8)> = vec![];
    let mut lengths = vec![];
    for (page, text) in texts.iter().enumerate() {
        let mut add = |term: u32| {
            if term as usize >= latest.len() {
                latest.resize(term as usize + 1, (u32::MAX, 0));
            }
            let (seen, at) = &mut latest[term as usize];
            if *seen == page as u32 {
                let count = &mut postings[*at as usize].2;
                *count = count.saturating_add(1);
            } else {
                (*seen, *at) = (page as u32, postings.len() as u32);
                postings.push((term, page as u16, 1));
            }
        };
        words(title(text), |w| add(known.of_headline_word(w, &language)));
        let mut length = 0;
        words(text, |w| {
            if let Some(term) = known.of_word(w, &language) {
                add(term);
                length += 1;
            }
        });
        lengths.push(length_code(length));
    }

    let ids = known.ids;
    let mut terms: Vec<(String, u32)> = ids.into_iter().collect();
    terms.sort_unstable();
    let mut rank = vec![0; terms.len()];
    terms.iter().enumerate().for_each(|(r, (_, id))| rank[*id as usize] = r);
    // Counting sort by term; postings are already in page order.
    let mut starts = vec![0u32; terms.len() + 1];
    postings.iter().for_each(|(id, ..)| starts[rank[*id as usize] + 1] += 1);
    (0..terms.len()).for_each(|i| starts[i + 1] += starts[i]);
    let mut at = starts.clone();
    let (mut pages, mut counts) = (vec![0; postings.len()], vec![0; postings.len()]);
    for (id, page, count) in postings {
        let slot = &mut at[rank[id as usize]];
        (pages[*slot as usize], counts[*slot as usize]) = (page, count);
        *slot += 1;
    }
    Chunk { terms: terms.into_iter().map(|t| t.0).collect(), starts, pages, counts, lengths }
}

/// Join each term's postings across chunks and write them, then the dictionary.
fn write_postings(chunks: &[Chunk], lengths: &[u8], out: &mut IndexWriter) -> Result<()> {
    let mut all: Vec<(&str, u32, u32)> = chunks
        .par_iter()
        .enumerate()
        .flat_map_iter(|(c, chunk)| {
            chunk.terms.iter().enumerate().map(move |(t, s)| (s.as_str(), c as u32, t as u32))
        })
        .collect();
    all.par_sort_unstable();
    let terms: Vec<&[(&str, u32, u32)]> = all.chunk_by(|a, b| a.0 == b.0).collect();
    let penalties = penalties();
    let mut dictionary = DictionaryWriter::default();
    for batch in terms.chunks(1 << 18) {
        let done: Vec<_> = batch
            .par_chunks(1 << 10)
            .map(|terms| {
                let (mut bytes, mut sizes, mut postings) = (vec![], vec![], vec![]);
                for term in terms {
                    let headline = term[0].0.starts_with('^');
                    postings.clear();
                    for (_, c, t) in *term {
                        let chunk = &chunks[*c as usize];
                        let found =
                            chunk.starts[*t as usize] as usize..chunk.starts[*t as usize + 1] as usize;
                        let pages = chunk.pages[found.clone()].iter().map(|p| c * CHUNK as u32 + *p as u32);
                        postings.extend(pages.zip(chunk.counts[found].iter().map(|n| *n as u32)));
                    }
                    let before = bytes.len();
                    let bound = |page: u32, n: u32| match headline {
                        true => 1.0,
                        false => impact(n, penalties[lengths[page as usize] as usize]),
                    };
                    encode(&postings, bound, &mut bytes);
                    sizes.push((postings.len(), bytes.len() - before));
                }
                (bytes, sizes)
            })
            .collect();
        for (terms, (bytes, sizes)) in batch.chunks(1 << 10).zip(done) {
            out.write(&bytes)?;
            for (term, (size, length)) in terms.iter().zip(sizes) {
                dictionary.add(term[0].0, size, length);
            }
        }
    }
    out.end(Section::Postings);
    out.write(&dictionary.terms)?;
    out.end(Section::Terms);
    out.write(&dictionary.blocks)?;
    out.end(Section::TermBlocks);
    Ok(())
}

fn write_urls(pages: &[Draft], level: i32, out: &mut IndexWriter) -> Result<()> {
    let mut bounds = vec![0];
    let mut size = 0;
    for (i, p) in pages.iter().enumerate() {
        size += p.url.len() + 1;
        if size >= URL_FRAME || i + 1 == pages.len() {
            bounds.push(i + 1);
            size = 0;
        }
    }
    let frames: Vec<Vec<u8>> = bounds
        .par_windows(2)
        .map(|w| {
            let urls: String = pages[w[0]..w[1]].iter().flat_map(|p| [p.url.as_str(), "\n"]).collect();
            Ok(zstd::bulk::compress(urls.as_bytes(), level)?)
        })
        .collect::<Result<_>>()?;
    let mut table = vec![];
    for (w, frame) in bounds.windows(2).zip(&frames) {
        out.write(frame)?;
        put_varint(&mut table, w[0] as u64);
        put_varint(&mut table, frame.len() as u64);
        put_str(&mut table, &pages[w[0]].key);
    }
    out.end(Section::Urls);
    out.write(&table)?;
    out.end(Section::UrlFrames);
    Ok(())
}
