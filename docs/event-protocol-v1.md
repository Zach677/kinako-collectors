# Kinako Event Protocol v1 Specification

This document defines Event Protocol v1 as implemented by `kinako-collectors`. It is MIT-licensed and matches Kinako's `EventProtocol` and deterministic SMS trade-number contract.

## 1. Core Model

An event is a single immutable observation emitted by a collector. Collectors never write mutable accounting decisions (`booked`, `category`, `funding`, `skip_reason`) into event files.

### 1.1 Required Fields

| Field | Type | Rule |
|-------|------|------|
| `schema_version` | integer | Always exact integer `1` (not boolean, float, or string). |
| `id` | string | Deterministic unique identifier derived by Section 3. |
| `channel` | string | Non-empty collector/source channel identifier (for example `wechat`, `alipay`, `bank-maple`). |
| `kind` | string | `"txn"` (default when omitted in legacy input) or `"snapshot"`. |
| `time` | string | Civil local timestamp `YYYY-MM-DDTHH:MM:SS` with no timezone suffix. |
| `amount` | string | Canonical exact decimal string (Section 2). For `"txn"`, must be non-negative. For `"snapshot"`, may be negative and mirrors `balance_after`. |
| `currency` | string | Uppercase ISO currency code. Defaults to `"CNY"` when omitted. |
| `direction` | string | `"out"`, `"in"`, or `"neutral"`. Always `"neutral"` for `"snapshot"`. |
| `status` | string | `"success"`, `"closed"`, `"failed"`, `"refunded"`, or a non-empty custom string. Always `"success"` for `"snapshot"`. |

### 1.2 Optional Fields

Omit empty or unset optional fields from serialized JSON objects:

| Field | Type | Omit When |
|-------|------|-----------|
| `alt_ids` | array of string | Empty list. |
| `listed_at` | string (`YYYY-MM-DDTHH:MM:SS`) | `null` / absent. |
| `merchant` | string | Empty string. |
| `narration` | string | Empty string. |
| `payment_method` | string | Empty string. |
| `trade_no` | string | Empty string. |
| `source_file` | string | Empty string. |
| `source_files` | array of string | Empty list. |
| `balance_after` | string (canonical decimal, may be negative) | `null` / absent. Always set for `"snapshot"`. |
| `complete_day` | boolean | `null` / absent. Defaults to `false` for `"snapshot"`. |
| `ingested_at` | string | Empty string. |

## 2. Normalization Rules

### 2.1 Blank Sentinels and Whitespace

- Blank sentinel values (case-insensitive): `""`, `"/"`, `"-"`, `"nan"`, `"none"`, `"null"`, `"\\"`.
- `clean(raw)` trims leading and trailing Unicode whitespace, tabs, single quotes (`'`), and double quotes (`"`), then maps blank sentinels to `""`.
- `clean_preserving_quotes(raw)` trims leading and trailing Unicode whitespace and tabs without removing quotes, then maps blank sentinels to `""`.
- `strip_whitespace(text)` removes all Unicode whitespace characters from `text`.

### 2.2 Civil Local Timestamp (`time` and `listed_at`)

Accepted input formats:
- `YYYY-MM-DD` (defaults to `00:00:00`)
- `YYYY-MM-DD HH:MM` or `YYYY-MM-DDTHH:MM` (defaults to `:00`)
- `YYYY-MM-DD HH:MM:SS` or `YYYY-MM-DDTHH:MM:SS`

Calendar dates are validated strictly (including leap years). Encoded form is always `YYYY-MM-DDTHH:MM:SS` with zero-padded components and no timezone offset or `Z` suffix.

### 2.3 Canonical Exact Decimal (`amount` and `balance_after`)

1. Apply `clean(raw)` and remove whitespace, commas (`,`), `¥`, `￥`, and `$`.
2. Match `^[+-]?[0-9]+(\.[0-9]+)?$` and parse as exact decimal.
3. For `txn` `amount`, reject negative numbers. For `snapshot` `amount` and any `balance_after`, allow negative numbers.
4. Format as plain decimal with at least 2 fractional digits:
   - Zero values always format as `"0.00"` (never `"-0.00"`).
   - Strip trailing fractional zeros past 2 fractional digits (`"11.280"` -> `"11.28"`, `"1.2340"` -> `"1.234"`).
   - Pad fewer than 2 fractional digits with zeros (`"2"` -> `"2.00"`, `"10.5"` -> `"10.50"`).

## 3. Deterministic Identifier Derivation

Let `normalized_channel = channel if channel else "unknown"`.

1. **Snapshot (`kind == "snapshot"`)**:
   ```text
   <normalized_channel>:snapshot:<time>:<balance_after>
   ```
   where `balance_after` falls back to `amount` when unset.

2. **Transaction with non-empty `clean(trade_no)`**:
   ```text
   <normalized_channel>:<clean(trade_no)>
   ```

3. **Transaction without `trade_no`**:
   ```text
   <normalized_channel>:<normalized_channel>|<time>|<canonical_amount>|<direction>|<strip_whitespace(merchant)>
   ```

## 4. Deterministic SMS Trade Number

When a bank SMS carries a post-transaction balance (`balance_after`) and no bank-assigned transaction reference, synthesize `trade_no` with the exact UTF-8 SHA-256 formula:

```text
canonical = f"{channel.lower()}|{time}|{amount}|{currency.upper()}|{direction}|{balance_after}"
trade_no  = prefix + sha256(canonical.encode("utf-8")).hexdigest()[:12]
```

Default `prefix` is `"sms-"`.

### Reference Test Vector

- `channel`: `"bank-maple"`
- `time`: `"2026-04-15T14:30:00"`
- `amount`: `"38.50"`
- `currency`: `"CNY"`
- `direction`: `"out"`
- `balance_after`: `"1200.50"`
- `prefix`: `"sms-"`
- Canonical string: `bank-maple|2026-04-15T14:30:00|38.50|CNY|out|1200.50`
- `trade_no`: `sms-7ea1a0b51e91` (`sms-` + first 12 lowercase hex characters of `SHA-256(canonical)`).

## 5. Multi-Writer Event Bus and Deduplication

Each collector owns exactly one append-only file under `events/`:

- Path pattern: `events/<collector>.jsonl` where `<collector>` matches `^[a-z0-9][a-z0-9_-]*$`.
- Every emitted event sets `source_file` to its collector path (for example `"events/mac-chatdb.jsonl"` or `"events/mac-ictrl.jsonl"`).
- Distinct `source_file` values let Kinako fold dual-active SMS collectors (for example iPhone Shortcuts `"shortcuts-text"` and Mac `chat.db` `"events/mac-chatdb.jsonl"`) when two SMS observations match channel, currency, direction, amount, and `balance_after` within 120 seconds, while never collapsing two distinct purchases from the same collector.

## 6. Wire Encoding

### 6.1 JSONL Stream

- UTF-8 encoded, one JSON object per line.
- Object keys sorted lexicographically.
- Forward slashes (`/`) are not escaped.
- Terminated strictly by ASCII LF (`\n`, `0x0A`).
- Readers split lines strictly on ASCII `\n`, `\r\n`, or `\r` so strings containing Unicode `U+2028` or `U+2029` round-trip intact.

### 6.2 JSON Batch Envelope

```json
{"events":[...],"schema_version":1}
```

UTF-8 encoded, sorted keys, unescaped slashes, trailing ASCII LF (`\n`).

## 7. Transport-Aware Collector Health Status

Collectors report execution health without polluting Git ledger history or triggering foreground iCloud report reloads.

### 7.1 Status JSON Schema

| Field | Type | Rule |
|-------|------|------|
| `schema_version` | integer | Always exact integer `1`. |
| `collector` | string | Collector identifier matching `^[a-z0-9][a-z0-9_-]*$`. |
| `status` | string | `"ok"`, `"blocked"`, or `"error"`. |
| `updated_at` | string | Canonical UTC timestamp `YYYY-MM-DDTHH:MM:SSZ` used for deterministic LWW resolution. |
| `events_appended` | integer | Non-negative count of newly appended events from the run (default `0`). |
| `last_success_at` | string (optional) | Canonical UTC timestamp of the latest `"ok"` run. |
| `last_event_at` | string (optional) | Canonical UTC timestamp of the latest run that delivered `events_appended > 0` (preserved even if post-delivery watermark persistence fails). |
| `error_code` | string (optional) | Short machine-readable code (`<= 128` chars) when `status` is `"blocked"` or `"error"`. |
| `message` | string (optional) | Credential-redacted diagnostic summary (`<= 500` chars). |

### 7.2 Transport Rules

- **Git mode**: Status files **must never** be committed onto Git ledger branches. Collectors persist status strictly locally under `~/Library/Application Support/Kinako/CollectorStatus/<collector>.json` (or configured `status_dir`), emit a macOS notification on `"blocked"` / `"error"`, and let mobile clients derive last-ingested timestamps from `events/<collector>.jsonl` `ingested_at`.
- **iCloud mode**: Collectors write `events/_status/<collector>.json` only on first write, state/`error_code` transitions, runs with `events_appended > 0`, or when `>= 6 hours` elapsed since the previous `updated_at`. Writes route exclusively through `kinako-event-append --write-status` (`NSFileCoordinator` with `options: []`, `lstat`/`O_NOFOLLOW`, Form A/B `.icloud` fail-closed checks, and `updated_at` LWW resolution). Mobile clients exclude `events/_status/` from foreground workspace monitors and lazy-read it in the Automation & Rules hub.
- **Local folder mode**: Applies the same coarse throttle and monotonic `updated_at` LWW checks to `<events_dir>/_status/<collector>.json` via `flock`, `O_NOFOLLOW`, and atomic `os.replace`.
