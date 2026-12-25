# Security and redaction

Traces can contain sensitive data: prompts, tool inputs and outputs, customer records. Scrub them **client-side**, before
anything leaves your process, with the `redact=` hook.

!!! danger "Redaction is pattern matching, not a guarantee"
    Built-in detectors use deterministic regular expressions and checksum validation (Luhn for card numbers, ISO 7064
    mod-97 for IBANs), not ML. Review what you record before pointing AgentReplay at sensitive systems.

## Choose a profile

`init(redact=...)` accepts a profile name or a callable:

| Setting | What it does |
|---|---|
| `redact="standard"` | Masks known PII and secret **field names** and scans **free text** for emails, phone numbers, Luhn-checked card numbers, API keys, Bearer tokens, PEM keys, JWTs and IBANs. |
| `redact="strict"` | Everything in `standard`, plus SSNs, IPv4 addresses and compound key names. |
| `redact=agentreplay.redact_fields()` | Field-name masking only. **Does not scan free text.** Pass your own names: `redact_fields(["ssn", "card_no"])`. |
| `redact=agentreplay.create_redactor(...)` | Full control: profile, extra field names, custom rules, tokenization. |

## Build a redactor

--8<-- "samples/redaction.py"

**Tokenization** (`tokenize=True`) replaces each sensitive value with a deterministic token, so distinct values stay distinguishable and
replay fingerprints stay stable. Use a secret `salt` and keep it out of your repository.

## Verify what was stored

```bash
agentreplay redact-check <run_id>
agentreplay redact-check trace.json --profile strict
agentreplay redact-check --file trace.json --json
```

- With a run id, the trace is fetched from the ingest API, so an API key is required. The command **exits 1 if it finds anything**, so it works as a CI check.
- With a local file, no API key is needed.
- `--json` gives machine-readable output.

## Known limits

- Obfuscated text (for example `alice [at] example [dot] com`), lowercase IBANs, unprefixed proprietary tokens and bare local phone numbers can be missed.
- Luhn-valid IDs and four-part version strings can false-positive (`strict` IPv4).
- The `agentreplay.redaction` module docstring lists the limits per detector.

## Claude Code recordings

Tool output is scrubbed of secrets before it leaves your machine, and `AGENTREPLAY_CC_RECORD_PROMPTS=0` drops prompt text. See the
[Claude Code guide](guides/claude-code.md).

## Replay safety

Replay never calls live external tools: they are mocked from the recording. That makes it safe to replay a production failure on a laptop.

## API keys

Project keys are shown once and only a hash is stored. Rotate a key at any time; the old one stops working immediately. Never commit keys:
use `.env` files (git-ignored) and CI secrets.

## Reporting a vulnerability

Report vulnerabilities, including any redaction bypass, **privately** by following
[SECURITY.md](https://github.com/ritankarsaha/AgentReplay/blob/main/SECURITY.md). Do not open a public issue.
