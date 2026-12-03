# Changelog

All notable changes are documented here. Format based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions follow
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added
- Open-source readiness: contributing guide, code of conduct, issue/PR templates,
  security policy, secret scanning, CodeQL, DCO check, and complete `.env.example`
  files for the SDK, ingest API and web viewer.

### Fixed
- Regression cases now reject priorities other than `P0`, `P1` and `P2` with a
  400, both when promoting a run and when capturing an incident, instead of
  storing a typo that fell through to the gate's unknown-priority fallback.

### Changed
- CI pinned to `ubuntu-24.04` (Python 3.9 is unavailable on `ubuntu-latest`).
