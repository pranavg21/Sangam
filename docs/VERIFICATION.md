# Verification record · 0.2.2

**Synthetic evaluation only.** On 22 December 2026 the Linux suite passed 169 tests with 87% line coverage across the configured Django packages. These local results describe the 0.2.2 source tree. Use the [verification workflow history](https://github.com/pranavg21/Sangam/actions/workflows/verify.yml) to check the specific Git revision you plan to run.

## What was exercised

| Check | Observation |
| --- | --- |
| PostgreSQL privileges and migration | Two sites, forced row security, restricted web and verification roles, schema rollback and re-upgrade, owner-only reconciliation, transactional import retry |
| Finance workflows | Original and supplemental advice, offsets, clawbacks, partial allocation, reversal, void, deadline amendment, coverage gaps, conflicting review and an uninvolved signer |
| Replacement evidence | A deposit referencing the voided original invalidated a pending close. After verifying the deposit date and closing with a separate signer, the downloaded PDF showed both deposits totaling ₹173 with ₹73 unallocated. The check passed after one replacement and after two. |
| Release checks | Temporary Git repositories with mismatched staged versions, an unreadable lockfile and private filenames were rejected. Three tests ran with no PostgreSQL socket available. |
| Continuity | 10,001 open items produced parts of 10,000 and 1. Every issue ID occurred once. An independent reader verified part hashes. A concurrent write completed outside the export snapshot. Revoking access during rendering stopped delivery. |
| Evidence and recovery | PDF readback with pypdf and PDFium, rendered pages checked with Poppler, mixed-script names, 100-line advice, maximum accepted amount, changed bank date, changed unsigned source, changed audit head, wrong roster and a later-history check |
| Browser | Chromium virtual authenticator and two-person close. A separate loopback demo sweep opened 24 pages at widths of 320, 390, 768, 1,024 and 1,440 pixels. No page errors, document overflows or automated axe violations were reported in that sweep. The public walkthrough was also checked with both payment orders and keyboard input. |
| Build checks | Django system check, migration drift check, Ruff, dependency compatibility and CloudFormation lint for both templates. Docker Compose configuration parsed on the workstation. Container builds and runtime smoke tests are separate CI steps. |
| Dependency audit | `uv audit --locked --no-dev` reported no known advisories or adverse project statuses for 27 runtime packages. The scan including development tools covered 45 packages with the same result. Scans exclude the OS and do not establish absence of unknown defects. |

The clean Linux demo reached the ready endpoint in 21.3 seconds and the browser opened the example by 25.9 seconds, after dependencies and PostgreSQL binaries were available. Startup time varies with storage, network and package caches.

**PDF reader limit.** PDFium returned the original Devanagari names in the mixed-script fixture. Some text extractors, including pypdf in this test, misread the order of certain shaped characters. Compare names with the signed browser view before using extracted text in another system. The tests use pypdf for amounts and PDFium for shaped text.

## Measured workload

The [individual observations](../benchmarks/synthetic-0.2.json) are elapsed seconds from a 0.2.0 loopback exercise before the PDF renderer changed. These bursts did not measure downloads. A separate fresh clone of the same synthetic database started each series. Each clone accumulated its own bursts. The fixture had 25 sites, 85,000 advice lines, 60,000 allocations, 600 service-approved historical closes and 52,525 open questions. Historical allocations were bulk-loaded for setup. Live test imports went through preview, confirmation and redirected detail. Reads requested the overview. Updates saved an exception.

| Active sites | Bursts | Completed | Import p95 | Overview p95 | Update p95 |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 3 | 10 | 90 / 90 | 0.584 s | 0.158 s | 0.155 s |
| 25 | 5 | 275 / 275 | 4.501 s | 1.042 s | 1.042 s |

The three-site bursts included three imports, three reads and three edits each. The 25-site bursts had 25 imports, 25 reads and five edits each. The percentiles use nearest rank over pooled observations by operation. The local 25-site series met the working goals of a read below two seconds and an import below ten seconds at p95. Earlier builds and other local runs have missed the read goal. Do not extrapolate this result to a particular cloud task size.

The exercise ran on Ubuntu 26.04 under WSL on x86-64, 16 available logical processors, Python 3.14.10, Django 5.2.20, PostgreSQL 17.12, uv 0.13.9, Gunicorn 27.0.1 with two workers of three threads each, Chromium 160.0.8195.19 and Playwright 1.66.0. Web, database and load generator shared one machine. PostgreSQL used a private Unix socket, JIT off and 128 MiB shared buffers. The trial excluded remote TLS, external services, task loss, backups under load and real users.

## Reproduce the checks

Install Git for the temporary repository tests. Start with an empty disposable PostgreSQL 17 cluster. Create a database named `sangam`, an isolated test operator with permission to create test databases and roles, and a non-login role `sangam_qa` without superuser, creation or row-security bypass privileges. Give the test operator permission to assume the test roles. The test harness creates a separate verification role. Set `DATABASE_URL` in the private test environment to the disposable database. Never point these commands at an existing installation.

```sh
uv sync --locked --python 3.14.10
uv run --frozen python -m playwright install --with-deps chromium
uv run --frozen ruff check desk tests tools sangam
uv run --frozen ruff format --check desk tests tools sangam
SANGAM_MODE=demo uv run --frozen python manage.py check
SANGAM_MODE=demo uv run --frozen python manage.py makemigrations --dry-run --check
SANGAM_MODE=test uv run --frozen python -m coverage run -m pytest -q --tb=short
uv run --frozen python -m coverage report --fail-under=85
uv pip check
uv audit --locked --no-dev
uv audit --locked
```

For the browser sweep, start the [local demo](../README.md#run-locally) on port 3000 and run `uv run --frozen python tools/review_demo.py`. On a fresh disposable demo, add `--check-pdf` to open the approved ADV-2045 example and verify the downloaded copy. This optional check creates one audit event and consumes one export from the demo quota. The [CI workflow](../.github/workflows/verify.yml) contains the infrastructure, container, health and dependency checks. Regenerate the inventory after changing the lock.

```sh
uv export --locked --no-dev --no-emit-project -o requirements.txt
uv export --locked --no-dev --format cyclonedx1.5 -o sbom.cdx.json
```

For the load exercise use a different, disposable, empty `sangam_peak` database. In demo mode use a temporary local secret shared by the load generator and web process, and a loopback `SANGAM_ORIGIN` with host `127.0.0.1`. As owner, migrate, grant runtime access, collect static assets, and run `uv run --frozen python -m tools.peak populate --sign-history --current-batches 10`. Clone the fixture for each series and refresh PostgreSQL planner statistics. Run the web process as the restricted runtime role on the same loopback origin with the worker settings above. Run `uv run --frozen python -m tools.peak exercise --active-sites 25 --number 8100` against that disposable database using the runtime role. Use a new four-digit number for each burst. On the fresh three-site clone, add `--active-sites 3 --update-each` in place of the 25-site option.

## What remains unverified

The suite does not constitute a security certification or a live recovery drill. No real hospital, payer, bank, clinical data, AWS deployment, backup restore from cloud storage or alarm delivery was used. Native Windows administration, ARM containers, all writing systems and assistive technologies beyond the recorded checks remain unverified. Obtain independent security, legal, privacy, continuity and operator acceptance before any real-data decision.
