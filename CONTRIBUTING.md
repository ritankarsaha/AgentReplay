# Contributing to AgentReplay

Thanks for helping make agent failures reproducible. Bug reports, docs fixes,
adapters for new frameworks and test cases are all welcome.

By participating you agree to the [Code of Conduct](CODE_OF_CONDUCT.md).
Security problems go through [SECURITY.md](SECURITY.md), **not** public issues.

## Licensing of contributions

Different parts of the repo have different licences (see the table in the
[README](README.md#repository-layout-and-licensing)):

- `agentreplay/`, `controlplane/`, `examples/`, `tests/`, `.github/actions/`
  are **Apache-2.0**. Your contribution is licensed under Apache-2.0
  (Apache License section 5, inbound = outbound).
- `ingest/` and `web/` are **source-available** under their own `LICENSE`
  files. Contributions there are welcome, but by opening a PR you grant the
  maintainers the right to use and relicense them as part of the hosted service.

We use the [Developer Certificate of Origin](https://developercertificate.org/):
sign off every commit with `git commit -s`. CI checks this.

## Ways to contribute

| I want to... | Do this |
|---|---|
| Report a bug | Open a [bug report](../../issues/new?template=bug_report.yml). A minimal repro is gold. |
| Propose a feature | Open a [feature request](../../issues/new?template=feature_request.yml) *before* writing a big PR. |
| Ask a question | Use [Discussions](../../discussions) rather than issues. |
| Pick something up | Look for `good first issue` and `help wanted` labels; comment to claim it. |

## Development setup

Requirements: Python 3.9+ (3.11+ for `ingest/`), Node 22+, Postgres 14+ and
Redis only if you run the full ingest stack.

```bash
git clone https://github.com/ritankarsaha/AgentReplay.git
cd AgentReplay

# SDK + control plane
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env              # fill in only what you need
pytest -q

# Ingest API (separate venv recommended; needs Python 3.11+)
pip install . "./ingest[dev]"
cp ingest/.env.example ingest/.env
(cd ingest && pytest tests -q)    # tests use SQLite, no Postgres needed

# Web viewer
cd web
cp .env.example .env.local
npm ci
npm run dev
```

Most tests need **no network and no API keys**: LLM calls are mocked or served
from recorded cassettes. Never write a test that requires a real key.

## Before you open a PR

Run what CI runs:

```bash
pytest -q                                         # SDK
(cd ingest && pytest tests -q)                    # ingest
(cd web && npx tsc --noEmit && npx eslint app components lib auth.ts && npm test && npm run build)
```

Checklist:

- [ ] One logical change per PR; keep diffs focused and small where you can.
- [ ] Tests added or updated. Bug fixes include a test that fails without the fix.
- [ ] Docs updated (README / QUICKSTART / docstrings) if behaviour changed.
- [ ] No secrets, tokens, real traces or personal data in code, tests or fixtures.
- [ ] Commits signed off (`git commit -s`) and messages follow Conventional
      Commits (`feat:`, `fix:`, `docs:`, `chore:`, `test:`, `refactor:`).

## Pull request flow

1. Fork, branch from `main` (`feat/<topic>` or `fix/<topic>`).
2. Open the PR using the template. Mark it **Draft** if it isn't ready; CI does
   not run on drafts.
3. **CI on PRs from forks runs only after a maintainer approves it.** This
   protects the project's secrets and runners; first-time contributors should
   expect to wait for that approval. Pushing new commits needs a fresh approval.
4. A maintainer reviews. Please respond to feedback with new commits; we squash
   on merge.
5. All required checks (`CI passed`, `Secret scan`, `CodeQL`) must be green.

## Project invariants (please don't break these)

- **Replay never hits live external tools.** Tools are always mocked in replay;
  this is a safety and correctness invariant.
- **Framework-agnostic by default.** Core code must not couple to one provider
  or framework; those belong in adapters.
- **Redaction first.** Anything that records data must honour the `redact=` hook.
- **Backwards compatibility.** Public SDK names (see `agentreplay/__init__.py`)
  follow semver; breaking changes need a maintainer's sign-off.

## Style

- Python: type hints on public functions, small focused modules, docstrings that
  explain *why*. Keep the SDK's runtime dependencies minimal.
- TypeScript: strict mode; follow the existing ESLint config. Read
  `web/AGENTS.md` first, this Next.js version has breaking changes.
- Comments explain intent and constraints, not what the next line does.

## Releasing (maintainers)

Tag `vX.Y.Z` on `main` after CI is green and the changelog is updated.


## Local quality checks

Install the repository's development tools and enable the hooks once:

```bash
pip install -e ".[dev]"
pip install "./ingest[dev]"
pre-commit install
```

Pre-commit runs Ruff on Python files and Prettier on files under `web/` when
those files are staged. To run the same hooks across the current changes:

```bash
pre-commit run --all-files
```

The CI quality workflow also runs basedpyright against the committed baseline
and checks that changed Python lines are covered by tests. When existing type
errors are fixed, regenerate the relevant baseline deliberately and include
that update in the pull request.
