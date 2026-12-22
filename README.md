# Sangam

[![Verify synthetic release](https://github.com/pranavg21/Sangam/actions/workflows/verify.yml/badge.svg)](https://github.com/pranavg21/Sangam/actions/workflows/verify.yml)

**Sangam helps hospital finance teams trace private-insurer payments to bank deposits and keep every unresolved difference assigned to someone.**

[Try the fictional settlement](https://pranavg21.github.io/Sangam/) · [Run locally](#run-locally) · [Read the desk guide](docs/DESK.md) · [Check the evidence](docs/VERIFICATION.md)

![Sangam's fictional Lotus Hospital overview showing payment totals, cash matching and settlements](docs/images/overview.png)

## What a balanced deposit can hide

A payer allows ₹48,000, withholds ₹4,800 and offsets ₹700. The hospital receives the net ₹42,500 in two deposits. The bank balance is right. One case still falls ₹2,000 short of its expected allowance.

| Work | What Sangam records |
| --- | --- |
| Billing | Expected share and basis for each case, the original advice line, adjustments, supplements and their evidence |
| Accounts | Splits across payments and lines, signed reversals and unmatched amounts on both sides |
| Finance | Verified source dates, a second person's decision, a point-in-time close and named follow-up work |

A shortfall is a question for review. Recording it never increases reported collections.

**Version 0.2.2 is for synthetic evaluation only.** The public walkthrough works in the browser with fixed fictional data. The full demo runs locally and deliberately supports switching identities. Keep real claims, people, identifiers, bank data, credentials and documents out. The app has no live payment, payer, hospital or messaging integration.

## Run locally

Use Linux x86-64 containers with Docker Compose v2 and BuildKit. On a Windows or Mac workstation, use a Linux container engine. The first build needs access to the container registry and Python package index.

```sh
git clone https://github.com/pranavg21/Sangam.git
cd Sangam
docker compose build keys
docker compose up -d
docker compose ps -a
```

Open [localhost on port 3000](http://localhost:3000/). The `keys` and `prepare` tasks should finish successfully. The web and database services should remain healthy. Run `docker compose down` to stop. Named volumes keep demo edits and generated credentials together.

- If port 3000 is occupied, set `SANGAM_PORT` to `3012` in your shell and repeat startup. Visit [localhost on port 3012](http://localhost:3012/).
- To diagnose startup, use `docker compose logs --tail=60 keys db prepare web`. Keep logs private.
- To start a fresh exercise without discarding the previous demo, stop the first project, set `COMPOSE_PROJECT_NAME` to a new name and repeat startup.

<details>
<summary>Linux alternative using uv and PostgreSQL 17</summary>

Use a regular user, a short checkout path and a private Linux filesystem. Install PostgreSQL 17 server binaries and uv. Adjust `--pg-bin` to their location.

```sh
uv sync --locked --python 3.14.10
uv run --frozen python -m tools.demo_host --pg-bin /usr/lib/postgresql/17/bin
```

The launcher creates a private `.demo` database, uses a Unix socket and serves HTTP on loopback. Press Ctrl+C to stop. Never copy `.demo` into a release or share it.

</details>

## Follow one settlement

1. Search for **ADV-2048** at the fictional Lotus Hospital. The demo starts with Meera Shah, a finance lead.
2. Follow the ₹25,000 deposit to line 01. The other deposit contributes ₹2,000 to line 01 and ₹15,500 to line 02. [See the settlement screen](docs/images/settlement.png).
3. Open **CLM-20481**. Check the ₹2,000 allowance difference, its owner, deputy, evidence and follow-up. Withholding and the earlier offset have separate checks.
4. Choose **Review close** and submit. Switch to Aditya Rao from the profile menu. In **Approvals**, review the evidence and sign the close. Download the PDF.
5. Return to **Exceptions**. Open questions survive sign-off. Try the read-only view as Tara Desai or enter [another fictional settlement](examples/README.md).

## Engineering and limits

Sangam uses Django, PostgreSQL and server-rendered HTML. Amounts are integer paise. Application decisions bind reviewed snapshots. A digest cannot establish the truth of an external source or replace a regulated signature.

| Guide | Use it for |
| --- | --- |
| [Architecture](docs/ARCHITECTURE.md) | Trust boundaries, permissions and invariants |
| [Verification](docs/VERIFICATION.md) | Synthetic workload, tests, limits and reproduction |
| [Changes and upgrades](CHANGELOG.md) | Migration, schema and export changes |
| [Operations](docs/OPERATIONS.md) | Draft infrastructure, recovery and prerequisites for any live evaluation |
| [Security](SECURITY.md) | Reporting concerns privately and protecting data |
| [Development](CONTRIBUTING.md) | Running local checks and proposing a change |

The production configuration is a design for independent review. Live use requires separate security, privacy, operational and recovery validation. This repository does not deploy a hospital service.

## Rights and credits

The original application is published for inspection with all rights reserved. No open-source licence has been granted for the application. Bundled assets keep their own terms. See [third-party notices](THIRD_PARTY.md) and the [runtime dependency inventory](sbom.cdx.json).
