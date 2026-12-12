# Telegram Smart Forwarder — Rust v2

Rust-first rebuild on `rust/rebuild-v2`. Goals: download-only, Telegram-to-Google-Drive archive, Drive-staged Telegram delivery, durable stage-based jobs, restart recovery, checksummed local storage, resumable Drive transfers, secure credentials, bounded concurrency, and safe cleanup.

## Current implementation

- Modular Rust workspace with shared transfer states.
- SQLite job repository with compare-and-set transitions and atomic pending-job claims.
- Local spool streams media to exclusive `.part` files, checks optional size/SHA-256 metadata, syncs data, and publishes immutable `.blob` objects without overwriting existing files.
- Spool recovery discovery lists partial files but deliberately does not promote or delete them automatically.

Live Telegram MTProto and Google Drive operations are not yet implemented. Do not treat this branch as a production-ready forwarder yet.
