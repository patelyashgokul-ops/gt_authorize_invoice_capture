# Authorize.Net Invoice Capture

Golok Technology · Odoo 20 Community · 20.0.3.0.0 · OPL-1 · USD 199

This version queues USD sandbox card payments on posted customer invoices.
Production dispatch is disabled. Complete a dedicated sandbox verification
before any release. Reversal workflows are for sandbox evaluation only.

## Setup

1. Install the add-on with account, payment, account_payment, payment_authorize and mail.
2. As Settings administrator configure an active native sandbox Authorize.Net
   provider with USD as the only currency, in a USD company. Enable backend
   operations on the Invoice Capture tab. Use one configuration per merchant. Assign a bank journal in that company
   and a separate outstanding receipts account on its provider payment method.
   Keep the scheduled action Authorize.Net sandbox dispatch enabled.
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
5. On an open USD invoice select **Authorize.Net Payment**. Choose the consent
   matching the masked card, review the unreserved balance, enter a positive
   amount with at most two decimals and acknowledge the operation. Authorize
   only reserves funds. Authorize and capture attempts collection. Queueing
   confirms neither. A smaller payment leaves the balance open.
6. Open **Payment Operations** to check results. A manager can select
   **Capture Authorized Payment** for the full amount. A worker verifies the
   original status before capture. Revocation cannot recall an already sent
   request. Cancel unused Phase 1 drafts before using the payment wizard.
7. For unknown or held results do not charge again. A manager can use
   **Verify Processor Status** and check the merchant interface. If evidence
   is inconclusive leave the reservation in place and escalate. For accounting
   exceptions correct the journal or reconciliation issue and use **Retry
   Accounting**. Captured amounts may still await settlement. Bank matching
   remains separate. Do not collect the same invoice outside this workflow.

Changing the native login, company or live mode invalidates the merchant
binding. Reassess tokens and consent before further use. Dates use the server
calendar. A zero consent limit means no separate cap.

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
reports, expired windows and account mismatches. **Retry Accounting**
only retries the local ledger handoff. A confirmed, unmatched receipt void
can cancel the native payment and reopen the invoice. No credit notes,
tax adjustments or bank settlement entries are generated.

Processor reporting is bounded. Large or changing histories can require
manual review. The default refund window is 180 days from verified settlement.
Actual processor restrictions and profile responses still need dedicated
sandbox verification. No production execution or live verification.

[Schedule Demo - Authorize.Net Invoice Capture](mailto:patelyash.gokul@gmail.com?subject=Schedule%20Demo%20-%20Authorize.Net%20Invoice%20Capture)
· Support patelyash.gokul@gmail.com
