# Changelog

All notable changes are documented here. Format based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions follow
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added
- `examples/gallery/`: one minimal, self-contained example per adapter (raw Anthropic, raw OpenAI,
  LangChain, LangGraph, CrewAI, LiteLLM, OpenAI Agents SDK). Each records a run, replays it with
  zero live calls, and runs offline with no API key. CI executes all of them in an empty environment
  with outbound sockets blocked; `examples/README.md` indexes them with expected output (issue #140).
- Supply-chain hardening (issue #138): all GitHub Actions pinned to commit SHAs; zizmor workflow
  lint; OpenSSF Scorecard workflow and README badge; tag-driven release workflow that builds
  reproducibly, generates a CycloneDX SBOM, attests SLSA provenance and publishes to PyPI via
  trusted publishing behind an approval gate (see `docs/releasing.md`).
- Open-source readiness: contributing guide, code of conduct, issue/PR templates,
  security policy, secret scanning, CodeQL, DCO check, and complete `.env.example`
  files for the SDK, ingest API and web viewer.

### Changed
- **PyPI distribution renamed `agentreplay` -> `agentreplay-sdk`** (the bare name belongs to an
  unrelated project). The import package and the `agentreplay` command are unchanged.
- The package version is read from `agentreplay/version.py` (single source).
- `web/`: `next` 16.2.9 -> 16.5.0 and a lockfile refresh resolve all 31 `npm audit` advisories.
- Dependabot: 7-day cooldown, Docker base image and release-toolchain ecosystems.
- `agentreplay-gate` action: inputs no longer interpolated into shell; new `agentreplay-version` input.
- CI pinned to `ubuntu-24.04` (Python 3.9 is unavailable on `ubuntu-latest`).
