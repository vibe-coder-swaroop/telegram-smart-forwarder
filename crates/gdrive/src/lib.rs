//! Google Drive adapter boundary. OAuth tokens and resumable session URLs are secrets.
use async_trait::async_trait;

#[derive(Debug, Clone)]
pub struct DriveObject {
    pub file_id: String,
    pub name: String,
    pub size_bytes: u64,
    pub sha256: Option<String>,
}

#[async_trait]
pub trait DriveClient: Send + Sync {
    async fn upload_resumable(
        &self,
        local_path: &std::path::Path,
        parent_id: &str,
    ) -> anyhow::Result<DriveObject>;
    async fn download(&self, file_id: &str, destination: &std::path::Path) -> anyhow::Result<()>;
    async fn find_by_idempotency_key(&self, key: &str) -> anyhow::Result<Option<DriveObject>>;
}
