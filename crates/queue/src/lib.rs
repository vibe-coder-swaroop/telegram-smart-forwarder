use tsf_core::JobState;

#[derive(Debug, thiserror::Error)]
pub enum QueueError {
    #[error("invalid job state transition")]
    InvalidTransition,
}

pub fn validate_transition(from: JobState, to: JobState) -> Result<(), QueueError> {
    if from.can_transition_to(to) {
        Ok(())
    } else {
        Err(QueueError::InvalidTransition)
    }
}
