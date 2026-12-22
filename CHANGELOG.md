# Changes

## 0.2.2 · 22 December 2026

Rebuild the demo image or sync the lockfile when upgrading from 0.2.1. No schema migration is needed.

- A close now includes open bank entries that name a voided advice it replaced. They need a verified posting date, appear in the handoff and count toward the preparers. The settlement and bank pages suggest the same matches. Review earlier signed replacements that may have missed such entries. Their signed copies do not change.
- A positive supplement on a claim already resolved as paid returns that claim to review, even when the gross allowance is unchanged. Previously the integrity check rejected this valid entry and froze the site.
- The order of open items on a close sheet no longer depends on the current time, so passing a cutoff cannot invalidate an unchanged request. A close submitted before this change may need to be submitted once more.
- Reopening a resolved allowance question also reopens closed supplement advices on the same claim.
- Administrative commands take locks in the same order as web requests. Previously a concurrent save could deadlock and roll back an emergency suspension.
- The activity log records each pending close or void request that a source change makes stale.
- The publication check reads the project, lockfile, requirements and dependency inventory from the Git index together. It also rejects more private file types. Running only non-database tests no longer attempts to grant PostgreSQL roles.

## 0.2.1 · 22 December 2026

- Replaced the PDF renderer with a fixed, local Typst template. The installation no longer includes ReportLab or Pillow. The first 0.2.0 CI run flagged [GHSA-rr9w-vmjp-9cg9](https://github.com/advisories/GHSA-rr9w-vmjp-9cg9) on 22 December. No scanner exception was added.
- Every page carries the advice reference, snapshot digest, full export ID, named recipient and page count. The local reader checks cover all 100 lines of a full advice, large rupee amounts, long references, mixed Latin and Devanagari names and failed renders.
- Rebuild the demo image or sync the new lock before upgrading. No schema migration is needed from 0.2.0. Existing decisions keep their original snapshots and digests. A newly issued PDF has a new export ID and different layout.

## 0.2.0 · 21 December 2026

This is a synthetic evaluation release. It changes the database schema, the contents of new close sheets and the export contract.

### Settlement review

- An open bank entry naming an advice now needs a verified posting date, even when no allocation exists. Each checked interval appears on the sheet. Overlaps count once in the combined control totals. Preparers include the people who entered the bank evidence shown.
- Version 2 sheets distinguish claim evidence, line evidence, adjustment type, prior line and query reference. The live payer-wide queue is separate from the signed advice totals. Older decisions keep their original contents and display a warning.
- Incoming replies retain the original payer query reference. Failed imports roll back before retry. A new offset or a reversed supporting receipt returns affected paid outcomes to review. An addition alone cannot turn a fully withheld line into evidence of payment.
- A new agreement with identical calculation terms carries forward only eligible deadlines and links them to the active version. Disjoint agreements leave other dates intact. Reopened work requires two eligible operators.
- Dashboard links retain their period and payer. Incomplete matches cannot display 100%. Indian currency amounts stay together on the PDF. Embedded Latin and Devanagari fonts cover the tested names. An unsupported character stops PDF delivery and leaves the approved browser sheet available.

### Files and operations

- CSVs include stable site and payer identifiers. Allocation history preserves both movements after a void. The full handoff uses a ZIP above 10,000 rows. Read columns by name and validate each part against `manifest.json`.
- Exports render from one read snapshot. Access and quota are checked again under a short write lock before delivery. Administrative outputs link a committed authorization to a delivery record.
- The independent restore manifest now includes `fact_schema` and `financial_digest`. An exact check rejects a changed financial projection even if event counts and the audit head agree.
- Backup copy alarms use the destination vault. The recovery template requires a lock mode and regional alarm topic.

### Upgrade a synthetic rehearsal

1. Keep a fenced backup, the old build, the original external query register and an independently verified manifest. Test the restore with its matching version. A fresh demo is the simplest way to evaluate 0.2.0.
2. With writers stopped, run `python manage.py migrate --noinput` and `python manage.py grant_runtime --operations` as the migration owner. Review `0003_preserve_query_reference` before applying it. Row security remains enabled. Untouched version-one queries inherit their recorded evidence. Later versions with uncertain origins remain blank.
3. Reconcile unresolved legacy references and inconsistent open assignments under the [custody procedure](docs/OPERATIONS.md). Reopen an affected legacy settlement for independent review if its original evidence cannot establish completeness. Rebuild pending requests whose source version changed.
4. Run `check_integrity` under the verification role, reconcile original source totals and capture a fresh independently authenticated manifest. Exercise the fenced restore. Only the separately authorised custodian may lift an existing freeze.
5. To roll back, fence the service and restore the matching pre-upgrade database and code together. Export and reconcile intervening work first. Reversing the column migration alone loses newly recorded query identities.
