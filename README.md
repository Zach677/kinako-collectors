# kinako-collectors

Standalone, MIT-licensed external event collectors for [Kinako Event Protocol v1](docs/event-protocol-v1.md).

## Architecture

```text
+-------------------------------------------------------------------+
| Collectors (Python 3.9+ stdlib only)                              |
|  - bank_sms       (macOS Messages chat.db snapshot + rules)       |
|  - ictrl_phone    (local iCTRL RPC + Set-of-Mark safety guards)   |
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
|             + coarse 6h/transition `events/_status/<name>.json`   |
|  - folder : locked atomic append (O_NOFOLLOW + flock + os.replace)|
|  - git    : bare-cache Git plumbing push of events/<name>.jsonl   |
|             (local-only CollectorStatus, zero status Git commits) |
+-------------------------------+-----------------------------------+
                                |
                                v
               Kinako Workspace (events/<collector>.jsonl)
```

## Quick Start

1. Install the CLI with `uv` (recommended) or editable `pip`:

```bash
uv tool install --editable .
# or: python3 -m pip install -e . --no-build-isolation
```

2. Run zero-hand-edit guided setup (auto-detects `iCloud Drive/Kinako`, probes `chat.db` Full Disk Access and `ictrl`, builds `kinako-event-append`, tests sample SMS rules live, and optionally installs `launchd`):

```bash
kinako-collect setup
```

3. Check environment and target health:

```bash
kinako-collect doctor
```

4. Run enabled collectors (use `--dry-run` to preview without writing, updating status, or advancing watermarks):

```bash
kinako-collect run --dry-run
kinako-collect run
```

5. Run in a foreground terminal supervisor such as **Rex** or `tmux` (sleep/wake-safe, no `launchd` plist required):

```bash
# Headless bank SMS polling every 15 minutes
kinako-collect watch mac-chatdb --interval 900

# Daily phone bill collection at local 21:30
kinako-collect watch mac-ictrl --daily-at 21:30
```

6. Or manage a macOS background `launchd` service and inspect collector health:

```bash
kinako-collect service install
kinako-collect service status
kinako-collect service logs
kinako-collect service uninstall
```

See [iPhone Shortcuts Dual-Active Capture Guide](docs/shortcuts-templates.md) to pair real-time iPhone Bank SMS and Apple Pay automations with Mac collectors.

## Delivery Modes & Transport-Aware Status

| Mode | Event Delivery Safety | Collector Health Status |
|------|-----------------------|-------------------------|
| `icloud` | Routes exclusively through Swift `kinako-event-append` with `NSFileCoordinator` (`options: []`), `lstat` symlink checks, `.icloud` and FPFS dataless fail-closed checks, `NSFileVersion` conflict fail-closed checks, and bounded timeout. Never raw-writes to iCloud Drive. | Writes `events/_status/<collector>.json` via `kinako-event-append --write-status` (`updated_at` LWW) only on first write, state/error transitions, new events appended, or `>= 6h` intervals. |
| `folder` | Rejects iCloud paths, rejects symlinks (`lstat` + `O_NOFOLLOW`), uses exclusive `fcntl.flock`, validates existing JSONL, deduplicates IDs, skips writes when 0 new lines arrive, and replaces atomically via `os.replace`. | Same coarse throttle and LWW guard to `<events_dir>/_status/<collector>.json`. |
| `git` | Uses a dedicated bare cache repository and Git plumbing (`fetch`, `read-tree`, `hash-object`, `update-index`, `write-tree`, `commit-tree`, `push`) to update only `events/<collector>.jsonl`. Retries non-fast-forward rejections up to 3 times and never creates empty commits or modifies any working tree. | Never commits status files to Git branches. Writes locally to `~/Library/Application Support/Kinako/CollectorStatus/<collector>.json` and sends a macOS notification when blocked or errored. |

## Collectors

- `bank_sms`: Validates `chat.db` plus `-wal`/`-shm` with `lstat`, opens read-only via SQLite URI (`?mode=ro`) and snapshots atomically into `:memory:` via SQLite Online Backup (`backup()`) with `PRAGMA query_only = ON`, decodes `attributedBody` `typedstream` payloads in pure Python, applies declarative regex rules, emits Kinako-compatible `sms-<12hex>` `trade_no` values, and commits the `ROWID` watermark only after delivery succeeds.
- `ictrl_phone`: Wraps a user-installed local `ictrl` CLI / RPC script with LAN-first Bonjour auto-discovery (`nearby_id: "auto"` via `scan`, falling back to AWDL `--nearby` with zero hardcoded IP), optional `devicectl` runner start/stop lifecycle, and strict zero-blind-tap guards: requires unlocked screen preflight, hard-stops immediately on CAPTCHA / slider / password / biometric / payment confirmation prompts (including across paginated `collect.pages`), dismisses safe alerts via Tier 1 exact-match whitelist and Tier 2 explicit clickable unlabeled Accessibility buttons (`16–48pt` inside declared overlay bounds, outside `96pt` system bars, and `>= 24pt` from forbidden action buttons), and exposes an optional library hook (`set_of_mark_selector`, not enabled by default in the CLI) for Tier 3 Set-of-Mark closed-set numbered selection (`1..K` or `NONE`, never raw pixel regression) with a hard cap of `<= 1` visual-assisted tap per collection run. Every dismissal tier re-fetches `page_source` before tapping to verify overlay persistence, unchanged screen bounds, `<= 2pt` shift, and `>= 24pt` forbidden-button clearance.
- `simplefin`: Fetches SimpleFIN Bridge `/accounts` payloads and emits both balance snapshots and posted transactions.
- `enable_banking`: Converts Enable Banking PSD2 account balance and booked transaction JSON payloads into Event Protocol v1 events.
- `csv_bridge`: Decodes UTF-8, UTF-8-BOM, UTF-16, and GB18030 CSV/TSV files with declarative column mappings and built-in presets (`apple_card`, `chase`, `wise`, `revolut`).

## Privacy and Clean-Room Guarantees

- MIT-licensed with zero runtime Python dependencies and zero GPL `beancount` imports.
- Each collector writes only to its own `events/<collector>.jsonl` with a matching `source_file` so Kinako can fold dual-active SMS collectors cleanly across minute boundaries.
- Config files are written with `0600` permissions and credentials are never logged in error output or notifications.
- Anti-bot, CAPTCHA, password, and payment-confirmation states always fail closed instead of attempting any bypass.

## Development and Testing

```bash
swift test --package-path swift/kinako-event-append
swift build -c release --package-path swift/kinako-event-append
PYTHONPATH=src /usr/bin/python3 -m unittest discover -s tests -v
```
