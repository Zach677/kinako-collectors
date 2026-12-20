# kinako-collectors

Standalone, MIT-licensed external event collectors for [Kinako Event Protocol v1](docs/event-protocol-v1.md).

## Architecture

```text
+-------------------------------------------------------------------+
| Collectors (Python 3.9+ stdlib only)                              |
|  - bank_sms       (macOS Messages chat.db snapshot + rules)       |
|  - ictrl_phone    (local iCTRL RPC for WeChat / Alipay bills)     |
|  - simplefin      (SimpleFIN Bridge accounts & transactions)      |
|  - enable_banking (Enable Banking PSD2 balances & transactions)   |
|  - csv_bridge     (declarative CSV/TSV with public presets)       |
+-------------------------------+-----------------------------------+
                                |
                                v  Event Protocol v1 JSONL
+-------------------------------+-----------------------------------+
| Delivery Layer (single-collector ownership: events/<name>.jsonl)  |
|  - icloud : macOS `kinako-event-append` (NSFileCoordinator,       |
|             fail-closed on .icloud/FPFS/conflicts/symlinks)       |
|  - folder : locked atomic append (O_NOFOLLOW + flock + os.replace)|
|  - git    : bare-cache Git plumbing push of events/<name>.jsonl   |
+-------------------------------+-----------------------------------+
                                |
                                v
               Kinako Workspace (events/<collector>.jsonl)
```

## Quick Start

1. Build the macOS iCloud Drive appender (required for `icloud` mode on macOS):

```bash
swift build -c release --package-path swift/kinako-event-append
```

2. Install the Python package in editable mode (or run with `PYTHONPATH=src`):

```bash
python3 -m pip install -e . --no-build-isolation
```

3. Run interactive setup to create a `0600` config file:

```bash
kinako-collect init
```

4. Check environment and target health:

```bash
kinako-collect doctor
```

5. Run enabled collectors (use `--dry-run` to preview without writing or advancing watermarks):

```bash
kinako-collect run --dry-run
kinako-collect run
```

6. Generate a `launchd` agent plist or `cron` schedule:

```bash
kinako-collect schedule --format launchd
kinako-collect schedule --format cron
```

## Delivery Modes

| Mode | Safety Guarantee | Target |
|------|------------------|--------|
| `icloud` | Routes exclusively through Swift `kinako-event-append` with `NSFileCoordinator` (`options: []`), `lstat` symlink checks, `.icloud` and FPFS dataless fail-closed checks, `NSFileVersion` conflict fail-closed checks, and bounded timeout. Never raw-writes to iCloud Drive. | iCloud Drive `events/<collector>.jsonl` |
| `folder` | Rejects iCloud paths, rejects symlinks (`lstat` + `O_NOFOLLOW`), uses exclusive `fcntl.flock`, validates existing JSONL, deduplicates IDs, skips writes when 0 new lines arrive, and replaces atomically via `os.replace`. | Local `events/<collector>.jsonl` |
| `git` | Uses a dedicated bare cache repository and Git plumbing (`fetch`, `read-tree`, `hash-object`, `update-index`, `write-tree`, `commit-tree`, `push`) to update only `events/<collector>.jsonl`. Retries non-fast-forward rejections up to 3 times and never creates empty commits or modifies any working tree. | Remote Git branch `events/<collector>.jsonl` |

## Collectors

- `bank_sms`: Validates `chat.db` plus `-wal`/`-shm` with `lstat`, opens read-only via SQLite URI (`?mode=ro`) and snapshots atomically into `:memory:` via SQLite Online Backup (`backup()`) with `PRAGMA query_only = ON`, decodes `attributedBody` `typedstream` payloads in pure Python, applies declarative regex rules, emits Kinako-compatible `sms-<12hex>` `trade_no` values, and commits the `ROWID` watermark only after delivery succeeds.
- `ictrl_phone`: Wraps a user-installed local `ictrl` CLI / RPC script, verifies the screen is unlocked, dismisses safe system alerts and promotional overlays without tapping payment or claim buttons, stops immediately on `captcha` or `rate_limit`, and parses WeChat / Alipay transaction rows and wallet snapshots.
- `simplefin`: Fetches SimpleFIN Bridge `/accounts` payloads and emits both balance snapshots and posted transactions.
- `enable_banking`: Converts Enable Banking PSD2 account balance and booked transaction JSON payloads into Event Protocol v1 events.
- `csv_bridge`: Decodes UTF-8, UTF-8-BOM, UTF-16, and GB18030 CSV/TSV files with declarative column mappings and built-in presets (`apple_card`, `chase`, `wise`, `revolut`).

## Privacy and Clean-Room Guarantees

- MIT-licensed with zero runtime Python dependencies and zero GPL `beancount` imports.
- Each collector writes only to its own `events/<collector>.jsonl` with a matching `source_file` so Kinako can fold dual-active SMS collectors cleanly across minute boundaries.
- Config files are written with `0600` permissions and credentials are never logged in error output.
- Anti-bot and CAPTCHA states always stop cleanly instead of attempting any bypass.

## Development and Testing

```bash
swift test --package-path swift/kinako-event-append
swift build -c release --package-path swift/kinako-event-append
PYTHONPATH=src /usr/bin/python3 -m unittest discover -s tests -v
```
