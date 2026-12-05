"""release/*.sh gate which tags may publish; a bug here ships the wrong thing to PyPI.

The scripts are exercised for real (bash subprocess) against throwaway repo layouts.
"""
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
VERIFY = ROOT / "release" / "verify_release.sh"
SECTION = ROOT / "release" / "changelog_section.sh"

pytestmark = pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("bash") is None, reason="needs bash"
)

CHANGELOG = """# Changelog

## [Unreleased]

### Added
- upcoming thing

## [0.2.0] - 2026-01-01

### Fixed
- two-oh fix

## [0.1.0] - 2025-12-01

### Added
- first thing
"""


def _repo(tmp_path: Path, version: str, changelog: str = CHANGELOG) -> Path:
    (tmp_path / "agentreplay").mkdir()
    (tmp_path / "agentreplay" / "version.py").write_text(f'__version__ = "{version}"\n')
    (tmp_path / "CHANGELOG.md").write_text(changelog)
    return tmp_path


def _run(script: Path, *args: str):
    return subprocess.run(["bash", str(script), *args], capture_output=True, text=True)


def test_final_release_ok(tmp_path):
    r = _run(VERIFY, "v0.2.0", str(_repo(tmp_path, "0.2.0")))
    assert r.returncode == 0, r.stderr
    assert "version=0.2.0" in r.stdout and "prerelease=false" in r.stdout


@pytest.mark.parametrize(
    "tag", ["0.2.0", "v0.2", "v0.2.0.1", "v0.2.0-rc1", "v0.2.0.dev1", "V0.2.0", "v0.2.0rc", "vlatest", ""]
)
def test_malformed_tags_rejected(tmp_path, tag):
    r = _run(VERIFY, tag, str(_repo(tmp_path, "0.2.0")))
    assert r.returncode != 0


def test_tag_must_match_package_version(tmp_path):
    r = _run(VERIFY, "v0.2.0", str(_repo(tmp_path, "0.1.0")))
    assert r.returncode != 0
    assert "version.py" in r.stderr


def test_final_release_requires_its_own_changelog_section(tmp_path):
    repo = _repo(tmp_path, "0.3.0")  # CHANGELOG has no [0.3.0]
    r = _run(VERIFY, "v0.3.0", str(repo))
    assert r.returncode != 0
    assert "CHANGELOG" in r.stderr


def test_changelog_heading_match_is_literal_not_regex(tmp_path):
    # "0.1.0" must not be satisfied by a heading like "[0x1x0]" (unescaped dots).
    repo = _repo(tmp_path, "0.1.0", "# Changelog\n\n## [0x1x0]\n- bogus\n")
    assert _run(VERIFY, "v0.1.0", str(repo)).returncode != 0


def test_prerelease_may_fall_back_to_unreleased(tmp_path):
    r = _run(VERIFY, "v0.3.0rc1", str(_repo(tmp_path, "0.3.0rc1")))
    assert r.returncode == 0, r.stderr
    assert "prerelease=true" in r.stdout


def test_missing_version_file_fails(tmp_path):
    (tmp_path / "CHANGELOG.md").write_text(CHANGELOG)
    assert _run(VERIFY, "v0.2.0", str(tmp_path)).returncode != 0


def test_section_extracts_only_that_version(tmp_path):
    (tmp_path / "CHANGELOG.md").write_text(CHANGELOG)
    r = _run(SECTION, "0.2.0", str(tmp_path / "CHANGELOG.md"))
    assert r.returncode == 0
    assert "two-oh fix" in r.stdout
    assert "first thing" not in r.stdout and "upcoming thing" not in r.stdout


def test_section_prefix_versions_do_not_collide(tmp_path):
    (tmp_path / "CHANGELOG.md").write_text("## [0.1.0] - x\n- ten\n\n## [0.1] - y\n- one\n")
    r = _run(SECTION, "0.1", str(tmp_path / "CHANGELOG.md"))
    assert r.returncode == 0 and "one" in r.stdout and "ten" not in r.stdout


def test_section_prerelease_falls_back_to_unreleased(tmp_path):
    (tmp_path / "CHANGELOG.md").write_text(CHANGELOG)
    r = _run(SECTION, "0.3.0rc1", str(tmp_path / "CHANGELOG.md"))
    assert r.returncode == 0 and "upcoming thing" in r.stdout


def test_section_final_release_does_not_fall_back(tmp_path):
    (tmp_path / "CHANGELOG.md").write_text(CHANGELOG)
    assert _run(SECTION, "0.3.0", str(tmp_path / "CHANGELOG.md")).returncode != 0


def test_section_empty_body_fails(tmp_path):
    (tmp_path / "CHANGELOG.md").write_text("## [0.4.0] - z\n\n## [0.3.0]\n- x\n")
    assert _run(SECTION, "0.4.0", str(tmp_path / "CHANGELOG.md")).returncode != 0


def test_real_repo_version_is_parseable():
    """The version the real tree reports is what verify_release.sh would compare against."""
    r = subprocess.run(
        ["bash", "-c", f"sed -nE 's/^__version__ *= *\"([^\"]+)\".*/\\1/p' {ROOT}/agentreplay/version.py"],
        capture_output=True,
        text=True,
    )
    assert r.stdout.strip()


def test_build_version_has_a_single_source():
    """pyproject must read the version from version.py. A static `version =` there once let a
    v0.1.0rc1 tag build a 0.1.0 wheel (caught by rehearsal, before any upload)."""
    text = (ROOT / "pyproject.toml").read_text()
    project = text.split("[project]", 1)[1].split("\n[", 1)[0]
    assert 'dynamic = ["version"]' in project
    assert not any(line.startswith("version") for line in project.splitlines())
    assert 'path = "agentreplay/version.py"' in text
