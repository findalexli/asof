//! Python bindings: `asof._engine`. Times are Unix seconds.

mod codec;
mod corpus;
mod disk;
mod part;
mod postings;
mod search;
mod text;
mod url;
mod writer;

use std::borrow::Cow;
use std::path::PathBuf;

use anyhow::{Result, anyhow};
use pyo3::prelude::*;
use rayon::prelude::*;
use xxhash_rust::xxh3::xxh3_64;

#[global_allocator] // texts are handled in 4 MB frames, which glibc would map and unmap every time
static ALLOCATOR: mimalloc::MiMalloc = mimalloc::MiMalloc;

/// One saved copy of a page.
#[pyclass(get_all, frozen)]
struct Page {
    url: String,
    title: String,
    text: String,
    source: String,
    saved: i64,
    published: Option<i64>, // midnight of the day
    passage: String,
    score: f32,
}

impl Page {
    fn new(p: corpus::Page, passage: String, score: f32) -> Self {
        let title = text::title(&p.text).to_string();
        let published = p.published.map(|day| day as i64 * 86_400);
        Self {
            url: p.url,
            title,
            text: p.text,
            source: p.source,
            saved: p.saved as i64,
            published,
            passage,
            score,
        }
    }
}

#[pyclass(frozen)]
struct Corpus(corpus::Corpus);

#[pymethods]
impl Corpus {
    /// Open the corpus at `path`. The text files may be in another directory.
    #[new]
    #[pyo3(signature = (path, text=None))]
    fn open(py: Python<'_>, path: PathBuf, text: Option<PathBuf>) -> Result<Self> {
        py.detach(|| corpus::Corpus::open(&path, text.as_ref().unwrap_or(&path))).map(Self)
    }

    /// The best `limit` pages visible at `cutoff`, with at most `per_site` from one site (0: any number).
    /// `sites` limits the search to these domains and their subdomains.
    #[pyo3(signature = (query, cutoff, limit=10, sites=vec![], per_site=0))]
    fn search(
        &self,
        py: Python<'_>,
        query: &str,
        cutoff: i64,
        limit: usize,
        sites: Vec<String>,
        per_site: usize,
    ) -> Result<Vec<Page>> {
        let query = search::Query { text: query, cutoff, limit, sites: &sites, per_site };
        let hits = py.detach(|| self.0.search(&query))?;
        Ok(hits.into_iter().map(|h| Page::new(h.page, h.passage, h.score)).collect())
    }

    /// (score, best passage) for (text, saved) pairs from elsewhere, on the same scale as `search`.
    fn score(
        &self,
        py: Python<'_>,
        query: &str,
        cutoff: i64,
        pages: Vec<(String, i64)>,
    ) -> Vec<(f32, String)> {
        py.detach(|| self.0.score(query, cutoff, &pages))
    }

    /// The copy of `url` visible at `cutoff`, or None.
    fn get(&self, py: Python<'_>, url: &str, cutoff: i64) -> Result<Option<Page>> {
        let page = py.detach(|| self.0.get(url, cutoff))?;
        Ok(page.map(|p| Page::new(p, String::new(), 0.0)))
    }

    /// (name, pages, first save, last save) of every part.
    #[getter]
    fn parts(&self) -> Vec<(String, u32, i64, i64)> {
        self.0.parts.iter().map(|p| (p.name.clone(), p.pages, p.first as i64, p.last as i64)).collect()
    }

    fn __len__(&self) -> usize {
        self.0.page_count() as usize
    }
}

/// (url, Markdown text starting with the headline, saved, published)
type Row = (String, String, i64, Option<i64>);

/// Collects the pages of a month. Nothing is written until `finish`.
#[pyclass]
struct PartWriter(Option<writer::PartWriter>);

#[pymethods]
impl PartWriter {
    #[new]
    #[pyo3(signature = (path, name, source, text=None, level=12))]
    fn create(path: PathBuf, name: &str, source: &str, text: Option<PathBuf>, level: i32) -> Result<Self> {
        let text = text.as_ref().unwrap_or(&path);
        writer::PartWriter::create(&path, text, name, source, level).map(|w| Self(Some(w)))
    }

    fn add(&mut self, py: Python<'_>, rows: Vec<Row>) -> Result<()> {
        let w = self.0.as_mut().ok_or_else(|| anyhow!("writer is finished"))?;
        let row = |(url, text, saved, published)| writer::Row { url, text, saved, published };
        py.detach(|| w.add(rows.into_iter().map(row).collect()))
    }

    /// Write the part and return its number of pages.
    fn finish(&mut self, py: Python<'_>) -> Result<usize> {
        let w = self.0.take().ok_or_else(|| anyhow!("writer is finished"))?;
        py.detach(|| w.finish())
    }
}

/// Make every part in the directory visible and record which copies were replaced. Returns their number.
#[pyfunction]
#[pyo3(signature = (path, text=None))]
fn seal(py: Python<'_>, path: PathBuf, text: Option<PathBuf>) -> Result<usize> {
    py.detach(|| corpus::seal(&path, text.as_ref().unwrap_or(&path)))
}

/// URLs with the same key are the same page.
#[pyfunction]
fn url_key(url: &str) -> String {
    url::key(url)
}

/// example.com for news.example.com.
#[pyfunction]
fn site(url: &str) -> String {
    url::site(url)
}

/// The share of its score a page keeps at `cutoff`, given when it was saved.
#[pyfunction]
fn recency(saved: i64, cutoff: i64) -> f64 {
    search::recency(saved, cutoff)
}

/// 64-bit hashes of URL keys, as little-endian bytes for `numpy.frombuffer`.
#[pyfunction]
fn url_hashes(py: Python<'_>, urls: Vec<String>) -> Cow<'static, [u8]> {
    let hash = |u: &String| xxh3_64(url::key(u).as_bytes()).to_le_bytes();
    py.detach(|| urls.par_iter().flat_map_iter(hash).collect::<Vec<u8>>()).into()
}

#[pymodule]
fn _engine(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<Page>()?;
    m.add_class::<Corpus>()?;
    m.add_class::<PartWriter>()?;
    m.add_function(wrap_pyfunction!(seal, m)?)?;
    m.add_function(wrap_pyfunction!(url_key, m)?)?;
    m.add_function(wrap_pyfunction!(site, m)?)?;
    m.add_function(wrap_pyfunction!(recency, m)?)?;
    m.add_function(wrap_pyfunction!(url_hashes, m)?)?;
    Ok(())
}
