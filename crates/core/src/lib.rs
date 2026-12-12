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
}
