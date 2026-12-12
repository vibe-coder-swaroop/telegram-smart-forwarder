use tsf_core::{JobState, TransferMode};

#[derive(Debug, thiserror::Error)]
pub enum TransferError {
    #[error("expected verified download, got {0:?}")]
    InvalidState(JobState),
}

pub fn next_state(mode: TransferMode, current: JobState) -> Result<JobState, TransferError> {
    if current != JobState::Verified {
        return Err(TransferError::InvalidState(current));
    }
    Ok(match mode {
        TransferMode::DownloadOnly => JobState::Delivered,
        TransferMode::DownloadToDrive | TransferMode::UploadThroughDrive => {
            JobState::DriveUploading
        }
    })
}
