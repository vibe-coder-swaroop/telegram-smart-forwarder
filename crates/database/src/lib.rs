use sqlx::{
    SqlitePool,
    sqlite::{SqliteConnectOptions, SqlitePoolOptions},
};
use std::{str::FromStr, time::Duration};
use tsf_core::JobState;

#[derive(Debug, Clone, sqlx::FromRow)]
pub struct TransferJob {
    pub id: String,
    pub route_id: Option<String>,
    pub source_chat_id: i64,
    pub source_message_id: i64,
    pub destination_chat_id: Option<i64>,
    pub destination_message_id: Option<i64>,
    pub state: String,
    pub local_path: Option<String>,
    pub drive_file_id: Option<String>,
    pub size_bytes: Option<i64>,
    pub sha256: Option<String>,
    pub retry_count: i64,
    pub last_error: Option<String>,
    pub created_at: String,
    pub updated_at: String,
}

#[derive(Debug, Clone)]
pub struct NewTransferJob {
    pub id: String,
    pub route_id: Option<String>,
    pub source_chat_id: i64,
    pub source_message_id: i64,
    pub destination_chat_id: Option<i64>,
}

#[derive(Debug, thiserror::Error)]
pub enum RepositoryError {
    #[error(transparent)]
    Database(#[from] sqlx::Error),
    #[error("job not found")]
    NotFound,
    #[error("job state changed concurrently or transition is invalid")]
    Conflict,
}

pub async fn connect(url: &str) -> Result<SqlitePool, sqlx::Error> {
    let opts = SqliteConnectOptions::from_str(url)?
        .create_if_missing(true)
        .foreign_keys(true)
        .busy_timeout(Duration::from_secs(10));
    SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(opts)
        .await
}

pub async fn migrate(pool: &SqlitePool) -> Result<(), sqlx::migrate::MigrateError> {
    sqlx::migrate!("../../migrations").run(pool).await
}

pub async fn create_job(pool: &SqlitePool, job: &NewTransferJob) -> Result<(), RepositoryError> {
    sqlx::query("INSERT INTO transfer_jobs (id, route_id, source_chat_id, source_message_id, destination_chat_id, state) VALUES (?, ?, ?, ?, ?, 'pending') ON CONFLICT(source_chat_id, source_message_id, route_id) DO NOTHING")
        .bind(&job.id)
        .bind(&job.route_id)
        .bind(job.source_chat_id)
        .bind(job.source_message_id)
        .bind(job.destination_chat_id)
        .execute(pool)
        .await?;
    Ok(())
}

pub async fn get_job(pool: &SqlitePool, id: &str) -> Result<TransferJob, RepositoryError> {
    sqlx::query_as::<_, TransferJob>("SELECT * FROM transfer_jobs WHERE id = ?")
        .bind(id)
        .fetch_optional(pool)
        .await?
        .ok_or(RepositoryError::NotFound)
}

pub async fn transition_job(
    pool: &SqlitePool,
    id: &str,
    expected_state: JobState,
    next_state: JobState,
) -> Result<(), RepositoryError> {
    if !expected_state.can_transition_to(next_state) {
        return Err(RepositoryError::Conflict);
    }
    let result = sqlx::query("UPDATE transfer_jobs SET state = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ? AND state = ?")
        .bind(next_state.as_str())
        .bind(id)
        .bind(expected_state.as_str())
        .execute(pool)
        .await?;
    if result.rows_affected() == 1 {
        Ok(())
    } else {
        Err(RepositoryError::Conflict)
    }
}

pub async fn claim_pending_job(pool: &SqlitePool) -> Result<Option<TransferJob>, RepositoryError> {
    let claimed = sqlx::query_as::<_, TransferJob>(
        "UPDATE transfer_jobs SET state = 'downloading', updated_at = CURRENT_TIMESTAMP WHERE id = (SELECT id FROM transfer_jobs WHERE state = 'pending' ORDER BY created_at, id LIMIT 1) AND state = 'pending' RETURNING *",
    )
    .fetch_optional(pool)
    .await?;
    Ok(claimed)
}

pub async fn record_retryable_failure(
    pool: &SqlitePool,
    id: &str,
    expected_state: JobState,
    error: &str,
) -> Result<(), RepositoryError> {
    if !expected_state.can_transition_to(JobState::FailedRetryable) {
        return Err(RepositoryError::Conflict);
    }
    let result = sqlx::query("UPDATE transfer_jobs SET state = 'failed_retryable', retry_count = retry_count + 1, last_error = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ? AND state = ?")
        .bind(error)
        .bind(id)
        .bind(expected_state.as_str())
        .execute(pool)
        .await?;
    if result.rows_affected() == 1 {
        Ok(())
    } else {
        Err(RepositoryError::Conflict)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    async fn test_pool() -> SqlitePool {
        let pool = connect("sqlite::memory:").await.unwrap();
        migrate(&pool).await.unwrap();
        pool
    }

    async fn sample_job(id: &str, message_id: i64) -> NewTransferJob {
        NewTransferJob {
            id: id.into(),
            route_id: Some("route-1".into()),
            source_chat_id: 10,
            source_message_id: message_id,
            destination_chat_id: Some(30),
        }
    }

    #[tokio::test]
    async fn creates_claims_and_transitions_job() {
        let pool = test_pool().await;
        create_job(&pool, &sample_job("job-1", 20)).await.unwrap();
        let claimed = claim_pending_job(&pool).await.unwrap().unwrap();
        assert_eq!(claimed.id, "job-1");
        assert_eq!(claimed.state, "downloading");
        transition_job(&pool, "job-1", JobState::Downloading, JobState::Downloaded)
            .await
            .unwrap();
        assert_eq!(get_job(&pool, "job-1").await.unwrap().state, "downloaded");
    }

    #[tokio::test]
    async fn rejects_stale_and_illegal_state_updates() {
        let pool = test_pool().await;
        create_job(&pool, &sample_job("job-2", 21)).await.unwrap();
        assert!(matches!(
            transition_job(&pool, "job-2", JobState::Downloading, JobState::Downloaded).await,
            Err(RepositoryError::Conflict)
        ));
        assert!(matches!(
            transition_job(&pool, "job-2", JobState::Pending, JobState::Delivered).await,
            Err(RepositoryError::Conflict)
        ));
    }

    #[tokio::test]
    async fn does_not_overwrite_terminal_delivery_with_failure() {
        let pool = test_pool().await;
        create_job(&pool, &sample_job("job-3", 22)).await.unwrap();
        assert!(matches!(
            record_retryable_failure(&pool, "job-3", JobState::Delivered, "late error").await,
            Err(RepositoryError::Conflict)
        ));
    }
}
