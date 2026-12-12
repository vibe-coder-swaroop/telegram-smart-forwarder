use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum TransferMode {
    DownloadOnly,
    DownloadToDrive,
    UploadThroughDrive,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum JobState {
    Pending,
    Downloading,
    Downloaded,
    Verified,
    DriveUploading,
    DriveUploaded,
    ReadyForTelegram,
    TelegramUploading,
    Delivered,
    FailedRetryable,
    FailedPermanent,
    Cancelled,
}

impl JobState {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Pending => "pending",
            Self::Downloading => "downloading",
            Self::Downloaded => "downloaded",
            Self::Verified => "verified",
            Self::DriveUploading => "drive_uploading",
            Self::DriveUploaded => "drive_uploaded",
            Self::ReadyForTelegram => "ready_for_telegram",
            Self::TelegramUploading => "telegram_uploading",
            Self::Delivered => "delivered",
            Self::FailedRetryable => "failed_retryable",
            Self::FailedPermanent => "failed_permanent",
            Self::Cancelled => "cancelled",
        }
    }

    pub fn can_transition_to(self, next: Self) -> bool {
        use JobState::*;
        matches!(
            (self, next),
            (Pending, Downloading | Cancelled)
                | (
                    Downloading,
                    Downloaded | FailedRetryable | FailedPermanent | Cancelled
                )
                | (Downloaded, Verified | FailedRetryable)
                | (Verified, DriveUploading | ReadyForTelegram | Delivered)
                | (DriveUploading, DriveUploaded | FailedRetryable)
                | (DriveUploaded, ReadyForTelegram | Delivered)
                | (ReadyForTelegram, TelegramUploading | Delivered)
                | (TelegramUploading, Delivered | FailedRetryable)
                | (
                    FailedRetryable,
                    Downloading | DriveUploading | TelegramUploading | Cancelled
                )
        )
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn retry_delivery_without_redownload() {
        assert!(JobState::FailedRetryable.can_transition_to(JobState::TelegramUploading));
        assert!(!JobState::FailedRetryable.can_transition_to(JobState::Downloading));
    }

    #[test]
    fn states_have_database_safe_names() {
        assert_eq!(JobState::DriveUploading.as_str(), "drive_uploading");
    }
}
