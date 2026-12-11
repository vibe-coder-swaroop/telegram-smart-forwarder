# Smart Forward (rules-based, topic-aware)

A config-driven forwarder added on top of the classic menu. It copies messages, files and videos from any chat
you have joined (private channels and groups included) into forum topics of your own group, using rules.

## What it does

- Topic routing by media type, keywords, regex, file extension or size, per source chat (or per source topic).
- Order preserved: strict oldest-to-newest per source; albums stay together; live messages are re-ordered by id.
- Backfill + live: replays history first (resumable via checkpoints), then switches to live with no gap.
- Skip duplicates: by source message and by file identity (SQLite file resources/smartforward.db).
- No "Forwarded from" tag: everything is sent as a new message (copy by reference, or download + re-upload).
- Restricted-content chats: detects blocked copying and falls back to download + upload; temp files are cleaned.
- Caption editing: strip links/@usernames/#hashtags, find/replace (regex), drop lines, prepend/append,
  templates ({source} {date} {filename} {rule} {msg_id}), default caption, long-caption overflow handling.
- Reliability: FloodWait auto-sleep, retries with backoff, failed items recorded and re-runnable,
  log file resources/smartforward.log, dry-run mode.

## Setup

    pip install -r requirements.txt
    python main.py                       # once: add credentials / log in (classic menu)
    python run.py --list-chats           # find chat ids
    python run.py --list-topics -100222  # find topic ids of your destination forum group
    cp rules.example.json resources/rules.json    # edit ids, topics, rules
    python run.py --dry-run --mode backfill       # preview, sends nothing
    python run.py                                 # backfill, then live (Ctrl+C to stop)

Other flags: --mode backfill|live|both, --retry-failed, --phone +123..., --config path.
Also available in the classic menu as option 8.

## Rules file

See rules.example.json. Rules are checked top to bottom and the first match wins; an empty "match": {} is a
catch-all. "topic" is the destination forum topic id (omit it for the group's General chat).

Match keys: media (photo video audio voice document gif sticker video_note text any_media), keywords,
keywords_all, exclude_keywords, regex, extensions, min_size_mb, max_size_mb.

Caption ops: replace, strip_links, strip_usernames, strip_hashtags, remove_lines_containing, clear, prepend,
append, template, set_if_empty. A rule's caption.ops replaces the route's ops, or adds to them with "extend": true.

## Notes

- Your account must be allowed to post in the destination group/topic.
- Respect content owners' rules and copyright; heavy automation of a user account can trigger Telegram limits.
- Polls, locations and contacts are skipped (logged). Run the tests with: python -m pytest tests
