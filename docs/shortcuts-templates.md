# iPhone Shortcuts Dual-Active Capture Guide

Kinako supports zero-touch iPhone capture through iOS Shortcuts `AppIntents` alongside optional Mac collectors (`bank_sms` and `ictrl_phone`). Because iPhone Shortcuts and Mac collectors write to separate `source_file` streams under the shared deterministic `sms-<12hex>` ID contract, running both simultaneously does not double-book transactions.

## 1. Real-Time Bank SMS Personal Automation

Use this automation to capture debit/credit card alerts on your iPhone immediately upon arrival.

1. Open the Apple **Shortcuts** app -> **Automation** -> **+** -> **Message**.
2. Set **Sender** to your bank's SMS sender (or set **Message Contains** to a stable keyword such as your card tail digits).
3. Choose **Run Immediately** (disable *Notify When Run* for silent background capture).
4. Add action **Kinako -> Capture Receipt Text** (`CaptureReceiptTextIntent`):
   - **Text**: select **Shortcut Input** (the incoming SMS body).
   - **Channel** *(optional)*: leave blank for auto-detection or enter a matching channel identifier (for example `bank-maple`) so it aligns with your Mac `bank_sms` rule.
   - **Received At** *(optional)*: leave blank (defaults to current local timestamp).

### Dual-Active Deduplication With Mac `chat.db`

Two distinct mechanisms prevent double-booking when both iPhone Shortcuts (`source_file: "shortcuts-text"`) and Mac `bank_sms` (`source_file: "events/mac-chatdb.jsonl"`) run for the same bank channel:

- **Exact-field deterministic ID match**: When both collectors extract the identical canonical fields (`channel`, civil `time`, `amount`, `currency`, `direction`, and `balance_after`), both derive the identical `sms-<12hex>` `trade_no` and `id`, deduplicating directly on ID.
- **Cross-minute folding (`<= 120 seconds`)**: When delivery timestamps differ across a minute boundary (producing different `sms-<12hex>` hashes because `time` is part of the hash), Kinako's `SMSDeduplication` folds the two observations into one Inbox item as long as `channel`, `currency`, `direction`, `amount`, and `balance_after` match and their `source_file` values are distinct — while never collapsing two separate purchases from the same collector.
- **Offline fallback**: If the iPhone is offline or Git push fails temporarily, Kinako stages the captured event into the App Group `EventSpool` and drains it on next launch or foreground sync.

## 2. Apple Pay Tap Personal Automation

Use this automation to record contactless Apple Pay transactions immediately after tapping.

1. Open **Shortcuts** -> **Automation** -> **+** -> **Transaction**.
2. Select your Apple Pay cards and choose **Run Immediately**.
3. Add action **Kinako -> Capture Transaction** (`CaptureTransactionIntent`):
   - **Amount**: **Transaction -> Amount**
   - **Merchant**: **Transaction -> Merchant**
   - **Payment Method**: **Transaction -> Card or Pass**
   - **Direction**: **Out**
   - **Channel**: `apple-pay` (or your configured channel key in `rules/booking.json`)

## 3. Ad-Hoc Receipts via Share Sheet OCR

For screenshots or payment receipts from apps that do not send SMS alerts:

1. Take a screenshot or open the receipt image.
2. Tap **Share** -> **Kinako** (`ShareExtension`).
3. On-device Vision OCR extracts amount, currency, merchant, payment method, and order ID completely offline (zero network or Keychain access in the extension).
4. Review the compact sheet and tap **Save** to queue the event into the App Group spool for automatic import into Kinako Inbox.
