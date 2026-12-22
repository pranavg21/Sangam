# Operating the desk

## Scope and authority

Work on one hospital, one private payer, one account alias and INR at a time. Use only the fictional records in this evaluation. The hospital remains the source of record. No funds move through Sangam. The desk supports review and handover. It cannot determine legal entitlement, collect from a patient, submit to a payer, post to the general ledger, file tax returns or confirm receipt of a message sent elsewhere.

| Role | Day-to-day responsibilities |
|---|---|
| Billing lead | Record advice, expected payer share and evidence, propose terms, check contract triggers and pursue assigned questions. |
| Accountant | Record bank entries, verify source coverage, allocate cash and propose reversals or voids. |
| Finance lead | May perform operational work, review another person's request, sign eligible snapshots, export and acknowledge handover. Preserve a clean independent checker. |
| Read only | Inspect records and history. No financial writes, approval decisions or finance downloads. A limited-duration support account must use this role. |

At least two permanent operating staff must be available for assignments. In practice name at least two finance leads plus distinct preparers. A third eligible person can be necessary when changing access or when a checker contributed to preparation. Never share a credential to finish a close.

## 1. Establish the complete population

Agree on the payer, transfer account, dates, agreement version, processing basis and authoritative records. Freeze the current open list and control totals before a trial. Have a separate person count source lines and add the totals. A file that agrees with its own subtotal proves very little.

Use the exact templates from the intake screen or [practice files](../examples/README.md). UTF-8 CSV, exact headers, one file at most 256 KiB and 100 rows. Manual entry permits up to ten rows. Keep a single advice within its row bound. Decline oversized documents until a controlled grouping procedure is agreed. Do not invent new advice references to fit.

Tokens begin with one to six uppercase letters and a hyphen. Follow with one to three groups of one to eight uppercase letters or digits, separated by hyphens. Include one to nine digits in total, no spaces and at most 32 characters. Examples include DOC-104 and CLM-84A. Use independent aliases for case, advice, transfer and evidence. A token that happens to pass syntax checks can still identify a person. The hospital controls an independent, protected crosswalk.

Never upload a statement, identity number, patient narrative, image or original payer file. No hidden columns, formulas, remarks or account numbers. Stop if a source depends on identifiers the team cannot safely remove. Training and demos use invented entries only.

## 2. Compare entitlement and deposits separately

**Allowance** equals the supported expected payer share less active gross allowances on the same case, including supplements. Unknown expectations stay unknown. Store the original expectation once, with evidence and one of tariff, contract or package. A billing total, patient share or preliminary authorisation alone is insufficient. Confirm reductions independently.

**Net advice** equals allowed gross less withholding plus signed adjustments. Show a prior deduction as a negative offset or clawback and a prior credit as a positive addition. Require the linked prior run and line and evidence. A supplement uses the existing case with a blank expected field and unknown basis. One case can appear once per advice. Signed values use plain rupees and at most two decimals, without commas, spaces or symbols.

**Unmatched cash** is the net of each advice line less signed allocations. Review the absolute balances so opposing signs cannot conceal work. **Unapplied bank value** is the amount of a transfer less signed allocations to lines. The same missing link can appear on both sides. Do not add the two queues or turn them into a recovery figure.

Check the preview against the independent controls. An advice needs payer, source, decision date, receipt date, reference, row count, gross total and net total. A bank extract needs payer, source, count and total. Use posting date for source coverage. Value date is retained separately. A preview expires after ten minutes. On failure, inspect the saved record, activity and control totals before attempting anything again.

## 3. Match and resolve

Trace a deposit to its remittance evidence. Exact reference and amount can guide a search. They cannot establish a split. Enter only the supported portion. Leave partial receipts, ambiguous mappings and unallocated cash visible. For a wrong allocation, request a reversal and obtain independent approval before a new allocation. A reversal records the compensating entry. It preserves the original.

Use the exception worklist for unknown allowances, overpayments, tax evidence, prior adjustments, queries and cash balances. Each open item has an owner, a different deputy, action and next review. Cash questions follow confirmed allocations. Manual resolution of non-cash questions requires review. A confirmed supplementary receipt requires a balanced allowance, supported positive supplement and matching bank evidence. Finance still needs to verify attribution and later reversals outside the application. Never assume a charge should be passed to the patient.

For contract questions, check scope, effective dates, source, version, clause, trigger, inclusive counting, calendar, holidays, IST cutoff, channel and submission proof. One approved applicable rule is required. Ambiguity means verify today. Finance must confirm which receipt governs a split trigger. Recheck after changes. Where the rule does not fit the available model, use the earlier defensible manual escalation while the hospital obtains an interpretation. Do not assume a general 15-day deadline. Sangam sends no reminders or correspondence.

## 4. Approve and retain

In Reports, check every relevant payer period including quiet days. Enter the independently known line and bank counts, net totals, dates and evidence. A check may span up to 93 days. Cover the advice receipt date, every linked posting date and every open bank entry naming this advice, or a voided advice it replaced, for the same payer. Late deposits may require several checks. Review each interval. Overlaps count once, and gaps remain unchecked. Recheck changed sources. Escalate any interval you cannot verify.

The unallocated amount on a version 2 sheet covers open bank entries linked to or naming the advice or one it replaced. The timestamped payer-wide total is live context outside the signed sheet. The preparer requests a close. An eligible finance lead who did not prepare the advice, bank evidence or source control decides the request. Changed information can invalidate a pending decision. Return for correction if the evidence is inadequate. Sign with exceptions only if each unfinished matter has been explicitly accepted and assigned. Download the PDF from the decision history. For a name outside the supported fonts, review the complete browser sheet and escalate for a verified copy. Never alter a name to force an export. The recorded approval and digest bind a historical snapshot. A report is not a certified digital signature or evidence of payment by itself.

Each CSV includes a stable site ID and payer code. Use the code to distinguish insurers with the same display name. Advice and cash extracts show active sources. Allocation history, filtered by advice receipt date, retains both original and reversing movements after voids. Check both source states. The action list covers the whole site and includes each issue ID, advice, line and original query reference where available.

Downloads require a finance lead and recent verification. The limit is 20 downloads per hour per site and finance lead. Limit each period extract to 10,000 rows. The complete handoff automatically becomes a ZIP above 10,000 rows. Open `manifest.json`, confirm the total, compare each file’s SHA-256 digest and check for missing or repeated issue IDs. All parts share one export ID and snapshot. If the queue changes, download a fresh copy before acknowledging. Store copies only in approved storage and manage expiry separately.

## 5. Daily handover and interruption

1. Open overdue and unverified items. Assign holiday coverage and confirm that the next reviewer has access.
2. Reconcile source coverage and the open list. Finance acknowledges the current handover in Reports. Preserve an authorised local action list before shift change and sign out.
3. During downtime keep an approved local log with time, source alias, intended change, evidence, status, owner, backup and earliest deadline. Continue required actions through the hospital's usual channels.
4. On return, compare every local entry to the activity log, source controls and allocations. A timeout can occur after a commit. Check the exact source first. Do not create a second reference to force a retry.
5. Reconcile changes with an independent checker. If any cross-hospital exposure, wrong allocation, missing work or disclosure is suspected, stop the affected flow and invoke [the incident procedure](OPERATIONS.md).
