# Telegram Smart Forwarder — Rust v2

Rust-first rebuild on rust/rebuild-v2. Goals: download-only, Telegram-to-Google-Drive archive, Drive-staged Telegram delivery, durable stage-based jobs, restart recovery, checksummed local storage, resumable Drive transfers, secure credentials, bounded concurrency, and safe cleanup.

Initial commit establishes the workspace and shared domain state model. Live Telegram and Google Drive operations are not yet implemented.
