# Rust v2 Architecture

Modes: download-only (Telegram to local verified storage), download-to-Drive (Telegram to local to Drive), upload-through-Drive (Telegram to local to Drive to Telegram).

Invariants: never delete the only verified copy; persist each stage before advancing; use idempotent source+route identity; bound queues and worker pools; never log credentials or OAuth tokens; reconcile uncertain remote success before retry; cleanup only after retention and integrity checks.

This scaffold does not yet implement live Telegram or Google Drive operations.
