# Security policy

## Reporting a vulnerability

**Please do not open a public issue for security problems.**

Preferred: use GitHub's private reporting, **Security → Report a vulnerability**
on this repository. Alternatively email **ritankar.saha786@gmail.com** with
"SECURITY" in the subject.

Include: affected component and version/commit, steps to reproduce, impact, and
any suggested fix. We aim to acknowledge within **3 business days**, give an
initial assessment within **7 days**, and coordinate a fix and disclosure
timeline with you. We credit reporters unless you prefer otherwise.

## Supported versions

The project is in early alpha. Only the latest release on PyPI and the current
`main` branch receive security fixes.

## Scope

In scope: the SDK (`agentreplay/`), control plane (`controlplane/`), ingest API
(`ingest/`), web viewer (`web/`), the `agentreplay-gate` GitHub Action, and the
CI workflows in this repository.

Examples we care about: authentication/authorization bypass, cross-tenant data
access, API-key or token exposure, SSRF, injection, unsafe deserialization,
replay hitting live external tools, redaction bypass, and supply-chain issues in
our workflows.

Out of scope: findings that need a compromised maintainer account or a
pre-compromised host, rate-limit tuning, missing best-practice headers with no
demonstrated impact, and issues in third-party services we depend on (report
those upstream).

## Notes for users

- API keys are stored only as SHA-256 hashes and shown once; revoke and rotate
  any key you suspect is exposed.
- Traces can contain sensitive data. Use the SDK's `redact=` hook before
  recording production traffic (it matches by field name and does not scan free
  text).
- Projects are isolated per account.
- Never commit `.env` files. If a secret is ever pushed, **rotate it first**,
  then clean history; deleting the commit is not enough.
- Secrets are scanned on every push and PR (gitleaks), and dependencies are
  monitored by Dependabot and CodeQL.

## Threat model

A written threat model for the ingest API and web viewer is in
[docs/threat-model.md](docs/threat-model.md).
