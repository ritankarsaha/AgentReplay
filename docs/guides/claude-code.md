# Claude Code

If you use Claude Code to build your project, every prompt and tool call can be recorded as a run too, so you can
inspect it and classify failures. Claude Code is a separate process, so this uses its **hooks** rather than SDK patching.

```bash
export AGENTREPLAY_API_KEY=ar_...
agentreplay claude-code install          # adds hooks to .claude/settings.local.json
```

Restart Claude Code after installing. To backfill an old session from its transcript:

```bash
agentreplay claude-code import ~/.claude/projects/<project>/<session>.jsonl
```

To remove the hooks again, run `agentreplay claude-code uninstall`.

## Privacy

- Secrets (API keys, tokens, private keys) are scrubbed from tool output **before** it leaves your machine.
- Set `AGENTREPLAY_CC_RECORD_PROMPTS=0` to drop prompt text entirely.
- The scrubbing is pattern matching, not a guarantee. Review it before pointing it at sensitive repositories.

## Limits

These runs are an audit trail, not strictly replayable: Claude Code's own model requests aren't exposed.
