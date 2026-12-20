# Repository Rules

## License and Clean-Room Scope

- This repository is MIT-licensed and standalone.
- Keep zero GPL third-party imports anywhere in code, tests, or packaging (never import GPL `beancount` or any copyleft accounting package).
- Do not include personal data, personal bank account names, real ledgers, non-public samples, card numbers, phone numbers, local home paths, or AI attribution in any file. Use synthetic names such as `Maple Bank`, `Harbor Tea`, `bank-maple`, and `4321` for samples and tests; public CSV format preset identifiers (for example `chase`, `wise`, `apple_card`, `revolut`) are permitted.

## Runtime Constraints

- `src/kinako_collectors/` and `tests/` must use Python 3.9+ standard library only (verified under macOS `/usr/bin/python3`, Python 3.9.6).
- Use `from __future__ import annotations` and avoid Python 3.10+ runtime syntax (`isinstance(x, A | B)`, `match`/`case`).
- `swift/kinako-event-append/` uses Swift 6.2 with Foundation and Darwin only, and compiles with `.treatAllWarnings(as: .error)`.
- Never write raw bytes directly to iCloud Drive paths; always route iCloud Drive appends through `kinako-event-append` using `NSFileCoordinator` (`options: []`, never `.forReplacing`) and fail closed on `.icloud` placeholders, dataless FPFS files, unresolved conflicts, or symlinks.
- Never attempt to solve, drag, or bypass CAPTCHAs or rate-limit challenges. Collectors must stop immediately and report `blocked_by`.

## Style

- Write code, comments, tests, and documentation in concise ASD-STE100 English.
- Keep every production source file cohesive and under 700 lines.

## Verification Commands

- `swift test --package-path swift/kinako-event-append`
- `swift build -c release --package-path swift/kinako-event-append`
- `PYTHONPATH=src /usr/bin/python3 -m unittest discover -s tests -v`
