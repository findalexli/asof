//! One month on disk, in two files:
//!
//!   2024-09.index      posting lists, dictionary, URLs, dates
//!   2024-09.text.zst   the text of every page, back to back, as standard zstd frames of about 4 MB
//!
//! Pages are in URL order. That puts a site's pages, which share menus and phrasing, in the same frame, and
//! it makes a URL lookup a binary search.

use std::fs::File;
use std::io::{BufWriter, Read, Write};
use std::ops::Range;
use std::os::unix::fs::FileExt;
use std::path::Path;

use anyhow::{Context, Result, ensure};
use memmap2::{Advice, Mmap};
use xxhash_rust::xxh3::xxh3_64;

use crate::codec::{get_str, put_str, put_varint, varint};
use crate::postings::{Dictionary, Entry, List};
use crate::url;

/// Files with another number are refused. Change it with anything that changes what is in them: the layout,
/// url::key, how text becomes terms, or the constants in postings.rs.
const VERSION: u64 = u64::from_le_bytes(*b"asof 001");
const SECTIONS: usize = 10;

#[derive(Clone, Copy)]
pub enum Section {
    Postings,
    Terms,
    TermBlocks,
    Urls,
    UrlFrames,
    TextFrames,
    Saved,     // u32 per page: Unix time
    Published, // u16 per page: days since 1970, 0 if unknown
    Lengths,   // u8 per page: see postings::length_code
    About,
}

/// Writes the sections one after the other, then a table of where each ends.
pub struct IndexWriter {
    out: BufWriter<File>,
    at: u64,
    ends: Vec<u64>,
}

impl IndexWriter {
    pub fn new(file: File) -> Self {
        Self { out: BufWriter::with_capacity(1 << 20, file), at: 0, ends: vec![] }
    }

    pub fn write(&mut self, bytes: &[u8]) -> Result<()> {
        self.at += bytes.len() as u64;
        Ok(self.out.write_all(bytes)?)
    }

    pub fn end(&mut self, section: Section) {
        assert_eq!(section as usize, self.ends.len(), "sections are written in order");
        self.ends.push(self.at);
    }

    pub fn finish(mut self) -> Result<File> {
        for end in std::mem::take(&mut self.ends) {
            self.write(&end.to_le_bytes())?;
        }
        self.write(&VERSION.to_le_bytes())?;
        Ok(self.out.into_inner()?)
    }
}

/// One entry of the text frame table: the frame's size and checksum, then the size of each text in it.
pub fn text_frame_entry(compressed: &[u8], sizes: &[usize], table: &mut Vec<u8>) {
    put_varint(table, compressed.len() as u64);
    table.extend(xxh3_64(compressed).to_le_bytes());
    put_varint(table, sizes.len() as u64);
    sizes.iter().for_each(|n| put_varint(table, *n as u64));
}

/// Where each compressed frame starts, in the file and in the page numbering.
struct Frames {
    first: Vec<u32>,
    at: Vec<u64>, // one more than there are frames
}

impl Frames {
    fn holding(&self, page: u32) -> usize {
        self.first.partition_point(|f| *f <= page) - 1
    }
}

pub struct Part {
    pub name: String,
    pub source: String,
    pub pages: u32,
    pub first: u32, // earliest and latest save time
    pub last: u32,
    map: Mmap,
    sections: [Range<usize>; SECTIONS],
    dictionary: Dictionary,
    urls: Frames,
    url_keys: Vec<String>, // of the first page in each frame
    texts: Frames,
    text_entries: Vec<usize>, // where each frame's checksum and sizes are in the table
    text: File,
}

impl Part {
    pub fn open(index: &Path, text: &Path) -> Result<Self> {
        let name = index.file_stem().unwrap_or_default().to_string_lossy().into_owned();
        let map = unsafe {
            Mmap::map(&File::open(index).with_context(|| format!("opening {}", index.display()))?)?
        };
        let table = map.len().checked_sub(8 * (SECTIONS + 1)).context("index file is too short")?;
        let number = |i: usize| u64::from_le_bytes(map[table + 8 * i..table + 8 * i + 8].try_into().unwrap());
        ensure!(number(SECTIONS) == VERSION, "{} was not made by this version", index.display());
        let ends: Vec<usize> = (0..SECTIONS).map(|i| number(i) as usize).collect();
        ensure!(ends.is_sorted() && ends[SECTIONS - 1] == table, "{} is damaged", index.display());
        let sections = std::array::from_fn(|i| if i == 0 { 0 } else { ends[i - 1] }..ends[i]);
        let section = |s: Section| &map[sections[s as usize].clone()];

        let about = section(Section::About);
        let mut at = 0;
        let source = get_str(about, &mut at);
        let mut next = || varint(about, &mut at) as u32;
        let (pages, first, last) = (next(), next(), next());

        let (mut at, mut url_keys, table) = (0, vec![], section(Section::UrlFrames));
        let mut urls = Frames { first: vec![], at: vec![0] };
        while at < table.len() {
            urls.first.push(varint(table, &mut at) as u32);
            urls.at.push(urls.at.last().unwrap() + varint(table, &mut at));
            url_keys.push(get_str(table, &mut at));
        }
        let (mut at, mut text_entries, table) = (0, vec![], section(Section::TextFrames));
        let mut texts = Frames { first: vec![], at: vec![0] };
        let mut page = 0;
        while at < table.len() {
            texts.first.push(page);
            texts.at.push(texts.at.last().unwrap() + varint(table, &mut at));
            text_entries.push(at);
            at += 8;
            let count = varint(table, &mut at);
            (0..count).for_each(|_| _ = varint(table, &mut at));
            page += count as u32;
        }
        ensure!(page == pages, "{name} is damaged: {page} texts for {pages} pages");
        let text = File::open(text).with_context(|| format!("opening {}", text.display()))?;
        ensure!(
            text.metadata()?.len() == *texts.at.last().unwrap(),
            "{name}: the text file has the wrong size"
        );
        let dictionary = Dictionary::open(section(Section::TermBlocks));
        Ok(Self {
            name,
            source,
            pages,
            first,
            last,
            sections,
            dictionary,
            urls,
            url_keys,
            texts,
            text_entries,
            text,
            map,
        })
    }

    /// Changes if the part is replaced by another of the same name.
    pub fn id(&self) -> u64 {
        let about = &self.map[self.sections[Section::About as usize].start..];
        xxh3_64(about) ^ xxh3_64(self.section(Section::TextFrames))
    }

    fn section(&self, s: Section) -> &[u8] {
        &self.map[self.sections[s as usize].clone()]
    }

    pub fn find(&self, term: &str) -> Option<Entry> {
        self.dictionary.find(self.section(Section::Terms), term)
    }

    /// Have the disk start on a list that will be needed shortly.
    pub fn prefetch(&self, entry: &Entry) {
        let start = self.sections[Section::Postings as usize].start + entry.bytes.start;
        let _ = self.map.advise_range(Advice::WillNeed, start, entry.bytes.len()); // only a hint
    }

    pub fn list(&self, entry: &Entry) -> List<'_> {
        List::open(&self.section(Section::Postings)[entry.bytes.clone()], entry.size, self.pages)
    }

    pub fn lengths(&self) -> &[u8] {
        self.section(Section::Lengths)
    }

    pub fn saved(&self, page: u32) -> u32 {
        let at = 4 * page as usize;
        u32::from_le_bytes(self.section(Section::Saved)[at..at + 4].try_into().unwrap())
    }

    pub fn published(&self, page: u32) -> Option<u16> {
        let at = 2 * page as usize;
        let day = u16::from_le_bytes(self.section(Section::Published)[at..at + 2].try_into().unwrap());
        (day > 0).then_some(day)
    }

    /// The URLs of one frame, one per line.
    fn url_frame(&self, frame: usize) -> Result<String> {
        let bytes =
            &self.section(Section::Urls)[self.urls.at[frame] as usize..self.urls.at[frame + 1] as usize];
        Ok(String::from_utf8(zstd::decode_all(bytes)?)?)
    }

    pub fn url_frame_of(&self, page: u32) -> usize {
        self.urls.holding(page)
    }

    /// The URLs of pages that are all in `frame`.
    pub fn urls(&self, frame: usize, pages: &[u32]) -> Result<Vec<String>> {
        let text = self.url_frame(frame)?;
        let urls: Vec<&str> = text.lines().collect();
        Ok(pages.iter().map(|p| urls[(p - self.urls.first[frame]) as usize].to_string()).collect())
    }

    /// The first page whose URL key is `key` or later.
    pub fn first_from(&self, key: &str) -> Result<u32> {
        let after = self.url_keys.partition_point(|k| k.as_str() < key);
        let Some(frame) = after.checked_sub(1) else { return Ok(0) };
        let text = self.url_frame(frame)?;
        let urls: Vec<&str> = text.lines().collect();
        Ok(self.urls.first[frame] + urls.partition_point(|u| url::key(u).as_str() < key) as u32)
    }

    /// Up to `n` URL keys that divide the part into similar pieces.
    pub fn cut_points(&self, n: usize) -> impl Iterator<Item = String> + '_ {
        let step = self.url_keys.len().div_ceil(n).max(1);
        self.url_keys.iter().skip(step).step_by(step).cloned()
    }

    /// Keys and pages in order, starting with page `from`.
    pub fn keys_from(&self, from: u32) -> impl Iterator<Item = Result<(String, u32)>> + '_ {
        let start = if from < self.pages { self.urls.holding(from) } else { self.urls.first.len() };
        (start..self.urls.first.len()).flat_map(move |frame| {
            let first = self.urls.first[frame];
            let (text, error) = match self.url_frame(frame) {
                Ok(text) => (text, None),
                Err(e) => (String::new(), Some(Err(e))),
            };
            let skip = from.saturating_sub(first) as usize;
            let keys = text.lines().enumerate().skip(skip).map(|(i, u)| Ok((url::key(u), first + i as u32)));
            keys.chain(error).collect::<Vec<_>>()
        })
    }

    pub fn text_frame_of(&self, page: u32) -> usize {
        self.texts.holding(page)
    }

    /// The texts of pages that are all in `frame`.
    pub fn texts(&self, frame: usize, pages: &[u32]) -> Result<Vec<String>> {
        let mut compressed = vec![0; (self.texts.at[frame + 1] - self.texts.at[frame]) as usize];
        self.text.read_exact_at(&mut compressed, self.texts.at[frame])?;
        let (table, mut at) = (self.section(Section::TextFrames), self.text_entries[frame]);
        let checksum = u64::from_le_bytes(table[at..at + 8].try_into()?);
        ensure!(
            xxh3_64(&compressed) == checksum,
            "{}: the text file is damaged or from another build",
            self.name
        );
        at += 8;
        varint(table, &mut at); // number of texts
        let first = self.texts.first[frame];
        let mut ends = vec![0];
        for _ in first..=*pages.iter().max().unwrap_or(&first) {
            ends.push(ends.last().unwrap() + varint(table, &mut at) as usize);
        }
        let mut all = Vec::with_capacity(*ends.last().unwrap());
        zstd::Decoder::with_buffer(&compressed[..])?
            .take(*ends.last().unwrap() as u64)
            .read_to_end(&mut all)?;
        let text = |p: &u32| all[ends[(p - first) as usize]..ends[(p - first) as usize + 1]].to_vec();
        pages.iter().map(|p| Ok(String::from_utf8(text(p))?)).collect()
    }
}

pub fn about(source: &str, pages: usize, first: u32, last: u32) -> Vec<u8> {
    let mut out = vec![];
    put_str(&mut out, source);
    for n in [pages as u64, first as u64, last as u64] {
        put_varint(&mut out, n);
    }
    out
}
