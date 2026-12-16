# Changelog

All notable changes are documented here. Format based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions follow
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added
- Cursor pagination across ingest list endpoints (`runs`, `runs/{id}/spans`, `incidents`,
  `filings`, `model-runs`, `regression-cases`, `results`, `auth-events`, `trust/history`)
  with composite keyset indexes, consistent `{"items", "next_cursor", "total_count"}`
  envelope (`?envelope=true` / `?cursor=`), `Deprecation` headers on legacy defaults,
  SDK/controlplane multi-page fetching, and Load More + counts in the web viewer (#147, #14, #46).
- Redaction v2: free-text PII/secret detectors (email, phone, Luhn-checked card numbers,
  API-key shapes, JWTs, mod-97 IBANs), named profiles (`off`, `standard`, `strict`) with
  custom regex/callable rules, deterministic reversible-within-run tokenization, and
  `agentreplay redact-check <run>` CLI verification (#112).
- Open-source readiness: contributing guide, code of conduct, issue/PR templates,
  security policy, secret scanning, CodeQL, DCO check, and complete `.env.example`
  files for the SDK, ingest API and web viewer.

### Fixed
- Regression cases now reject priorities other than `P0`, `P1` and `P2` with a
  400, both when promoting a run and when capturing an incident, instead of
  storing a typo that fell through to the gate's unknown-priority fallback.

### Changed
- CI pinned to `ubuntu-24.04` (Python 3.9 is unavailable on `ubuntu-latest`).

### Fixed
- Dashboard: hourly and daily windows now follow the viewer's IANA timezone, so
  days that cross a daylight-saving change show 23 or 25 hours with no missing
  or duplicated hour (#148).