"""Generate the CLI and HTTP API reference pages at docs build time.

Run by the ``mkdocs-gen-files`` plugin (see ``mkdocs.yml``). Both pages are built from
source, so they cannot drift from the code:

* ``reference/cli.md``      <- the ``agentreplay`` argparse parser
* ``reference/http-api.md`` <- the ingest FastAPI app's OpenAPI schema
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Any, Dict, List

import mkdocs_gen_files

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "ingest"))  # `import app` is the ingest package

# Fixed width so the generated help text is identical on every machine.
os.environ["COLUMNS"] = "88"


# --------------------------------------------------------------------------- CLI
def _subparsers(parser: argparse.ArgumentParser) -> Dict[str, argparse.ArgumentParser]:
    for action in parser._actions:  # noqa: SLF001 - argparse has no public accessor
        if isinstance(action, argparse._SubParsersAction):  # noqa: SLF001
            return dict(action.choices)
    return {}


def _cli_sections(parser: argparse.ArgumentParser, name: str, depth: int, out: List[str]) -> None:
    out.append(f"{'#' * depth} `{name}`\n")
    out.append("```text\n" + parser.format_help().rstrip() + "\n```\n")
    for sub_name, sub in _subparsers(parser).items():
        _cli_sections(sub, f"{name} {sub_name}", min(depth + 1, 4), out)


def build_cli_page() -> str:
    from agentreplay.cli import _build_parser

    out = [
        "# CLI reference\n",
        "!!! note\n    This page is generated from the `agentreplay` command's own `--help` "
        "output, so it always matches the installed version.\n",
        "Commands that talk to the ingest API read `AGENTREPLAY_API_KEY` and "
        "`AGENTREPLAY_ENDPOINT` unless you pass `--api-key` / `--endpoint`.\n",
    ]
    _cli_sections(_build_parser(), "agentreplay", 2, out)
    return "\n".join(out)


# ----------------------------------------------------------------------- HTTP API
def _resolve(spec: Dict[str, Any], ref: str) -> Dict[str, Any]:
    node: Any = spec
    for part in ref.lstrip("#/").split("/"):
        node = node[part]
    return node


def _type_of(schema: Dict[str, Any]) -> str:
    if not schema:
        return "any"
    if "$ref" in schema:
        name = schema["$ref"].rsplit("/", 1)[-1]
        return f"[{name}](#schema-{name.lower()})"
    if "anyOf" in schema or "oneOf" in schema:
        parts = [_type_of(s) for s in schema.get("anyOf", schema.get("oneOf", []))]
        return " \\| ".join(dict.fromkeys(parts))
    if schema.get("type") == "array":
        return f"array of {_type_of(schema.get('items', {}))}"
    if "enum" in schema:
        return "enum: " + ", ".join(f"`{v}`" for v in schema["enum"])
    return str(schema.get("type", "object"))


def _clean(text: Any) -> str:
    return " ".join(str(text or "").split()).replace("|", "\\|")


def _fields_table(schema: Dict[str, Any]) -> List[str]:
    props = schema.get("properties", {})
    if not props:
        return []
    required = set(schema.get("required", []))
    rows = ["| Field | Type | Required | Description |", "|---|---|---|---|"]
    for name, prop in props.items():
        rows.append(
            f"| `{name}` | {_type_of(prop)} | {'yes' if name in required else 'no'} | "
            f"{_clean(prop.get('description') or prop.get('title'))} |"
        )
    return rows + [""]


def build_http_page() -> str:
    from app.main import create_app

    spec = create_app().openapi()
    out = [
        "# HTTP API reference\n",
        "!!! note\n    Generated from the ingest API's OpenAPI schema "
        f"(`{spec['info']['title']}` {spec['info']['version']}). To browse it live, run the API "
        "([self-hosting](../self-hosting.md)) and open `/docs`.\n",
        "## Authentication\n",
        "- **Project routes** (spans, runs, regression cases, ...) take the project's API key: "
        "`Authorization: Bearer $AGENTREPLAY_API_KEY`.",
        "- **Account and viewer routes** (`/v1/account/...`, public incident links) are called by the "
        "web viewer with a server-side service token and the signed-in user's `X-Viewer-Email`. "
        "They are not meant to be called from your own code.\n",
        "The default hosted API is `https://agentreplay-ingest.fly.dev`. "
        "Failed requests return `4xx`/`5xx` with a JSON `detail`; rate-limited requests return "
        "`429` with `Retry-After`.\n",
    ]

    by_tag: Dict[str, List[str]] = {}
    for path, methods in spec["paths"].items():
        for method, op in methods.items():
            if method not in {"get", "post", "put", "patch", "delete"}:
                continue
            tag = (op.get("tags") or ["other"])[0]
            lines = [f"### `{method.upper()} {path}`\n"]
            if op.get("summary"):
                lines.append(_clean(op["summary"]) + "\n")
            if op.get("description"):
                lines.append(op["description"].strip() + "\n")
            # Auth headers are described once in the Authentication section above.
            params = [
                p for p in op.get("parameters", [])
                if p["name"].lower() not in {"authorization", "x-viewer-email"}
            ]
            if params:
                lines += ["| Parameter | In | Type | Required | Description |", "|---|---|---|---|---|"]
                for p in params:
                    lines.append(
                        f"| `{p['name']}` | {p['in']} | {_type_of(p.get('schema', {}))} | "
                        f"{'yes' if p.get('required') else 'no'} | {_clean(p.get('description'))} |"
                    )
                lines.append("")
            body = op.get("requestBody", {}).get("content", {}).get("application/json", {}).get("schema")
            if body:
                lines.append(f"**Request body:** {_type_of(body)}\n")
            resp_lines = []
            for code, resp in op.get("responses", {}).items():
                if code == "422":
                    continue
                schema = resp.get("content", {}).get("application/json", {}).get("schema")
                resp_lines.append(
                    f"`{code}`" + (f" {_type_of(schema)}" if schema else f" {_clean(resp.get('description'))}")
                )
            if resp_lines:
                lines.append("**Responses:** " + "; ".join(resp_lines) + "\n")
            by_tag.setdefault(tag, []).extend(lines)

    for tag in sorted(by_tag):
        out.append(f"## {tag.replace('-', ' ').capitalize()}\n")
        out.extend(by_tag[tag])

    out.append("## Schemas\n")
    for name, schema in sorted(spec.get("components", {}).get("schemas", {}).items()):
        if name in {"HTTPValidationError", "ValidationError"}:
            continue
        out.append(f"### {name} {{#schema-{name.lower()}}}\n")
        if schema.get("description"):
            out.append(_clean(schema["description"]) + "\n")
        out.extend(_fields_table(schema))
    return "\n".join(out)


for rel, build in (("reference/cli.md", build_cli_page), ("reference/http-api.md", build_http_page)):
    with mkdocs_gen_files.open(rel, "w") as fh:
        fh.write(build())
    mkdocs_gen_files.set_edit_path(rel, "scripts/gen_reference.py")  # relative to docs/
