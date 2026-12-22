# AgentReplay Regression Gate (`ritankarsaha/AgentReplay@v1`)

A composite GitHub Action that fetches every `active` AgentReplay regression case for your project, runs each one `--trials` times against **this checkout's own agent code** (Mode B — live LLM calls, tool calls mocked from the original recorded failure), and fails the check if any case falls below its priority's pass-rate threshold (P0 blocks below 3/3, P1 below 2/3 by default — see `agentreplay.regression.gate.DEFAULT_THRESHOLDS`).

## Quickstart (copy-paste workflow)

```yaml
# .github/workflows/agentreplay.yml
name: AgentReplay regression gate
on: pull_request

permissions:
  contents: read
  pull-requests: write # lets the action post the sticky PR comment

jobs:
  gate:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: ritankarsaha/AgentReplay@v1
        with:
          api-key: ${{ secrets.AGENTREPLAY_API_KEY }}
```

## Permissions (least privilege)

| Permission | Level | Why it is needed |
| --- | --- | --- |
| `contents` | `read` | Check out the PR head commit and run the agent code |
| `pull-requests` | `write` | Post/update the sticky PR comment with the per-case verdict table (omit if `post-comment: "false"`) |

## Fork PRs (safe pattern)

On `pull_request` events from forks, GitHub intentionally withholds repository secrets (`secrets.AGENTREPLAY_API_KEY` is empty) and provides a read-only `GITHUB_TOKEN`.

- **Default behavior:** When `api-key` is empty, `ritankarsaha/AgentReplay@v1` skips the gate cleanly (`verdict: skipped`, exit code `0`) and posts a notice in the job summary instead of failing the PR.
- **Maintainer-approved pattern:** Never use `pull_request_target` with untrusted PR code without an approval gate. If you want fork PRs to run the gate after maintainer review, configure GitHub's **"Require approval for all outside collaborators"** setting (Settings → Actions → General) or gate a `workflow_run` / environment deployment on maintainer approval.

## Check-run summary & trace links

`agentreplay ci gate` writes a Markdown report (`agentreplay-gate-report.md`) containing:
- Overall verdict (`pass`, `warn`, `fail`, or `insufficient_evidence`)
- Per-case table with priority, pass/trial counts, threshold, and links to recorded traces

The action automatically appends this report to `$GITHUB_STEP_SUMMARY` (the GitHub Actions check-run summary) and posts it as a sticky PR comment unless `post-comment: "false"`.

## Registering & promoting cases

Register cases first (via the API):

```bash
curl -X POST "$AGENTREPLAY_ENDPOINT/v1/regression-cases" \
  -H "Authorization: Bearer $AGENTREPLAY_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"run_id": "<run_id>", "entrypoint": "myagent.main:run", "priority": "P0"}'
```

A freshly-registered case starts `proposed`, not `active` — it won't gate CI until explicitly promoted:

```bash
curl -X PATCH "$AGENTREPLAY_ENDPOINT/v1/regression-cases/<case_id>" \
  -H "Authorization: Bearer $AGENTREPLAY_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"status": "active"}'
```

## Outputs

- `verdict` — `pass` / `warn` / `fail` / `insufficient_evidence` / `skipped`
- `report-path` — path to the rendered Markdown report (also written to `$GITHUB_STEP_SUMMARY`, and posted as a sticky PR comment unless `post-comment: "false"`)

## Exit codes

`agentreplay ci gate` exits `0` for `pass`/`warn`/`insufficient_evidence` — visible, non-blocking — and `1` for `fail`, which fails the check and blocks the PR.
