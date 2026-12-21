# Development guide

Use generated records and an isolated local database. Never attach the demo, tests or load generator to a hospital or shared database.

## First checks

On Linux x86-64 with PostgreSQL 17, uv and Python 3.14 available, follow [the reproducible checks](docs/VERIFICATION.md). The [workflow](.github/workflows/verify.yml) shows the clean-runner setup. Use `uv sync --locked --python 3.14.10` and run tools with `uv run --frozen`.

- For a money or workflow change, write a failing example first. Check integer paise, matching, open obligations and the independently recomputed result.
- For a permissions change, exercise two sites and both restricted database roles. Use a real PostgreSQL transaction when testing races or rollbacks.
- For an export, reopen the file using an independent reader and compare it with the reviewed source. Include date, sign, payer, site and row identity.
- For a screen change, check keyboard use, a narrow display, empty states and the fictional walkthrough. Keep external scripts and analytics out of the application.

## Prepare a change

Describe the workflow, the result before and after, and any migration or rollback implications. Include the commands you ran, their outcomes and any untested environments. Use only fictional records in screenshots.

Run `python tools/check_release.py` after staging the files you intend to publish. Review `git diff --cached --stat` and inspect every staged path. The check complements manual review and secret scanning. Follow [the security policy](SECURITY.md) for sensitive reports. Review the [rights notice](README.md#rights-and-credits) before distributing code.
