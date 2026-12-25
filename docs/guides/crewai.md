# CrewAI

Every tool an agent runs is recorded, and LLM calls are recorded through the provider SDK or LiteLLM. There is nothing
to add to your code except one ordering rule:

!!! warning "Call `init()` before you build the Crew"
    Tools are wrapped when the Crew is built, so `agentreplay.init()` has to run first.

Don't hand-decorate a tool that is already auto-wrapped, or you get two spans.

```bash
pip install "agentreplay[crewai]"
```

An offline example with a deterministic fake `BaseLLM`, needing no API key or network:

```python
--8<-- "examples/crewai_offline.py"
```

Run it from the repository root:

```bash
pip install -e ".[crewai]"
python examples/crewai_offline.py
```
