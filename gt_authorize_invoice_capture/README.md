# Authorize.Net Invoice Capture

Golok Technology · Odoo 20 Community · 20.0.5.0.0 · OPL-1 · USD 199

This version queues USD sandbox card payments on posted customer invoices.
Production dispatch is disabled. Complete a dedicated sandbox verification
before any release. Reversal workflows are for sandbox evaluation only.

## Setup

1. Install the add-on with account, payment, account_payment, payment_authorize and mail.
2. As Settings administrator configure an active native sandbox Authorize.Net
   provider with USD as the only currency, in a USD company. Enable backend
   operations on the Invoice Capture tab. Use one configuration per merchant. Assign a bank journal in that company
   and a separate outstanding receipts account on its provider payment method. Configure one manual outbound method with an outstanding payments account. Both outstanding accounts must allow reconciliation.
   Keep the scheduled action Authorize.Net sandbox dispatch enabled.
3. Assign Payment Operator to prepare consent and payment drafts, Payment Manager
   to verify consent and approve refunds, Payment Accountant to request refunds,
   or Payment Auditor for read-only review. Managers inherit operator and
   accountant rights. Operators and accountants inherit native billing rights.
4. Open **Authorize.Net Operations → Customer Consents** and select a native card token and its exact customer.
   Keep the signed agreement in your controlled document repository. Enter its
   locator as DOC- followed by 6–32 uppercase letters. Optional receipt files
   must contain exactly SIGNED followed by one space and the locator, no newline.
   Never enter card, bank or credential data. A locator alone cannot establish
   compliance. Managers must verify the evidence and merchant before activation,
   particularly for tokens created before installation.
5. On an open USD invoice select **Authorize.Net Payment**. Choose the consent
   matching the masked card, review the unreserved balance, enter a positive
   amount with at most two decimals and acknowledge the operation. Authorize
   only reserves funds. Authorize and capture attempts collection. Queueing
   confirms neither. A smaller payment leaves the balance open.
6. Open **Payment Operations** to check results. A manager can select
   **Capture Authorized Payment** for the full amount. A worker verifies the
   original status before capture. Revocation cannot recall an already sent
   request. Cancel unused drafts before using the payment wizard.
7. For unknown or held results do not charge again. A manager can use
   **Verify Processor Status** and check the merchant interface. If evidence
   is inconclusive leave the reservation in place and escalate. For accounting
   exceptions correct the journal or reconciliation issue and use **Recover Accounting**. Captured amounts may still await settlement. Bank matching
   remains separate. Do not collect the same invoice outside this workflow.

Changing the native login, company or live mode invalidates the merchant
binding. Reassess tokens and consent before further use. Consent dates use the server
calendar. Dashboard activity uses your configured Odoo time zone or UTC. A zero consent limit means no separate cap.

## Reading the dashboard

Start with the active company and Sandbox. Select a provider number and
merchant generation to narrow the view. Only scopes with visible USD operations
appear. The production filter is read-only. Refresh reads local records.
The poll time is the most recent successful check in scope. Other rows may
be older. Check each operation before acting.

The period covers first confirmed captures and dated processor settlements.
A later void leaves the original gross capture in history. Net subtracts
settled refunds from settled captures before fees and bank funding adjustments.
The chart groups by settlement day, or month for periods over 46 days.
Only dates with events appear. Select a card for the supporting records.

Current exposure ignores dates. An open authorization may still require
preflight checks. Unknown operations can overlap other holds. Never add
these cards together. Use **Action required** for the oldest cases in
each priority group and open the full registers for the remaining cases.

## Sandbox reversals

Open the original payment operation. Managers can request a full authorization
void or a full unsettled payment void. A change to settled status requires
a separate refund. Use **Verify Refund Eligibility** for a captured payment.
Check the verification timestamp. A displayed balance can change.

Operators can request a full, partial or remaining balance refund in USD.
Choose a posted customer credit note reversing the invoice for a commercial
return. Only a duplicate payment correction can omit the note. Enter a short
document reference, never a card number. The refund always targets the
original profile. Archived tokens, conflicting ownership, incomplete histories
and missing settlement dates block execution.

By default a different manager must approve. The provider can instead use
a cumulative USD threshold or exempt manager requests. Approval reserves
the amount. A manager must separately select **Queue Approved Refund**.
Cancel and replace an incorrect request before execution. Only one request
can await approval or dispatch at a time. Accepted refunds reduce the balance
even while settlement is pending.

**Verify Refund Status** and **Verify Void Status** only read gateway data.
Acceptance may precede settlement. Never retry an unknown operation or
submit a competing credit from the merchant portal. Escalate ambiguous
reports, expired windows and account mismatches. **Recover Accounting**
only retries the local ledger handoff. A confirmed, unmatched receipt void
can cancel the native payment and reopen the invoice. No credit notes,
tax adjustments or bank settlement entries are generated.

Processor reporting is bounded. Large or changing histories can require
manual review. The default refund window is 180 days from verified settlement.
Actual processor restrictions and profile responses still need dedicated
sandbox verification. No production execution or live verification.

## Financial controls

**Processor Settlements** shows verified batch identities and managed USD
captures less refunds. A listed batch may include other merchant transactions. When matching statistics are available, merchant-wide charges and refunds appear separately.
Incomplete coverage requires review. **Financial Reconciliation** shows
sandbox operations, outstanding authorizations, pending amounts and settled
flow. A batch total excludes fees and does not establish a bank deposit.
Use the linked journal entry and reconciled statement lines for accounting review.

Managers can verify processor status. The separate **Authorize.Net sandbox
verification** scheduled action is off by default. An administrator can enable
it after confirming merchant access. Its default interval is 30 minutes.
It reads processor reports and updates local evidence. It cannot submit
charges, voids or refunds. Keep the dispatch job separate.

Assign at least one active Payment Manager per company for review activities.
Acknowledging an exception preserves the financial hold. A Payment Accountant
can select **Recover Accounting** after checking the identified payment and
the invoice or credit note. Correct configuration problems first. Recovery
uses the current open accounting date and refuses a locked submission period.
There is no date override. If the processor record conflicts with Odoo, keep
the reservation and escalate to the accountant and merchant support. Portal
transactions require review. No automatic external refund adoption is provided.

## Troubleshooting

| Symptom | Safe next step |
|---|---|
| No eligible card | Use Odoo's native sandbox checkout or saved payment method flow with tokenization enabled. Verify the active card belongs to the same merchant, company and exact customer. This add-on cannot create card profiles. |
| No consent | Verify the signed terms, card, permitted amount and dates. Have a manager activate the consent. Replace revoked or expired consent. |
| Unsupported currency | Use USD for the company, invoice, journal and provider. Do not convert an authorization. |
| Journal error | Check the provider receipt method, manual outbound method, outstanding accounts and customer receivable. |
| Authorization expired | Verify release with the processor before considering a new authorization. Never capture a stale hold. |
| Held or unknown | Stop collection and refund attempts. Ask a manager to verify the original reference and escalate ambiguous evidence. |
| Refund exceeds balance | Refresh eligibility and compare settled value, processor credits and unresolved commitments. Check the credit note residual. |
| Approval required | A separate manager reviews **Refunds awaiting my review**. Rejection requires a reason. Execution remains a separate action. |
| Refund pending settlement | Check the original refund operation. Wait for a verified settlement date. Do not issue another credit. |
| Locked period | Ask an accountant to review the posting period and company locks. Do not override the date. |
| Missing accounting | After confirming processor acceptance and fixing the cause, recover accounting from the exception. Verify one payment and the document residual. |
| Reporting unavailable | Check the sandbox configuration and reporting access. A local refresh cannot refresh processor evidence. Escalate incomplete history. |

Merchants control native credential access, consent retention, payment
security and applicable compliance. This module excludes ACH, recurring or
bulk collection, partial captures, disputes, fees and bank payout matching.

[Schedule Demo - Authorize.Net Invoice Capture](mailto:patelyash.gokul@gmail.com?subject=Schedule%20Demo%20-%20Authorize.Net%20Invoice%20Capture)
· Support patelyash.gokul@gmail.com

