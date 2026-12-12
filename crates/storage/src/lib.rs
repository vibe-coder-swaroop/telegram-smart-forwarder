use async_trait::async_trait;
use std::path::Path;

#[derive(Debug, Clone)]
pub struct StoredObject {
    pub path: String,
    pub size_bytes: u64,
    pub sha256: String,
}

#[async_trait]
pub trait StorageBackend: Send + Sync {
    async fn put_file(&self, source: &Path, key: &str) -> anyhow::Result<StoredObject>;
    async fn get_file(&self, key: &str, destination: &Path) -> anyhow::Result<()>;
    async fn exists(&self, key: &str) -> anyhow::Result<bool>;
}

pub mod integrity {
    use sha2::{Digest, Sha256};
    use std::path::Path;
    use tokio::{fs::File, io::AsyncReadExt};

    pub async fn sha256_file(path: &Path) -> anyhow::Result<String> {
        let mut file = File::open(path).await?;
        let mut hasher = Sha256::new();
        let mut buffer = vec![0_u8; 1024 * 1024];
        loop {
            let n = file.read(&mut buffer).await?;
            if n == 0 {
                break;
            }
            hasher.update(&buffer[..n]);
        }
        Ok(hex::encode(hasher.finalize()))
    }
}
