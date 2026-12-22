# Authorize.Net Invoice Capture

Golok Technology · Odoo 20 Community · 20.0.1.0.0 · OPL-1 · USD 199

Phase 1 records consent and reserves invoice payment drafts. It never submits
payments or refunds, creates accounting entries or changes portal capabilities.
Native payment actions remain separate. A draft does not block the portal.

## Setup

1. Install the add-on with account, payment, account_payment, payment_authorize and mail.
2. As Settings administrator configure an active native sandbox Authorize.Net
   provider with USD as the only currency, in a USD company. Enable backend
   operations on the Invoice Capture tab. Production permission defaults off.
3. Assign Payment Operator to prepare consent and payment drafts, Payment Manager
   to verify consent and approve refunds, Payment Accountant to request refunds,
   or Payment Auditor for read-only review. Managers inherit operator and
   accountant rights. Operators and accountants inherit native billing rights.
4. Open Invoice Capture and select a native card token and its exact customer.
   Keep the signed agreement in your controlled document repository. Enter its
   locator as DOC- followed by 6–32 uppercase letters. Optional receipt files
   must contain exactly SIGNED followed by one space and the locator, no newline.
   Never enter card, bank or credential data. A locator alone cannot establish
   compliance. Managers must verify the evidence and merchant before activation,
   particularly for tokens created before installation.
5. Use Payment Operations on a posted invoice to reserve an amount. Cancel
   unused drafts to release the reservation. Replace incorrect records.
   Refund requests need a verified settled original, unavailable from this phase.

Changing the native login, company or live mode invalidates the merchant
binding. Reassess tokens and consent before further use. Dates use the server
calendar. A zero consent limit means no separate cap.

[Schedule Demo - Authorize.Net Invoice Capture](mailto:patelyash.gokul@gmail.com?subject=Schedule%20Demo%20-%20Authorize.Net%20Invoice%20Capture)
· Support patelyash.gokul@gmail.com
