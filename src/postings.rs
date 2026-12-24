//! Posting lists: for each term, the pages that contain it and how often.
//!
//! A list is cut into blocks of 128 pages. Before the blocks comes a table with each block's last page and
//! the most it can add to a score, so a search can pass over blocks that cannot matter without reading them.

use std::ops::Range;

use crate::codec::{BLOCK, get_str, pack, put_str, put_varint, unpack, varint};

const K1: f32 = 1.2;
const B: f32 = 0.75;
/// A fixed "average" page length. BM25 usually takes it from the collection, but then adding later months
/// would change how earlier ones rank, and the bounds stored in the index would stop being bounds.
const TYPICAL_WORDS: f32 = 400.0;

/// Page length in one byte, with steps of about 4%.
pub fn length_code(words: usize) -> u8 {
    (16.0 * (words as f32 + 1.0).log2()).round().min(255.0) as u8
}

/// BM25's length penalty for each length code.
pub fn penalties() -> [f32; 256] {
    std::array::from_fn(|code| {
        let words = (code as f32 / 16.0).exp2() - 1.0;
        K1 * (1.0 - B + B * words / TYPICAL_WORDS)
    })
}

/// How well a page matches one term, from 0 to 1.
pub fn impact(count: u32, penalty: f32) -> f32 {
    count as f32 / (count as f32 + penalty)
}

/// Encode one list. `postings` are (page, count) in page order and `bound` is the most one of them can match.
pub fn encode(postings: &[(u32, u32)], bound: impl Fn(u32, u32) -> f32, out: &mut Vec<u8>) {
    let (mut table, mut body) = (vec![], vec![]);
    let mut previous = 0; // one past the last page written
    for block in postings.chunks(BLOCK) {
        let top = block.iter().map(|(page, n)| bound(*page, *n)).fold(0.0, f32::max);
        let (start, before) = (body.len(), previous);
        let mut gap = |page: u32| page - std::mem::replace(&mut previous, page + 1);
        if block.len() == BLOCK {
            pack(&std::array::from_fn(|i| gap(block[i].0)), &mut body);
            pack(&std::array::from_fn(|i| block[i].1 - 1), &mut body);
            put_varint(&mut table, (previous - before) as u64);
            put_varint(&mut table, (body.len() - start) as u64);
        } else {
            for (page, n) in block {
                put_varint(&mut body, (gap(*page) as u64) << 1 | (*n > 1) as u64);
                if *n > 1 {
                    put_varint(&mut body, *n as u64 - 2);
                }
            }
        }
        table.push((top * 255.0).ceil() as u8);
    }
    out.append(&mut table);
    out.append(&mut body);
}

struct Block {
    start: u32, // first page the block could hold
    end: u32,   // one past its last page
    at: usize,
    bound: u8,
}

/// Reads one list from front to back.
pub struct List<'a> {
    bytes: &'a [u8],
    size: usize,
    blocks: Vec<Block>,
    next: usize,    // first block that is not entirely behind us
    decoded: usize, // block held in `pages` and `counts`
    pages: [u32; BLOCK],
    counts: [u32; BLOCK],
    held: usize,
}

impl<'a> List<'a> {
    pub fn open(bytes: &'a [u8], size: usize, pages_in_part: u32) -> Self {
        let mut blocks = Vec::with_capacity(size.div_ceil(BLOCK));
        let (mut at, mut start, mut body) = (0, 0, 0);
        for _ in 0..size / BLOCK {
            let end = start + varint(bytes, &mut at) as u32;
            let length = varint(bytes, &mut at) as usize;
            blocks.push(Block { start, end, at: body, bound: bytes[at] });
            at += 1;
            start = end;
            body += length;
        }
        if !size.is_multiple_of(BLOCK) {
            blocks.push(Block { start, end: pages_in_part, at: body, bound: bytes[at] });
            at += 1;
        }
        let bytes = &bytes[at..];
        let (pages, counts) = ([0; BLOCK], [0; BLOCK]);
        Self { bytes, size, blocks, next: 0, decoded: usize::MAX, pages, counts, held: 0 }
    }

    /// The most any page in `range` can match this term, from 0 to 1. Ranges must be asked for in order.
    pub fn bound(&mut self, range: &Range<u32>, matches: impl Fn(u32, u32) -> f32) -> f32 {
        self.skip_to(range.start);
        let mut most = 0f32;
        for b in self.next..self.blocks.len() {
            let block = &self.blocks[b];
            if block.start >= range.end {
                break;
            }
            let bound = block.bound as f32 / 255.0;
            // A rare term's block spans many ranges and is usually empty in this one, so look.
            if bound > most && block.end - block.start > 2 * (range.end - range.start) {
                self.decode(b);
                self.within(range).for_each(|(page, n)| most = most.max(matches(page, n)));
            } else {
                most = most.max(bound);
            }
        }
        most
    }

    pub fn each(&mut self, range: &Range<u32>, mut f: impl FnMut(u32, u32)) {
        self.skip_to(range.start);
        for b in self.next..self.blocks.len() {
            if self.blocks[b].start >= range.end {
                break;
            }
            self.decode(b);
            self.within(range).for_each(|(page, n)| f(page, n));
        }
    }

    /// The postings of the decoded block that fall in `range`.
    fn within(&self, range: &Range<u32>) -> impl Iterator<Item = (u32, u32)> {
        let pages = &self.pages[..self.held];
        let from = if pages[0] >= range.start { 0 } else { pages.partition_point(|p| *p < range.start) };
        let found = pages[from..].iter().take_while(|p| **p < range.end);
        found.zip(&self.counts[from..]).map(|(p, n)| (*p, *n))
    }

    /// Calls `f` for the items whose page is on this list. Items must be in page order.
    pub fn join<T>(&mut self, items: &mut [T], page_of: impl Fn(&T) -> u32, mut f: impl FnMut(&mut T, u32)) {
        let mut i = 0; // in the decoded block
        for item in items {
            let page = page_of(item);
            let before = self.next;
            self.skip_to(page);
            match self.blocks.get(self.next) {
                None => return,
                Some(b) if b.start > page => continue,
                _ => {}
            }
            if self.next != before {
                i = 0;
            }
            self.decode(self.next);
            while i < self.held && self.pages[i] < page {
                i += 1;
            }
            if i < self.held && self.pages[i] == page {
                f(item, self.counts[i]);
            }
        }
    }

    fn skip_to(&mut self, page: u32) {
        while self.blocks.get(self.next).is_some_and(|b| b.end <= page) {
            self.next += 1;
        }
    }

    fn decode(&mut self, b: usize) {
        if self.decoded == b {
            return;
        }
        self.decoded = b;
        let (mut at, mut page) = (self.blocks[b].at, self.blocks[b].start);
        self.held = (self.size - b * BLOCK).min(BLOCK);
        if self.held == BLOCK {
            unpack(self.bytes, &mut at, &mut self.pages);
            unpack(self.bytes, &mut at, &mut self.counts);
            for (p, n) in self.pages.iter_mut().zip(&mut self.counts) {
                *p += page;
                page = *p + 1;
                *n += 1;
            }
        } else {
            for i in 0..self.held {
                let gap = varint(self.bytes, &mut at);
                self.pages[i] = page + (gap >> 1) as u32;
                self.counts[i] = if gap & 1 == 1 { varint(self.bytes, &mut at) as u32 + 2 } else { 1 };
                page = self.pages[i] + 1;
            }
        }
    }
}

const TERMS_PER_BLOCK: usize = 128;

/// Builds the sorted dictionary: term, list size, list length in bytes.
#[derive(Default)]
pub struct DictionaryWriter {
    pub terms: Vec<u8>,
    pub blocks: Vec<u8>, // per 128 terms: the first term, where its entry is and where its list is
    last: String,
    written: usize,
    lists: u64,
}

impl DictionaryWriter {
    pub fn add(&mut self, term: &str, size: usize, bytes: usize) {
        if self.written.is_multiple_of(TERMS_PER_BLOCK) {
            put_str(&mut self.blocks, term);
            put_varint(&mut self.blocks, self.terms.len() as u64);
            put_varint(&mut self.blocks, self.lists);
            self.last.clear();
        }
        let shared = self.last.bytes().zip(term.bytes()).take_while(|(a, b)| a == b).count();
        put_varint(&mut self.terms, shared as u64);
        put_varint(&mut self.terms, (term.len() - shared) as u64);
        self.terms.extend(&term.as_bytes()[shared..]);
        put_varint(&mut self.terms, size as u64);
        put_varint(&mut self.terms, bytes as u64);
        self.last = term.to_string();
        self.written += 1;
        self.lists += bytes as u64;
    }
}

/// The dictionary's block table, held in memory: about 40 bytes per 128 terms.
pub struct Dictionary(Vec<(String, usize, usize)>);

pub struct Entry {
    pub size: usize,
    pub bytes: Range<usize>,
}

impl Dictionary {
    pub fn open(blocks: &[u8]) -> Self {
        let (mut at, mut out) = (0, vec![]);
        while at < blocks.len() {
            let term = get_str(blocks, &mut at);
            out.push((term, varint(blocks, &mut at) as usize, varint(blocks, &mut at) as usize));
        }
        Self(out)
    }

    pub fn find(&self, terms: &[u8], wanted: &str) -> Option<Entry> {
        let block = self.0.partition_point(|(first, ..)| first.as_str() <= wanted).checked_sub(1)?;
        let (_, mut at, mut list) = self.0[block];
        let end = self.0.get(block + 1).map_or(terms.len(), |b| b.1);
        let mut term: Vec<u8> = vec![];
        while at < end {
            term.truncate(varint(terms, &mut at) as usize);
            let n = varint(terms, &mut at) as usize;
            term.extend(&terms[at..at + n]);
            at += n;
            let (size, bytes) = (varint(terms, &mut at) as usize, varint(terms, &mut at) as usize);
            if term == wanted.as_bytes() {
                return Some(Entry { size, bytes: list..list + bytes });
            }
            list += bytes;
        }
        None
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn lists_return_what_was_put_in() {
        for (n, step) in [(1, 9), (127, 1), (128, 3), (129, 700), (5000, 13)] {
            let postings: Vec<(u32, u32)> =
                (0..n).map(|i| (i * step + i % step, 1 + i * i % 5 * (i % 7))).collect();
            let pages = postings.last().unwrap().0 + 10;
            let mut bytes = vec![];
            let penalty = penalties()[length_code(300) as usize];
            encode(&postings, |_, n| impact(n, penalty), &mut bytes);

            let mut got = vec![];
            let mut list = List::open(&bytes, postings.len(), pages);
            for start in (0..pages).step_by(1000) {
                let range = start..start + 1000;
                let bound = list.bound(&range, |_, n| impact(n, penalty));
                list.each(&range, |page, count| {
                    assert!(impact(count, penalty) <= bound);
                    got.push((page, count));
                });
            }
            assert_eq!(got, postings);

            let mut list = List::open(&bytes, postings.len(), pages);
            let mut all: Vec<(u32, u32)> = (0..pages).map(|p| (p, 0)).collect();
            list.join(&mut all, |x| x.0, |x, n| x.1 = n);
            let found: Vec<(u32, u32)> = all.into_iter().filter(|x| x.1 > 0).collect();
            assert_eq!(found, postings);
        }
    }

    #[test]
    fn dictionary_finds_every_term() {
        let terms: Vec<String> = (0..1000).map(|i| format!("term{i:04}")).collect();
        let mut w = DictionaryWriter::default();
        for (i, t) in terms.iter().enumerate() {
            w.add(t, i + 1, 10);
        }
        let dictionary = Dictionary::open(&w.blocks);
        for (i, t) in terms.iter().enumerate() {
            let e = dictionary.find(&w.terms, t).unwrap();
            assert_eq!((e.size, e.bytes), (i + 1, i * 10..i * 10 + 10));
        }
        assert!(["a", "term0500x", "zebra"].iter().all(|t| dictionary.find(&w.terms, t).is_none()));
    }
}
