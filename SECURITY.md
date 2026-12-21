# Security and data handling

Sangam 0.2 is an evaluation build for generated records. There is no supported production release or hosted clinical service.

## Report privately

Use **Security → Report a vulnerability** on [the repository security page](https://github.com/pranavg21/Sangam/security) when available. If that option is unavailable, request a private contact channel from the maintainer without sharing sensitive details. Keep vulnerability details, credentials, logs, customer records and operational identifiers out of public issues and pull requests.

Include the version, affected workflow, expected result and a minimal example using invented data. If a credential was exposed, its owner should revoke it through the issuing service and follow their incident process.

## What leaves the workstation

- The public walkthrough uses fixed values. It fetches its own HTML, CSS, JavaScript, screenshots, font and logo. It has no upload form, external API, analytics or persistence. Hosting providers can receive normal web request metadata.
- The full local demo deliberately allows switching between fictional staff. Its database and generated credentials persist locally. Use a private workstation and loopback access only. A fresh install fetches packages, images and browser tooling from their upstream distributors.
- The application stores site and staff records, tokens, amounts, deadlines, decisions, session state and audit history in PostgreSQL. Downloads create separate copies outside database retention. Keep generated identities, enrollment material, reports, dumps, logs and local settings out of Git.
- The optional operations design can send verification metadata to a separate evidence bucket, infrastructure logs to monitoring and snapshots to recovery storage. No AWS account is configured by this repository. See [the operations guide](docs/OPERATIONS.md) for access, retention and recovery decisions.

See [architecture and limits](docs/ARCHITECTURE.md) for the scope of row security, audit records and independent verification.
