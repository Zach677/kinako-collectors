# Repository Rules

## License and Clean-Room Scope

- This repository is MIT-licensed and standalone.
- Keep zero GPL third-party imports anywhere in code, tests, or packaging (never import GPL `beancount` or any copyleft accounting package).
- Do not include personal data, personal bank account names, real ledgers, non-public samples, card numbers, phone numbers, local home paths, or AI attribution in any file. Use synthetic names such as `Maple Bank`, `Harbor Tea`, `bank-maple`, and `4321` for samples and tests.

## Runtime Constraints

- Pure Swift 6.2 root SwiftPM package (`KinakoCollectorsKit`, `KinakoEventAppendCore`, `kinako-collect`, `kinako-event-append`) targeting macOS 14+ with zero third-party Swift package dependencies and `.treatAllWarnings(as: .error)`.
- Link only Apple system frameworks (`Foundation`, `CryptoKit`, `Vision`, `CoreGraphics`, `ImageIO`, `Darwin`, `dnssd`) and system `libsqlite3`.
- All UI geometry in `ictrl_phone` must be proportional to the dynamically detected device `ScreenSize` (no hardcoded iPhone model point bounds).
- Never write raw bytes directly to iCloud Drive paths; route iCloud Drive appends through `KinakoEventAppendCore.EventAppender` (`NSFileCoordinator` with `options: []`, never `.forReplacing`) and fail closed on `.icloud` placeholders, dataless FPFS files, unresolved conflicts, or symlinks.
- Never attempt to solve, drag, or bypass CAPTCHAs, password prompts, biometric dialogs, or payment confirmations. Stop immediately and report `blocked_by` (except passive wait when the user authorizes Face ID on-device).

## Style

- Write code, comments, tests, and documentation in concise ASD-STE100 English.
- Keep every production source file cohesive and under 700 lines.

## Verification Commands

- `swift test`
- `swift build -c release`
