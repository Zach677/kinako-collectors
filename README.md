# kinako-collectors

Standalone, MIT-licensed, zero-dependency **Swift 6.2** collectors for [Kinako Event Protocol v1](docs/event-protocol-v1.md).

Designed both as a fast standalone macOS CLI (`kinako-collect`) for any personal bookkeeping workflow and as an embeddable SwiftPM library (`KinakoCollectorsKit`) for macOS apps.

## Architecture

```text
+----------------------------------------------------------------------+
| KinakoCollectorsKit (Swift 6.2, macOS 14+, zero external packages)   |
|  - bank_sms    : SQLite sqlite3_backup WAL snapshot + attributedBody |
|  - ictrl_phone : Native HMAC-SHA256/PRF-CTR ictrl-v1 HTTP keep-alive |
|                  + dnssd LAN/AWDL discovery                          |
|                  + Device-independent geometry (SE -> Pro Max)       |
|                  + 4-Layer Universal Popup Dismisser                 |
+-------------------------------+--------------------------------------+
                                |
                                v  Event Protocol v1 JSONL
+-------------------------------+--------------------------------------+
| Delivery Layer (single-collector ownership: events/<name>.jsonl)     |
|  - icloud : In-process KinakoEventAppendCore (NSFileCoordinator,     |
|             fail-closed on .icloud/FPFS/conflicts/symlinks)          |
|  - folder : In-process atomic append via EventAppender               |
|  - git    : Bare-cache Git plumbing push of events/<name>.jsonl      |
+-------------------------------+--------------------------------------+
```

## Key Highlights

- **Zero Subprocess Overhead**: Native `CryptoKit` `ictrl-v1` encryption over persistent HTTP/1.1 keep-alive connections (with system proxy bypass on LAN and direct AWDL IPv6 support) replaces per-call Python subprocesses. Reuses existing `~/.ictrl/token.json` and `~/.ictrl/devices.json` with zero re-pairing.
- **Device-Independent Geometry**: Every tap margin, swipe length, header cutoff, and list row anchor scales proportionally from the runtime `ScreenSize` (verified across iPhone SE, iPhone 15, and iPhone 16 Pro Max).
- **4-Layer Universal Popup Dismisser**:
  - **L0 Security Hard-Stop**: Stops immediately with zero taps on CAPTCHA, login, password, or payment confirmation screens.
  - **L1 XCTest Tree**: Dismisses safe whitelist labels (`暂不`, `我知道了`, `跳过`, `关闭`, etc.) and standalone unlabeled close icons (`Button`, `Image`, `Other` sized `16..56pt`), handling H5/AntUI promo modals such as Yu'e Bao.
  - **L2 OCR Text**: Dismisses Canvas/WebView safe labels verified across two consecutive OCR reads.
  - **L3 Optional Vision LLM + Local macOS `Vision.framework` Safety Gate**: Off by default for zero-cloud privacy. Supports Google Gemini (`gemini-3.5-flash-lite`) or any OpenAI-compatible vision endpoint (`deepseek-flash`, `qwen-vl`, `gpt-4.1-mini`, or local Ollama). Every VLM coordinate is double-checked against local macOS `Vision.framework` OCR and rejected if within `24pt` of any forbidden button (`确认支付`, `立即领取`, `升级`, etc.).
  - **L4 Auto Debug Snapshots**: Saves JPEG + accessibility/OCR dumps to `~/.local/state/kinako-collectors/debug/` (auto-pruned) whenever a blocking modal cannot be safely dismissed.

## Build & Install

```bash
swift test
swift build -c release
cp .build/release/kinako-collect ~/.local/bin/kinako-collect
```

## CLI Usage

```bash
# Discover iCTRL devices on LAN and AWDL
kinako-collect scan

# Check delivery targets, Bark notifications, Vision config, and collectors
kinako-collect doctor

# Run all enabled collectors or a single collector
kinako-collect run
kinako-collect run mac-chatdb
kinako-collect run mac-ictrl

# Re-deliver locally spooled events after a transient network/Git outage (zero phone re-run)
kinako-collect flush

# Run in foreground (Rex / tmux friendly, SIGINT/SIGTERM clean exit)
kinako-collect watch mac-chatdb --interval 900
kinako-collect watch mac-ictrl --daily-at 21:30

# Test Layer-3 Vision popup detection on any local screenshot
kinako-collect test-vision ~/Downloads/popup.jpg
```

## Optional Layer-3 Vision Configuration

Add an optional `"vision"` block to `~/.config/kinako-collectors/config.json`:

### Option A: Google Gemini (`gemini-3.5-flash-lite`, fast and low-cost)

```json
"vision": {
  "provider": "gemini",
  "model": "gemini-3.5-flash-lite",
  "api_key_env": "GEMINI_API_KEY",
  "max_visual_taps_per_run": 2
}
```

Or provide `"api_key"` directly (or `"api_key_file": "~/.config/kinako-collectors/gemini.key"` with `chmod 600`).

### Option B: OpenAI-Compatible (DeepSeek `deepseek-flash`, Qwen-VL, GPT-4.1-mini, or local Ollama)

```json
"vision": {
  "provider": "openai_compatible",
  "base_url": "https://api.deepseek.com/v1",
  "model": "deepseek-flash",
  "api_key_env": "DEEPSEEK_API_KEY",
  "max_visual_taps_per_run": 2
}
```

For local zero-cloud Ollama (`qwen2.5vl:7b`), set `"base_url": "http://127.0.0.1:11434/v1"` and leave `"api_key"` empty.

## Delivery Modes

| Mode | Event Delivery | Health Status |
|------|----------------|---------------|
| `icloud` | In-process `KinakoEventAppendCore.EventAppender` (`NSFileCoordinator` with `options: []`, symlink/placeholder/conflict fail-closed checks). | Coarse 6h / state-change `events/_status/<collector>.json` via coordinated LWW writer. |
| `folder` | In-process `KinakoEventAppendCore.EventAppender` with symlink rejection and ID deduplication. | Coarse 6h / state-change `<events_dir>/_status/<collector>.json` via coordinated LWW writer. |
| `git` | Bare-cache Git plumbing (`fetch`, `read-tree`, `hash-object`, `update-index`, `write-tree`, `commit-tree`, `push`) with `flock` serialization, transient network retry, pending spool (`kinako-collect flush`), and credential redaction. | Zero status commits to Git branches; writes locally to `~/Library/Application Support/Kinako/CollectorStatus/<collector>.json` (or `delivery.status_dir`) and notifies via macOS alerts and optional Bark push. |

See [iPhone Shortcuts Dual-Active Capture Guide](docs/shortcuts-templates.md) to pair real-time iPhone Bank SMS and Apple Pay automations with Mac collectors.
