# Releasing `agentreplay-sdk`

Releases are cut by pushing a tag. `.github/workflows/release.yml` does everything else, and
nothing is uploaded from a laptop. Background: issue #138 (supply-chain hardening).

## What a release produces

| Artifact | Where | Verifiable with |
|---|---|---|
| sdist + wheel | PyPI and the GitHub Release | `SHA256SUMS`, rebuild from the tag |
| SLSA build provenance (Sigstore-signed) | GitHub attestations + `*.provenance.sigstore.json` | `gh attestation verify` |
| CycloneDX SBOM + its attestation | GitHub Release (`*.cdx.json`, `*.sbom.sigstore.json`) | `gh attestation verify --predicate-type https://cyclonedx.org/bom` |
| PEP 740 attestations | PyPI (uploaded by trusted publishing) | PyPI project page / `pypi-attestations` |

No PyPI token exists: PyPI trusts this workflow's OIDC identity.

## One-time setup (repo owner)

1. **PyPI trusted publisher.** pypi.org -> Your projects -> Publishing -> add a *pending*
   publisher for `agentreplay-sdk`: owner `ritankarsaha`, repository `AgentReplay`,
   workflow `release.yml`, environment `release`.
2. **`release` environment.** Settings -> Environments -> `release`: add yourself as a required
   reviewer, restrict deployment to tags matching `v*`. *Create it before the first tag*: GitHub
   auto-creates an unprotected environment the first time a workflow names it.
3. Protect `v*` tags against deletion and force-update (Settings -> Rules).

## Cutting a release

1. On a branch, bump `agentreplay/version.py` (the single source; `pyproject.toml` reads it) and
   move the `[Unreleased]` changelog entries under a new `## [X.Y.Z] - YYYY-MM-DD` heading.
2. Merge to `main` after CI is green.
3. Tag that commit and push the tag:
   ```bash
   git switch main && git pull
   git tag -s vX.Y.Z -m "vX.Y.Z"      # or -a if you don't sign
   git push origin vX.Y.Z
   ```
4. Approve the `publish-pypi` job when it waits on the `release` environment.

The workflow refuses to continue unless the tag is `vX.Y.Z[aN|bN|rcN]`, equals
`__version__`, has a changelog section (pre-releases may use `[Unreleased]`), is an ancestor of
`origin/main`, and the built filenames carry the same version.

**Dry run:** Actions -> Release -> *Run workflow* on any branch. It builds, generates the SBOM and
attests, but never publishes. Do this after changing the workflow or `release/requirements.txt`.

## Verifying a release (anyone)

```bash
pip download agentreplay-sdk==X.Y.Z --no-deps -d dl && cd dl
gh attestation verify agentreplay_sdk-X.Y.Z-py3-none-any.whl --repo ritankarsaha/AgentReplay
gh attestation verify agentreplay_sdk-X.Y.Z-py3-none-any.whl --repo ritankarsaha/AgentReplay \
  --predicate-type https://cyclonedx.org/bom
```

Reproduce the build (timestamps are fixed from the commit, so hashes should match; a mismatch
is worth investigating, though a different Python patch release or OS can legitimately differ):

```bash
git checkout vX.Y.Z
python3.12 -m venv /tmp/rb && /tmp/rb/bin/python -m pip install --require-hashes --no-deps \
  --only-binary=:all: -r release/requirements.txt
SOURCE_DATE_EPOCH=$(git log -1 --format=%ct) /tmp/rb/bin/python -m build --no-isolation --outdir out .
(cd out && sha256sum -c ../SHA256SUMS)     # SHA256SUMS from the GitHub Release
```

## Updating the build toolchain

`release/requirements.txt` is hash-locked and installed with `--require-hashes`; Dependabot
proposes bumps. To regenerate by hand:

```bash
uv pip compile --python-version 3.12 --generate-hashes release/requirements.in -o release/requirements.txt
```

`hatchling` is pinned in `pyproject.toml` `[build-system]` and in `release/requirements.in`; the
workflow fails if the two disagree. Raise it only with `requires-python` (1.27.0 is the newest
that supports Python 3.9).

## When something fails

- **Before `publish-pypi`:** nothing is public. Fix, delete the tag (`git push --delete origin vX.Y.Z`),
  retag.
- **`publish-pypi` succeeded, `github-release` failed:** re-run the failed job. PyPI versions are
  immutable, so never retag a published version.
- **A bad version reached PyPI:** yank it on PyPI and release `X.Y.(Z+1)`.
