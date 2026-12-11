# Contributing to the docs

The docs are Markdown in `docs/`, built with [MkDocs Material](https://squidfunk.github.io/mkdocs-material/). The general contribution rules
(DCO sign-off, conventional commits) are in
[CONTRIBUTING.md](https://github.com/ritankarsaha/AgentReplay/blob/main/CONTRIBUTING.md).

## Build and preview locally

From the repository root:

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]" "./ingest[dev]" -r docs/requirements.txt
mkdocs serve          # http://127.0.0.1:8000, rebuilds on save
```

The CLI and HTTP API references are **generated** from the argparse parser and the ingest app's OpenAPI schema (`docs/scripts/gen_reference.py`), and
the SDK reference from docstrings. To change them, change the source, not the generated page.

## Code samples must run

Every Python sample is a real file that CI executes, so samples cannot rot:

1. Put the sample in `docs/samples/<name>.py`. It must run offline: no API keys, no network. Keep `assert`s in it so it fails loudly when behaviour changes.
2. Embed it in a page:

````markdown
```python
;--8<-- "samples/<name>.py"
```
````

3. Run the checks:

```bash
python docs/scripts/check_samples.py
mkdocs build --strict
```

`check_samples.py` also fails on a hand-written ```` ```python ```` block and on any `agentreplay ...` command or `--flag` in a `bash` block that does not exist in the CLI.
A snippet that truly cannot run (it needs a real key) goes under a `<!-- sample: skip: <reason> -->` comment, and reviewers will ask why.

## Links

`mkdocs build --strict` fails on a broken internal link. CI also checks external links. Link to repository files with a full
`https://github.com/ritankarsaha/AgentReplay/blob/main/...` URL: relative links to files outside `docs/` break on the published site.

## Versions

The `main` branch publishes the **dev** docs. Each `vX.Y.Z` release tag publishes a versioned copy, and the `latest` alias moves to it.
