# SDK API reference

Generated from the docstrings in `agentreplay/`. The names below are the public API (`agentreplay.__all__`) and
follow semantic versioning; breaking changes need a maintainer's sign-off.

## Setup and lifecycle

::: agentreplay.init
::: agentreplay.shutdown
::: agentreplay.flush
::: agentreplay.is_initialized
::: agentreplay.get_config
::: agentreplay.get_run_id
::: agentreplay.get_recorded_spans
::: agentreplay.Config

## Recording

::: agentreplay.tool.tool
::: agentreplay.checkpoint.checkpoint
::: agentreplay.Span

## Failures

::: agentreplay.fail.fail
::: agentreplay.fail.track

## Redaction

::: agentreplay.redact_fields
::: agentreplay.redact_pii
::: agentreplay.create_redactor
::: agentreplay.scan_payload
::: agentreplay.scan_trace
::: agentreplay.CustomRule
::: agentreplay.Finding
::: agentreplay.Redactor
::: agentreplay.RunTokenizer
::: agentreplay.Detector

## Governance hooks

::: agentreplay.set_tool_guard
::: agentreplay.get_tool_guard
::: agentreplay.GuardDecision

## Exceptions

::: agentreplay.AgentReplayError
::: agentreplay.ConfigurationError
::: agentreplay.ScopeViolation

## Replay

::: agentreplay.replay.replay_mode
