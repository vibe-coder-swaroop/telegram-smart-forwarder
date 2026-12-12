//! Crash-conscious local media spool.
//!
//! Files are written to an exclusive `.part` file, synced, and only then
//! published as a `.blob` using a no-clobber hard link. Failed writes leave
//! their partial file in place for explicit recovery; this module never
//! performs automatic cleanup.

use anyhow::{Context, Result, bail};
use sha2::{Digest, Sha256};
use std::path::{Path, PathBuf};
use tokio::{
    fs::{self, File, OpenOptions},
    io::{AsyncRead, AsyncReadExt, AsyncWriteExt},
};
use uuid::Uuid;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SpoolObject {
    pub job_id: Uuid,
    pub path: PathBuf,
    pub size_bytes: u64,
    pub sha256: String,
}

#[derive(Debug, Clone)]
pub struct Spool {
    root: PathBuf,
}

impl Spool {
    /// Create or open a spool directory and retain its canonical path.
    pub async fn open(root: impl AsRef<Path>) -> Result<Self> {
        fs::create_dir_all(root.as_ref()).await?;
        let root = fs::canonicalize(root.as_ref())
            .await
            .context("canonicalize spool root")?;
        Ok(Self { root })
    }

    pub fn root(&self) -> &Path {
        &self.root
    }

    /// Return the deterministic partial path for diagnostics/recovery.
    /// The identifier is a UUID, never a caller-supplied filename.
    pub fn partial_path(&self, job_id: Uuid) -> PathBuf {
        self.root.join(format!("{job_id}.part"))
    }

    pub fn object_path(&self, job_id: Uuid) -> PathBuf {
        self.root.join(format!("{job_id}.blob"))
    }

    /// Stream data into the spool, verify optional source metadata, and
    /// atomically publish it. Existing partial/final files are never replaced.
    pub async fn store<R>(
        &self,
        job_id: Uuid,
        mut reader: R,
        expected_size: Option<u64>,
        expected_sha256: Option<&str>,
    ) -> Result<SpoolObject>
    where
        R: AsyncRead + Unpin,
    {
        let partial = self.partial_path(job_id);
        let final_path = self.object_path(job_id);

        let mut output = OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(&partial)
            .await
            .with_context(|| format!("create partial spool file {}", partial.display()))?;

        let mut hasher = Sha256::new();
        let mut size_bytes = 0_u64;
        let mut buffer = vec![0_u8; 1024 * 1024];

        loop {
            let count = reader.read(&mut buffer).await?;
            if count == 0 {
                break;
            }
            output.write_all(&buffer[..count]).await?;
            hasher.update(&buffer[..count]);
            size_bytes = size_bytes
                .checked_add(count as u64)
                .context("spool file size overflow")?;
        }

        output.flush().await?;
        output.sync_all().await?;
        drop(output);

        let sha256 = hex::encode(hasher.finalize());
        if let Some(expected) = expected_size {
            if size_bytes != expected {
                bail!("size mismatch: expected {expected}, received {size_bytes}");
            }
        }
        if let Some(expected) = expected_sha256 {
            if !expected.eq_ignore_ascii_case(&sha256) {
                bail!("SHA-256 mismatch for job {job_id}");
            }
        }

        // hard_link is atomic and fails if the destination already exists;
        // unlike rename, it cannot silently replace a previously stored blob.
        fs::hard_link(&partial, &final_path)
            .await
            .with_context(|| format!("publish spool object {}", final_path.display()))?;
        fs::remove_file(&partial).await?;
        File::open(&self.root).await?.sync_all().await?;

        Ok(SpoolObject {
            job_id,
            path: final_path,
            size_bytes,
            sha256,
        })
    }

    /// Verify a previously finalized object before using it after restart.
    pub async fn verify(&self, job_id: Uuid, expected_sha256: &str) -> Result<SpoolObject> {
        let path = self.object_path(job_id);
        let metadata = fs::metadata(&path).await?;
        if !metadata.is_file() {
            bail!("spool object is not a regular file");
        }
        let (size_bytes, sha256) = hash_file(&path).await?;
        if !sha256.eq_ignore_ascii_case(expected_sha256) {
            bail!("stored object checksum mismatch for job {job_id}");
        }
        Ok(SpoolObject {
            job_id,
            path,
            size_bytes,
            sha256,
        })
    }

    /// Report spool-owned partials. Does not promote or delete them.
    pub async fn list_partials(&self) -> Result<Vec<PathBuf>> {
        let mut entries = fs::read_dir(&self.root).await?;
        let mut partials = Vec::new();
        while let Some(entry) = entries.next_entry().await? {
            let path = entry.path();
            if path.extension().is_some_and(|ext| ext == "part") {
                partials.push(path);
            }
        }
        partials.sort();
        Ok(partials)
    }
}

async fn hash_file(path: &Path) -> Result<(u64, String)> {
    let mut file = File::open(path).await?;
    let mut hasher = Sha256::new();
    let mut size = 0_u64;
    let mut buffer = vec![0_u8; 1024 * 1024];
    loop {
        let count = file.read(&mut buffer).await?;
        if count == 0 {
            break;
        }
        hasher.update(&buffer[..count]);
        size = size
            .checked_add(count as u64)
            .context("file size overflow")?;
    }
    Ok((size, hex::encode(hasher.finalize())))
}

#[cfg(test)]
mod tests {
    use super::*;
    use tokio::io::BufReader;

    async fn test_spool() -> (Spool, PathBuf) {
        let dir = std::env::temp_dir().join(format!("tsf-spool-test-{}", Uuid::new_v4()));
        let spool = Spool::open(&dir).await.unwrap();
        (spool, dir)
    }

    #[tokio::test]
    async fn stores_and_verifies_streamed_content() {
        let (spool, dir) = test_spool().await;
        let id = Uuid::new_v4();
        let bytes = b"telegram media payload";
        let digest = hex::encode(Sha256::digest(bytes));
        let stored = spool
            .store(
                id,
                BufReader::new(&bytes[..]),
                Some(bytes.len() as u64),
                Some(&digest),
            )
            .await
            .unwrap();

        assert_eq!(stored.size_bytes, bytes.len() as u64);
        assert_eq!(spool.verify(id, &digest).await.unwrap(), stored);
        assert!(!spool.partial_path(id).exists());
        fs::remove_dir_all(dir).await.unwrap();
    }

    #[tokio::test]
    async fn mismatch_keeps_partial_and_never_publishes_blob() {
        let (spool, dir) = test_spool().await;
        let id = Uuid::new_v4();
        let result = spool
            .store(id, BufReader::new(&b"wrong"[..]), Some(99), None)
            .await;

        assert!(result.is_err());
        assert!(spool.partial_path(id).exists());
        assert!(!spool.object_path(id).exists());
        fs::remove_dir_all(dir).await.unwrap();
    }

    #[tokio::test]
    async fn refuses_to_overwrite_existing_partial() {
        let (spool, dir) = test_spool().await;
        let id = Uuid::new_v4();
        fs::write(spool.partial_path(id), b"keep me").await.unwrap();

        assert!(
            spool
                .store(id, BufReader::new(&b"new"[..]), None, None)
                .await
                .is_err()
        );
        assert_eq!(fs::read(spool.partial_path(id)).await.unwrap(), b"keep me");
        fs::remove_dir_all(dir).await.unwrap();
    }

    #[tokio::test]
    async fn exposes_only_partial_file_candidates_for_recovery() {
        let (spool, dir) = test_spool().await;
        let id = Uuid::new_v4();
        fs::write(spool.partial_path(id), b"partial").await.unwrap();
        fs::write(spool.root.join("unrelated.txt"), b"leave alone")
            .await
            .unwrap();

        let partials = spool.list_partials().await.unwrap();
        assert_eq!(partials, vec![spool.partial_path(id)]);
        fs::remove_dir_all(dir).await.unwrap();
    }
}
