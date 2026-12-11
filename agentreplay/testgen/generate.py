
from __future__ import annotations

import ast
import os
import shutil
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Union

from ..replay.loader import fetch_run, load_run_from_file
from ..replay.runner import resolve_entrypoint
from ._fileio import warn_if_overwriting_different_content
from .fixture import FixtureData, build_fixture_data, render_fixture_module
from .test_template import render_test_module, slugify_run_id


@dataclass
class GeneratedTest:
    """What `generate_test()`/`generate_test_from_file()` produced."""

    run_id: str
    fixture_path: Path
    test_path: Path
    fixture: FixtureData
    assertion_spec: Optional[dict]


def _write_generated_modules(
    output_dir: Path, modules: tuple[tuple[str, str], ...]
) -> tuple[Path, ...]:
    paths = tuple(output_dir / filename for filename, _ in modules)
    for path, (_, source) in zip(paths, modules):
        ast.parse(source, filename=str(path))

    output_dir.mkdir(parents=True, exist_ok=True)
    for path, (_, source) in zip(paths, modules):
        warn_if_overwriting_different_content(path, source)

    with tempfile.TemporaryDirectory(prefix=".agentreplay-", dir=output_dir) as temp_dir:
        staging_dir = Path(temp_dir)
        staged_paths = tuple(
            staging_dir / f"generated_{index}.py" for index in range(len(paths))
        )
        backups = {}
        for index, (staged_path, path, (_, source)) in enumerate(
            zip(staged_paths, paths, modules)
        ):
            staged_path.write_text(source)
            if path.exists():
                backup_path = staging_dir / f"original_{index}.py"
                shutil.copy2(path, backup_path)
                backups[path] = backup_path
                os.chmod(staged_path, stat.S_IMODE(path.stat().st_mode))

        attempted = []
        try:
            for staged_path, path in zip(staged_paths, paths):
                attempted.append(path)
                os.replace(staged_path, path)
        except BaseException as write_error:
            try:
                for path in reversed(attempted):
                    backup_path = backups.get(path)
                    if backup_path is None:
                        path.unlink(missing_ok=True)
                    else:
                        os.replace(backup_path, path)
            except BaseException as restore_error:
                raise OSError(
                    f"Failed to restore generated files after write error "
                    f"({write_error}): {restore_error}"
                ) from restore_error
            raise

    return paths


def _write_generated_test(
    run_id: str, data: dict, entrypoint: str, output_dir: Union[str, Path]
) -> GeneratedTest:
    output_dir = Path(output_dir)
    slug = slugify_run_id(run_id)

    fixture = build_fixture_data(run_id, data.get("spans", []))
    assertion_spec = (data.get("diagnosis") or {}).get("assertion_spec")
    fixture_source = render_fixture_module(fixture)
    test_source = render_test_module(
        fixture_module=f"fixture_{slug}",
        entrypoint=entrypoint,
        run_id=run_id,
        assertion_spec=assertion_spec,
    )
    fixture_path, test_path = _write_generated_modules(
        Path(output_dir),
        (
            (f"fixture_{slug}.py", fixture_source),
            (f"test_{slug}.py", test_source),
        ),
    )

    return GeneratedTest(
        run_id=run_id,
        fixture_path=fixture_path,
        test_path=test_path,
        fixture=fixture,
        assertion_spec=assertion_spec,
    )


def generate_test(
    run_id: str,
    entrypoint: str,
    output_dir: Union[str, Path],
    *,
    endpoint: str,
    api_key: str,
    timeout: float = 30.0,
) -> GeneratedTest:
    """Fetch `run_id` from the ingest API; write its fixture + pytest file into `output_dir`.

    Validates `entrypoint` (raises `ValueError`, same contract as
    `resolve_entrypoint()`) before writing anything — fail fast on a typo'd
    spec rather than only discovering it when the generated test later
    runs. Raises `TraceFetchError` on a bad run_id/credentials/network
    failure. If `run_id` has a chunk 4.3 assertion spec, the generated test
    asserts on it (chunk 4.4); otherwise it falls back to chunk 4.2's
    placeholder `assert True`.
    """
    resolve_entrypoint(entrypoint)  # validate only; the rendered test resolves it again at run time

    data = fetch_run(run_id, endpoint=endpoint, api_key=api_key, timeout=timeout)
    return _write_generated_test(run_id, data, entrypoint, output_dir)


def generate_test_from_file(
    trace_file: Union[str, Path], entrypoint: str, output_dir: Union[str, Path]
) -> GeneratedTest:
    """Load a trace from a local JSON file; write its fixture + pytest file into `output_dir`.

    Offline equivalent of `generate_test()` — no `endpoint`/`api_key` needed
    at all. The file must include a `diagnosis` key (the same shape
    `GET /v1/runs/{run_id}` returns) for chunk 4.4's real assertions to
    render — a bare `{"spans": [...]}` file falls back to the chunk 4.2
    placeholder, same as an un-classified/un-spec'd run fetched live.
    """
    resolve_entrypoint(entrypoint)  # validate only; the rendered test resolves it again at run time

    data = load_run_from_file(trace_file)
    run_id = data.get("id") or str(trace_file)
    return _write_generated_test(run_id, data, entrypoint, output_dir)
