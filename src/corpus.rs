//! A corpus is a directory of parts and one file, `lifespans`, that says which parts belong to it and when
//! copies were replaced.
//!
//! A copy of a page is *visible* from the second it was saved until the next copy of the same URL was saved.
//! Searching as of a time means searching the copies visible then. Replacing `lifespans` in one step is what
//! makes a new month appear, together with its effect on earlier ones.

use std::cmp::Reverse;
use std::collections::BinaryHeap;
use std::fs;
use std::io::Write;
use std::path::Path;

use anyhow::{Context, Result, ensure};
use rayon::prelude::*;
use xxhash_rust::xxh3::xxh3_64;

use crate::codec::{get_str, put_str, put_varint, varint};
use crate::disk::Partial;
use crate::part::Part;
use crate::postings::penalties;
use crate::url;

pub struct Corpus {
    pub parts: Vec<Part>,
    pub penalties: [f32; 256], // see postings::penalties
    replaced: Vec<Replaced>,   // per part
}

/// The pages of a part that were replaced later, in order, and when.
#[derive(Default)]
struct Replaced {
    pages: Vec<u32>,
    at: Vec<u32>,
}

pub struct Page {
    pub url: String,
    pub text: String,
    pub source: String,
    pub saved: u32,
    pub published: Option<u16>,
}

fn open_parts(index: &Path, text: &Path, names: &[String]) -> Result<Vec<Part>> {
    let open =
        |n: &String| Part::open(&index.join(format!("{n}.index")), &text.join(format!("{n}.text.zst")));
    names.par_iter().map(open).collect()
}

impl Corpus {
    /// `text` may be another directory, for instance on a slower disk.
    pub fn open(index: &Path, text: &Path) -> Result<Self> {
        let file = index.join("lifespans");
        let bytes = fs::read(&file).with_context(|| format!("no corpus at {}", index.display()))?;
        let (bytes, checksum) = bytes.split_last_chunk().context("lifespans is damaged")?;
        ensure!(xxh3_64(bytes) == u64::from_le_bytes(*checksum), "{} is damaged", file.display());
        let (mut at, mut names, mut ids, mut replaced) = (0, vec![], vec![], vec![]);
        while at < bytes.len() {
            names.push(get_str(bytes, &mut at));
            ids.push(varint(bytes, &mut at));
            let mut r = Replaced::default();
            for _ in 0..varint(bytes, &mut at) {
                r.pages.push(r.pages.last().unwrap_or(&0) + varint(bytes, &mut at) as u32);
                r.at.push(varint(bytes, &mut at) as u32);
            }
            replaced.push(r);
        }
        let parts = open_parts(index, text, &names)?;
        for (part, id) in parts.iter().zip(ids) {
            ensure!(part.id() == id, "{} has changed since `asof seal`", part.name);
        }
        let mut both: Vec<(Part, Replaced)> = parts.into_iter().zip(replaced).collect();
        both.sort_by(|(a, _), (b, _)| (b.last, &b.name).cmp(&(a.last, &a.name))); // newest first
        let (parts, replaced) = both.into_iter().unzip();
        Ok(Self { parts, penalties: penalties(), replaced })
    }

    pub fn page_count(&self) -> u64 {
        self.parts.iter().map(|p| p.pages as u64).sum()
    }

    pub fn is_visible(&self, part: usize, page: u32, cutoff: i64) -> bool {
        let p = &self.parts[part];
        let replaced = &self.replaced[part];
        (p.last as i64 <= cutoff || p.saved(page) as i64 <= cutoff)
            && replaced.pages.binary_search(&page).map_or(true, |i| cutoff < replaced.at[i] as i64)
    }

    pub fn urls(&self, pages: &[(usize, u32)]) -> Result<Vec<String>> {
        self.read(pages, Part::url_frame_of, Part::urls)
    }

    pub fn load(&self, pages: &[(usize, u32)]) -> Result<Vec<Page>> {
        let urls = self.urls(pages)?;
        let texts = self.read(pages, Part::text_frame_of, Part::texts)?;
        let page = |((url, text), (part, page)): ((String, String), &(usize, u32))| {
            let p = &self.parts[*part];
            Page { url, text, source: p.source.clone(), saved: p.saved(*page), published: p.published(*page) }
        };
        Ok(urls.into_iter().zip(texts).zip(pages).map(page).collect())
    }

    /// Read something about each page, decompressing every frame involved once, in parallel.
    fn read(
        &self,
        pages: &[(usize, u32)],
        frame_of: impl Fn(&Part, u32) -> usize + Sync,
        read: impl Fn(&Part, usize, &[u32]) -> Result<Vec<String>> + Sync,
    ) -> Result<Vec<String>> {
        let mut wanted: Vec<(usize, usize, u32, usize)> = pages
            .iter()
            .enumerate()
            .map(|(i, (part, page))| (*part, frame_of(&self.parts[*part], *page), *page, i))
            .collect();
        wanted.sort_unstable();
        let frames: Vec<_> = wanted.chunk_by(|a, b| (a.0, a.1) == (b.0, b.1)).collect();
        let found: Vec<Vec<String>> = frames
            .par_iter()
            .map(|f| read(&self.parts[f[0].0], f[0].1, &f.iter().map(|w| w.2).collect::<Vec<_>>()))
            .collect::<Result<_>>()?;
        let mut out = vec![String::new(); pages.len()];
        for (w, text) in frames.into_iter().flatten().zip(found.into_iter().flatten()) {
            out[w.3] = text;
        }
        Ok(out)
    }

    /// The copy of `url` that was visible at `cutoff`.
    pub fn get(&self, url: &str, cutoff: i64) -> Result<Option<Page>> {
        let key = url::key(url);
        for (i, part) in self.parts.iter().enumerate().filter(|(_, p)| p.first as i64 <= cutoff) {
            let copies = part
                .keys_from(part.first_from(&key)?)
                .take_while(|x| x.as_ref().map_or(true, |(k, _)| *k == key));
            for copy in copies {
                let (_, page) = copy?;
                if self.is_visible(i, page, cutoff) {
                    return Ok(self.load(&[(i, page)])?.pop());
                }
            }
        }
        Ok(None)
    }
}

/// Work out when each copy was replaced, for every part in the directory, and make those parts the corpus.
/// The parts are already sorted by URL, so this is one merge through all of them.
pub fn seal(index: &Path, text: &Path) -> Result<usize> {
    let mut names: Vec<String> = fs::read_dir(index)?
        .map(|e| Ok(e?.file_name().to_string_lossy().into_owned()))
        .collect::<Result<Vec<_>>>()?
        .into_iter()
        .filter_map(|n| n.strip_suffix(".index").map(str::to_string))
        .collect();
    names.sort();
    ensure!(!names.is_empty(), "no parts in {}", index.display());
    let parts = open_parts(index, text, &names)?;

    // Cut the URLs into ranges that can be merged independently.
    let largest = parts.iter().max_by_key(|p| p.pages).unwrap();
    let mut cuts = vec![String::new()];
    cuts.extend(largest.cut_points(64));
    let found: Vec<Vec<(usize, u32, u32)>> = (0..cuts.len())
        .into_par_iter()
        .map(|i| merge(&parts, &cuts[i], cuts.get(i + 1)))
        .collect::<Result<_>>()?;

    let mut replaced: Vec<Vec<(u32, u32)>> = vec![vec![]; parts.len()];
    for (part, page, at) in found.into_iter().flatten() {
        replaced[part].push((page, at));
    }
    let (mut out, mut total) = (vec![], 0);
    for (part, pages) in parts.iter().zip(&mut replaced) {
        pages.sort_unstable();
        total += pages.len();
        put_str(&mut out, &part.name);
        put_varint(&mut out, part.id());
        put_varint(&mut out, pages.len() as u64);
        let mut previous = 0;
        for (page, at) in pages {
            put_varint(&mut out, (*page - previous) as u64);
            put_varint(&mut out, *at as u64);
            previous = *page;
        }
    }
    out.extend(xxh3_64(&out).to_le_bytes());
    let (partial, mut file) = Partial::create(&index.join("lifespans"))?;
    file.write_all(&out)?;
    partial.publish(file)?;
    Ok(total)
}

/// (part, page, when it was replaced) for URL keys from `from` up to `to`. Of two copies saved in the same
/// second, the one in the part whose name comes last counts as the later one.
fn merge(parts: &[Part], from: &str, to: Option<&String>) -> Result<Vec<(usize, u32, u32)>> {
    let mut streams: Vec<_> =
        parts.iter().map(|p| Ok(p.keys_from(p.first_from(from)?))).collect::<Result<_>>()?;
    let mut heads = BinaryHeap::new();
    let mut advance = |part: usize, heads: &mut BinaryHeap<_>| -> Result<()> {
        if let Some((key, page)) = streams[part].next().transpose()?
            && to.is_none_or(|end| key < *end)
        {
            heads.push(Reverse((key, parts[part].saved(page), part, page)));
        }
        Ok(())
    };
    (0..parts.len()).try_for_each(|p| advance(p, &mut heads))?;
    let mut out = vec![];
    let mut previous: Option<(String, usize, u32)> = None;
    while let Some(Reverse((key, saved, part, page))) = heads.pop() {
        if let Some((_, old_part, old_page)) = previous.as_ref().filter(|p| p.0 == key) {
            out.push((*old_part, *old_page, saved));
        }
        previous = Some((key, part, page));
        advance(part, &mut heads)?;
    }
    Ok(out)
}
