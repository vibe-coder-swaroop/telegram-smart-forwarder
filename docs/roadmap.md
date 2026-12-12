# Rust v2 Roadmap

1. Complete and compile the modular workspace.
2. Implement SQLx repositories, transactional job claims, legal state transitions, and startup recovery.
3. Implemented initial local spool: exclusive partial files, streaming SHA-256, size/checksum validation, synced atomic publication, and partial-file discovery. Next: reconcile partial/final spool files with persisted job records during startup.
4. Validate Telegram MTProto features with isolated integration tests before selecting and enabling the adapter.
5. Implement Google OAuth, encrypted token storage, Drive folders, resumable session persistence, and download verification.
6. Implement all transfer modes and remote-outcome reconciliation.
7. Add bot/web interfaces, Docker hardening, Python SQLite migration, security review, and crash-injection tests.
