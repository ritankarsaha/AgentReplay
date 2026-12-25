# LangChain and LangGraph

## LangChain

Every `BaseTool` run is recorded automatically as a `tool` span that replay can mock. You do not need to decorate
LangChain tools. If you also add `@agentreplay.tool` to one, you get two spans, so pick one.

```bash
pip install "agentreplay[langchain]"
```

An offline example with a deterministic fake model:

```python
--8<-- "examples/langchain_offline.py"
```

## LangGraph

Tool runs are recorded as above. To also get a `node` span for each graph node, pass the callback handler:

```bash
pip install "agentreplay[langgraph]"
```

--8<-- "samples/langgraph_nodes.py"

In the dashboard, node spans form the timeline and any LLM or tool calls made inside a node nest under it.
