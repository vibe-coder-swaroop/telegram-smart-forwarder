# Smart Forward (rules-based, topic-aware)

A config-driven forwarder added on top of the classic menu. It copies messages, files and videos from any chat
you have joined (private channels and groups included) into forum topics of your own group, using rules.

## What it does

- Topic routing by media type, keywords, regex, file extension or size, per source chat (or per source topic).
- Order preserved: strict oldest-to-newest per source; albums stay together; live messages are re-ordered by id.
- Backfill + live: replays history first (resumable via checkpoints), then switches to live with no gap.
- Skip duplicates: by source message and by file identity (SQLite file resources/smartforward.db).
- No "Forwarded from" tag: everything is sent as a new message (copy by reference, or download + re-upload).
- Protected content ("Restrict saving content"): never copied or downloaded.
- If copying by reference fails for another reason, falls back to download + upload; every download is kept until Telegram confirms the upload (see Reliability).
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

Other flags: --mode backfill|live|both, --retry-failed, --queue, --status, --phone +123..., --config path.
Also available in the classic menu as option 8.

## Rules file

See rules.example.json. Rules are checked top to bottom and the first match wins; an empty "match": {} is a
catch-all. "topic" is the destination forum topic id (omit it for the group's General chat).

Match keys: media (photo video audio voice document gif sticker video_note text any_media), keywords,
keywords_all, exclude_keywords, regex, extensions, min_size_mb, max_size_mb.

Caption ops: replace, strip_links, strip_usernames, strip_hashtags, remove_lines_containing, clear, prepend,
append, template, set_if_empty. A rule's caption.ops replaces the route's ops, or adds to them with "extend": true.

## Docker

Run it as a long-lived container (backfill, then live) with all state in `./data`.

    cp .env.example .env              # fill TG_API_ID, TG_API_HASH, TG_PHONE (and PUID/PGID if your uid is not 1000)
    mkdir -p data                     # so the folder belongs to you, not root
    docker compose build
    docker compose run --rm forwarder login          # one time: enter the Telegram code (and 2FA password)
    docker compose run --rm forwarder chats          # list chat ids
    docker compose run --rm forwarder topics -100222 # list topic ids of your destination group
    docker compose run --rm forwarder init           # creates data/resources/rules.json from the example
    nano data/resources/rules.json                   # set your ids, topics and rules
    docker compose run --rm forwarder run --dry-run --mode backfill   # preview, sends nothing
    docker compose up -d                             # backfill, then live, restarts automatically
    docker compose logs -f

Useful variations:

- Live only: change `command` in `docker-compose.yml` to `["run", "--mode", "live"]`.
- Retry failed items: `docker compose run --rm forwarder run --retry-failed`.
- Classic interactive menu: `docker compose run --rm forwarder menu`.
- Stop: `docker compose stop` (it waits for the current upload; progress is checkpointed, so restarts resume).

What lives in `./data`: `resources/rules.json`, `resources/smartforward.db` (dedup + checkpoints),
`resources/smartforward.log`, `sessions/` (your Telegram login - treat it like a password), `media/` (saved downloads waiting for upload; see Reliability).
Never commit `data/` or `.env` (both are git-ignored). Back up `data/` to keep dedup history and the login.
Do not run two containers with the same session at once.

## Notes

- Your account must be allowed to post in the destination group/topic.
- Respect content owners' rules and copyright; heavy automation of a user account can trigger Telegram limits.
- Polls, locations and contacts are skipped (logged). Run the tests with: python -m pytest tests

## Parallel transfers

Files over 10 MB are downloaded and uploaded in parallel chunks (album items upload normally). Set `TRANSFER_WORKERS` (1-8, default 4; 1 turns it off). Higher values can trigger FloodWait.

## Download-ahead queue

With `send_mode: "reupload"`, backfill downloads upcoming items while the current one uploads, and still posts in order.

- `DOWNLOAD_WORKERS` / `UPLOAD_WORKERS`: parallel chunks per file (1-8, default `TRANSFER_WORKERS` or 4)
- `QUEUE_SIZE`: items downloaded ahead (0-5, default 2; 0 turns it off). Needs disk space for QUEUE_SIZE + 1 items.

## Queue mode

`python run.py --queue` scans the source first, logs a numbered queue (per topic), then downloads and re-uploads each file in source order. It stops at the first failure so the order is kept; run it again to resume. Text-only posts are not queued and live mode is off. Add `--dry-run` to only list the queue. Set `mirror_topics: true` to keep forum topics.

## Resume

Run the same command again after a stop or crash. Files already posted are skipped, and a partly downloaded file over 10 MB continues from `media/partial/`. Uploads restart from the beginning. Delete `media/partial/` to discard partial files.

## Status

`python run.py --status` (Docker: `docker compose run --rm forwarder status`) shows messages sent, each route's checkpoint and failed count, and partial downloads. It reads the local database only and needs no login.

## Settings

| Setting | Where | Meaning | Default |
|---|---|---|---|
| `TRANSFER_WORKERS` | env | parallel chunks per large file | 4 |
| `DOWNLOAD_WORKERS` / `UPLOAD_WORKERS` | env | override the above per direction | `TRANSFER_WORKERS` |
| `QUEUE_SIZE` | env | files downloaded ahead (0 turns it off) | 2 |
| `--queue` | flag | scan first, then download and re-upload in order | off |
| `--status` | flag | show progress, then exit | off |

In Docker, put the env values in `.env`; for queue mode set `command: ["run", "--queue"]` or run `docker compose run --rm forwarder run --queue`.

Before each download the app checks free disk space, and it never uploads a file whose size differs from the original. Saved and partial downloads are never deleted automatically (see Reliability).

## Control from Telegram (bot)

1. Create a bot with @BotFather and copy its token. Find your numeric id with @userinfobot.
2. Put `BOT_TOKEN` and `BOT_ADMIN_IDS` (comma-separated ids) in `.env`.
3. Run `python run.py --bot` (Docker: set `command: ["bot"]`, or `docker compose run --rm forwarder bot`). Log in once first with `--login`.
4. Open the bot in Telegram and press Start.

| Command | Does |
|---|---|
| `/status` | progress, failed counts, current job |
| `/run [backfill\|live\|both] [dry]` | start forwarding |
| `/queue [dry]` | scan all media, then download and upload in order |
| `/retry` | retry failed items |
| `/stop` | stop the current job (it resumes next time) |
| `/logs` | last log lines |

Only the listed admin ids get answers, in private chat only. One job runs at a time, and you get a message when it finishes, stops or fails. If the token leaks, revoke it in @BotFather with `/revoke`.

### Buttons and the "New forward" wizard

Send `/menu` to the bot for buttons (New forward, Status, Logs, Run saved rules, Retry failed, Stop). **New forward** asks, one step at a time:

1. the source group or channel (and its topic, or all topics)
2. the destination group or channel (and its topic, or mirror the source topics, creating missing ones)
3. how to send: Auto (copy directly, download and upload only if needed) or Re-upload (always download first)
4. what to run: queue (scan first, then download and upload in order), backfill, backfill + live, or live only
5. a summary with a dry-run switch, then Start

Chats are listed from your logged-in account with pages and a search button. Chats with content protection are marked 🔒 and cannot be chosen as a source. A forward started this way does not change `rules.json`; every message goes to the topic you chose.

### Editing rules.json from Telegram

Send `/rules` (or press **⚙ Edit rules** in `/menu`). Everything in `rules.json` can be changed with buttons and typed answers, and nothing is written until you press **💾 Save**:

- **Global settings:** send mode, live, old-message options (since, limit, start id), duplicate checks, topic mirroring, replies, unmatched/failure behaviour, retries, delays, account.
- **Routes:** add, rename or delete; pick the source and destination from your chats (with search) or type an id or @username; pick the source topic.
- **Route settings:** override any global setting for one route (✎ marks overrides; ↺ goes back to the global value).
- **Rules:** add, rename, delete and reorder (first match wins); choose file types, words, extensions, regex and size limits; pick the destination topic from the destination's topics.
- **Caption steps** (global, per route or per rule): add, reorder and edit replace, remove links/@usernames/#hashtags, remove lines, prepend, append, template and set-if-empty; max length and overflow.

Save checks the whole file the same way the app does when it starts. If something is wrong you get the reason and the file stays untouched. A copy of the previous file is kept as `rules.json.bak`. A running job keeps its old rules; the next run uses the saved file. **👁 Show JSON** shows the current draft, and **↩ Discard changes** reloads the file.

## Sessions, progress and resume

Every run is a **session** with its own short id (for example `a1b2c3d4`). The session saves the rules it ran with (even a forward built in the bot), the mode and the flags, and records every file that was downloaded or uploaded: name, size, progress, speed, attempts and the error if it failed.

```bash
python run.py --sessions              # recent runs, newest first
python run.py --session a1b2          # details of one run (an id prefix is enough)
python run.py --progress              # what is downloading and uploading now (works while another process runs)
python run.py --resume a1b2           # continue that run with its saved rules and settings
```

A session ends as `finished`, `stopped` (you stopped it), `failed`, or `interrupted` (the process died or was killed; this is detected from a missing heartbeat). Any of them can be resumed. Resuming continues the same session id: files already posted are skipped, and a partly downloaded file over 10 MB continues from `media/partial/`. It uses the rules saved in the session, not the current `rules.json`; to run with changed rules, start a normal new run. A session that is still running cannot be resumed.

Docker: `docker compose run --rm forwarder sessions`, `session <id>`, `progress`, `resume <id>`.

## Every CLI command in the bot

| CLI | Bot |
|---|---|
| `run.py --mode ... [--dry-run]` | `/run [backfill\|live\|both] [dry]` |
| `--queue` | `/queue [dry]` |
| `--retry-failed` | `/retry` |
| `--status` | `/status` |
| `--progress` | `/progress` (with a Refresh button) |
| `--sessions`, `--session ID` | `/sessions`, `/session <id>` |
| `--resume ID` | `/resume <id>`, or Resume on a session's page |
| `--list-chats` | `/chats [text]` |
| `--list-topics CHAT` | `/topics <chat>` |
| `--sync-topics SRC DST` | `/synctopics` (buttons) or `/synctopics <src> <dst>` |
| `--login` (result check) | `/whoami` |
| `-v` | `/verbose [on\|off]` |
| editing `rules.json` | `/rules` |

Not in the bot: `--login` itself. Telegram blocks login codes that are sent through chats, and the bot only starts once you are logged in, so log in once in a terminal. `--phone` and `--config` pick the account and rules file the bot was started with. In the bot, stop a job with `/stop` (or the Stop button); it ends as a `stopped` session you can resume.

## Reliability

**Saved downloads.** A downloaded file is kept in `media/spool/` with its size and SHA-256 checksum until Telegram has confirmed the upload. If the upload fails or is slow, the next attempt (or the next run) uploads the saved file instead of downloading it again, after checking it is undamaged. Only a confirmed upload removes it. Nothing is deleted automatically, including failed items and partial downloads, so the disk can fill up if you leave failures alone. See and clean them yourself:

```bash
python run.py --spool                          # what is saved, and how big
python run.py --clean-spool --older-than 7     # shows what would be deleted
python run.py --clean-spool --older-than 7 --yes
```

In the bot: `/spool` and `/cleanspool [days]` (it asks before deleting). Docker: `docker compose run --rm forwarder spool` and `clean-spool`.

**Expired file references.** Telegram file references expire after a while. When a download fails with one, the app fetches the message again from the source chat, keeps the fresh reference and retries (up to 3 times, separate from the normal retries). If the message was deleted or no longer has media, it is recorded as `Unavailable`, counted separately (`unavailable` in the run summary) and not retried. Media that Telegram removes itself (such as self-destructing media) cannot be recovered by retrying; saving it as soon as it arrives is the only protection.

**Delivery is recorded first.** The sent media is recorded in the database right after Telegram confirms it, before any follow-up caption message. If a follow-up message fails, the media is not sent again; the failure is logged and recorded as "caption overflow not sent". A long text of which only some parts were delivered is likewise not repeated.

**One process per Telegram session.** Two programs using one session file (for example `docker compose run ...` while the bot container is running) make Telegram answer "Server replied with a wrong session ID". The app now locks the session while it runs and tells you which process holds it. Stop the other one first, or control the running bot from Telegram. `--status`, `--sessions`, `--progress`, `--spool` and `--clean-spool` do not use Telegram and are always safe to run.

**Connection trouble.** After a connection or session-integrity error the app uses one transfer worker for the rest of that run. For troubleshooting, start with `TRANSFER_WORKERS=1` and `QUEUE_SIZE=0` and raise them step by step.

**Missing rules file.** `python run.py --init` (Docker: `docker compose run --rm forwarder init`) creates `resources/rules.json` from the example without overwriting an existing file; you can also build it from the bot with `/rules`.

**Secrets.** Telegram session files and `credentials.json` are set to owner-only permissions each time the app starts, and the session folder to `700`. Your API id and hash must be stored somewhere readable by the app, so protect the `data` folder, `sessions/` and `.env` like passwords and never commit them. Dependencies are pinned to the tested versions (`requirements.txt`; test tools in `requirements-dev.txt`).

**Live check.** The unit tests use a fake Telegram client. `tests/integration/test_live.py` talks to real Telegram (download, checksum, refresh the reference, re-upload, confirm, clean up) and only runs with `TG_LIVE_TEST=1`; its docstring lists the variables. Stop the forwarder and bot before running it.

## Public groups, channels and chat references

A public group or channel has no id you can see in the Telegram app, only a public name. Everywhere a chat is asked for (`source`, `destination`, the bot's "Type @username or link" button, `/rules`, `--list-topics`, `--sync-topics`) you can write it any of these ways:

| Written as | Means |
|---|---|
| `@publicgroup` or `publicgroup` | a public group or channel, by its name |
| `https://t.me/publicgroup` (also `t.me/...`) | the same, from a copied link |
| `https://t.me/publicgroup/5` | a forum topic link: when the group is a forum, only topic 5 is copied (a plain group treats the number as a message id and ignores it) |
| `-1001234567890` | a numeric id (for chats you can see ids of with `--list-chats`) |
| `https://t.me/c/1234567890/5` | a private-chat link (the account must be a member) |
| `https://t.me/+AbCdEf...` | an invite link, only for a chat this account has already joined |
| `me` | your Saved Messages |

```json
{ "name": "Public course", "source": "@publicgroup", "destination": "https://t.me/mybackupgroup" }
```

Reading a public chat works without joining. Sending needs the logged-in account to be a member of the destination, and in a channel an admin with the right to post.

## Checking your setup

`python run.py --check` (Docker: `docker compose run --rm forwarder check`, bot: `/check` or the Check setup button) tests the whole setup before a run and prints one line per finding:

- ✅ the rules file is valid, and each chat was found (with its kind, whether it is a forum, public or private)
- ❌ a chat cannot be found or read, this account is not a member of the destination or cannot post there, a topic id does not exist, or `mirror_topics` is set without forum groups on both sides
- ⚠ the destination is a forum but no rule sets a topic, free disk space is low, or a worker setting is outside its range

It exits with an error when something would stop a run. It needs the Telegram login, so stop the bot first if you run it on the command line.

## Error messages

Problems are explained in plain words with what to do next, instead of Python tracebacks. The full technical details always go to `resources/smartforward.log`.

- One route that cannot start (for example a chat that cannot be found) is skipped with its reason; the other routes still run. If no route can start, every reason is listed.
- One message that fails in an unexpected way is recorded as failed and the route carries on (retry later with `--retry-failed`). With `on_failure: "halt"`, or in queue mode, that route stops at the first failure instead, and says where.
- A run that ended with problems is shown as a `failed` session with the reasons, and the command exits with an error code. Resume it with `--resume`.
- In the bot, a failing job or button sends the explanation to you instead of silently doing nothing.
- Worker settings outside their range (for example `TRANSFER_WORKERS=20`, the maximum is 8) are no longer clamped silently: a warning says what value is used. Many parallel requests cause FloodWait and session errors.
- The database waits up to 30 seconds for another copy of the app that is writing, instead of failing at once.
