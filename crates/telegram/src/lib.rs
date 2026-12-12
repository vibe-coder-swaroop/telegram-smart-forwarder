//! Telegram adapter boundary; validate MTProto capabilities before enabling live operations.
use async_trait::async_trait;

#[derive(Debug, Clone)]
pub struct SourceMessage {
    pub chat_id: i64,
    pub message_id: i32,
    pub file_name: Option<String>,
    pub size_bytes: Option<u64>,
}

#[async_trait]
pub trait TelegramClient: Send + Sync {
    async fn refresh_message(
        &self,
        chat_id: i64,
        message_id: i32,
    ) -> anyhow::Result<SourceMessage>;

    async fn download_media(
        &self,
        message: &SourceMessage,
        destination: &std::path::Path,
    ) -> anyhow::Result<()>;

    async fn send_media(
        &self,
        chat_id: i64,
        source: &std::path::Path,
        idempotency_key: &str,
    ) -> anyhow::Result<i32>;
}
