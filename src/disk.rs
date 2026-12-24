//! Files that appear whole or not at all.

use std::fs::{self, File};
use std::path::{Path, PathBuf};

use anyhow::{Context, Result};

/// A file being written next to where it will go. Holding it keeps other processes from writing the same one.
pub struct Partial {
    path: PathBuf,
    target: PathBuf,
}

impl Partial {
    pub fn create(target: &Path) -> Result<(Self, File)> {
        let mut path = target.as_os_str().to_owned();
        path.push(".partial");
        let path = PathBuf::from(path);
        let file = File::options().create(true).write(true).truncate(false).open(&path)?;
        file.try_lock().with_context(|| format!("another process is writing {}", target.display()))?;
        file.set_len(0)?; // left by an interrupted run
        Ok((Self { path, target: target.to_path_buf() }, file))
    }

    /// Make the finished file durable and give it its name.
    pub fn publish(self, file: File) -> Result<()> {
        file.sync_all()?;
        fs::rename(&self.path, &self.target)?;
        File::open(self.target.parent().context("a file needs a directory")?)?.sync_all()?;
        Ok(())
    }
}
