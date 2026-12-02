# NiuPay integration vs. NiuPay's README — review of 2026-12-01

Source: <https://github.com/sreejesh-s/niupay/blob/master/README.md> at commit
`8343345` (2026-11-23), "the NiuPay payment API guide for the new version"
(2026-11-22) plus "signed notifications" (2026-11-23). Our code was compared at
`fb4d388` (`fix/full-audit-2026-10`, production's backend). Line numbers below
are from that commit.

## What differed, and what changed

| # | README says | We did (file:line at fb4d388) | Now |
|---|---|---|---|
| 1 | `successUrl` / `errorUrl` carry **no `?`**: NiuPay appends `?paymentID=…`. | `main.py:4751-4752` sent `…/billing?status=success&trackid=…`. The return page then read the trackid as `pay_…?paymentID=…`, its status lookup 404'd, and the customer saw "Couldn't confirm payment status". NiuPay may also refuse such a URL outright. | Return URLs are `{API}/billing/return/{trackid}/success\|error`. That endpoint answers 303 to `{APP}/billing?status=…&trackid=…`, which both the live dashboard and the redesign already read. No frontend change. |
| 2 | Notifications are signed: `X-NiuPay-Signature` = base64 HMAC-SHA256 over `X-NiuPay-Timestamp` + `.` + raw body, keyed with NiuPay's **notification secret**. Reject a timestamp more than 5 min off. | `main.py:4695-4710` checked a hex HMAC of the body alone, keyed with our own `BILLING_WEBHOOK_SECRET`, so a real NiuPay signature never verified. Only the `?s=` secret in the responseUrl let notifications in. | `billing.verify_notification` implements the README scheme. Once `NIUPAY_NOTIFY_SECRET` is set, a valid signature is required, a bad one gets 401, and the responseUrl drops `?s=`. Until then the `?s=` secret still works. `BILLING_WEBHOOK_SECRET` is no longer read. |
| 3 | "Deliver only on a confirmed `CAPTURED`": treat the notification as a prompt and confirm with `GET api/payments`. | `main.py:4837` delivered whenever the notification's own `result` said `CAPTURED`. | A notification now triggers `GET api/payments/{paymentID}`. We deliver only if that says `CAPTURED` and its trackid, paymentID, amount and currency match ours. A match failure marks the payment failed and logs an error. If NiuPay can't be reached we answer 503 and change nothing. |
| 4 | `GET api/payments` (by paymentID or `?trackid=`, Bearer key) is "the only answer to trust". | `billing.py` had no status call, and `main.py:4905` (`/billing/status`) only read our DB. A lost or rejected notification left a paid payment pending forever. Production still has one pending from 2026-05-23. | New `billing.get_payment`. The return page's poll asks NiuPay at most once per 5 s per payment. A background pass every 10 min asks about payments pending for more than 2 min, at most once per 5 min each, going back up to 3 days. |
| 5 | A payment still `PENDING` an hour after it started was not paid. | Pending rows never expired. | After 2 h still `PENDING` (or unknown to NiuPay), the payment is marked failed. The extra hour covers NiuPay's own "about an hour" of asking KNET. If NiuPay later confirms `CAPTURED`, it is still delivered: the only allowed failed → captured move. |
| 6 | "Check before charging again": before a retry, check the earlier paymentID; if `CAPTURED`, don't start another. | `main.py:4713` `/billing/checkout` never looked. | Checkout first asks NiuPay about the org's earlier pending attempts at the same tier and term. If one was `CAPTURED`, it is delivered and checkout answers 409 instead of charging again. |
| 7 | Key the notification handler on `paymentID`. | `main.py:4830` keyed on trackid only and stored whatever paymentID the notification carried. | A notification whose paymentID differs from the one requestKnet gave us is refused (400). The stored paymentID comes from requestKnet, or from NiuPay's status answer. |
| 8 | `paymentID` is a 16-digit number: store it as text. | `main.py:4789` passed the JSON number through. Postgres coerced it, so no stored data is wrong. | Stored as `str(paymentID)`. |

## Already matched the README (kept as is)

- `POST api/requestKnet` sends form fields, not JSON (the May fix): `apikey`, `type`, `trackid`, `amount` with 3 decimals, `responseUrl`, `successUrl`, `errorUrl`, `language`. A `"status": false` answer marks the payment failed and returns 502.
- `type` comes from `NIUPAY_MODE` (1 = KNET test terminal, 2 = live). `language` is 1, and the KNET page is English either way.
- The notification fields are `result`, `paymentID`, `trackid`, `tranid`, `ref` and `niutrack`, read from a form or a JSON body.
- Capture stays idempotent: an atomic claim and the org extension happen in one transaction.

## Judgment calls, not changed

- Checkout reuses a pending payment link less than 60 s old. The README says never to reuse a link *for a retry*. Within 60 s, with no result yet, this is a double click, not a retry.
- `udf1`–`udf5` are not sent, and `niutrack`, `auth` and `postdate` are not stored.
- The older `api/verifyKnetTransaction` is not used, which is what the README recommends.

## Needs a live check with real keys

1. Paste NiuPay's notification secret on the key page (or set `NIUPAY_NOTIFY_SECRET`). Until it is set, signatures are not checked and the `?s=` secret is what admits notifications.
2. Make a KNET **test** payment (`NIUPAY_MODE=1`, card `888888 0000000001`, 09/30, any PIN) end to end. It should show that:
   - requestKnet accepts the new `successUrl`/`errorUrl`;
   - the notification's signature verifies, which proves the secret and raw-body handling;
   - `GET api/payments` answers in the documented shape (`amount` like `"3.000"`, `currency` `KWD`);
   - the billing page shows "Plan upgraded".
3. Press **Cancel** on KNET's test page. The result is `CANCELED`, and the page should show "Payment declined".
4. Retries are off unless NiuPay turns them on for us. Ask NiuPay to turn them on if we want a 503 to be retried. The poll and the background pass cover it either way.
5. DNS on the LXC is flaky. A failed status check shows as "still processing" on the return page and is retried by the background pass, so it is not a lost payment.
6. Production's one pending payment, from 2026-05-23, is older than the 3-day window, so the background pass leaves it alone.

## The owner's key page (`/platform.html`)

A page on the dashboard's domain, `app.khanshoof.com/platform.html`, where the
platform owner pastes NiuPay's API key and notification secret and picks Test
or Live. The keys are the platform's, not any organization's, so no org role
reaches the page.

- **Who:** only the user ids listed in `PLATFORM_OWNER_USER_IDS` in `.env`
  (comma-separated), signed in to the dashboard. API keys and OAuth tokens
  can't use it. Everyone else gets a 404, org admins included.
  - The list holds ids, not usernames. An org admin can create a user under
    any free username, so a mistyped or deleted owner name could be claimed,
    while a user id is never reused.
  - To find your id:
    `SELECT id FROM users WHERE username = '<your login>'`.
- **Write-only:** the page shows "Saved here, ending in …1234" or "From .env".
  A key is never sent back to the browser, and the fields empty after saving.
- **Storage:** the keys go in the `platform_settings` table, encrypted with
  AES-256-GCM using a key derived from `SECRET_KEY` (HKDF-SHA256). Each value is
  bound to its setting name.
  - If `SECRET_KEY` ever changes, saved keys can no longer be read. Billing then
    falls back to `.env`, and the page asks for the keys again.
- **Fallback:** `NIUPAY_API_KEY`, `NIUPAY_NOTIFY_SECRET` and `NIUPAY_MODE` in
  `.env` apply whenever nothing is saved. "Use .env instead" forgets a saved
  value.
- **Audit:** every save and removal is logged (`platform.niupay.update` /
  `platform.niupay.clear`). The log records which fields changed and the mode,
  never a key.
- **Test connection:** asks NiuPay for a payment that doesn't exist
  (`GET api/payments?trackid=khanshoof-connection-test`). "Not found" means
  NiuPay accepted the key, and 401 means it refused it. Nothing is charged.
- **Switching to Live** asks for confirmation first.
- **Files:** new `frontend/platform.html` and `frontend/platform.js`. No
  dashboard file changed, so nothing in the redesign is touched.
  - The page uses the dashboard's sign-in (the same session token in this
    origin's localStorage) and `config.js` for the API address.
  - It is English only.
- **To deploy:** the backend (new table, created at startup), the two
  frontend files, and `PLATFORM_OWNER_USER_IDS` in `.env`. Production's
  dashboard is built from another branch, so the two files must be added to
  that build.

