# Versioning Guide

PlanAlign Engine follows [Semantic Versioning 2.0.0](https://semver.org/):
**MAJOR.MINOR.PATCH**.

- **MAJOR** — incompatible API/config changes or major architectural changes
- **MINOR** — backwards-compatible features (e.g., a new epic)
- **PATCH** — backwards-compatible bug fixes

The single source of truth is `_version.py` (`__version__`, `__release_date__`,
`__release_name__`); the release script keeps `pyproject.toml`, the editable
package in `uv.lock`, and `dbt/dbt_project.yml` in sync with it. The dbt project ships as part of the
engine and has no independent release version. Its `config-version: 2` is dbt's
configuration format and must not be changed for an engine release. The CLI
reports the engine version via `planalign --version`.

## When to release

Release whenever simulation results change, not only for big features. Every run
records `planalign_version` in `run_metadata`, and Studio's run provenance records
the exact commit and whether the tree was dirty. Without regular releases, runs
months apart share one version even when their results differ.

## Cutting a release

Releases are automatic. `.github/workflows/release.yml` runs `scripts/release.py`
on every push to `main`.

### What is automatic

- After a merge that brings a `feat`, `fix` or `perf` commit (or any `type!:`
  commit), `release.py prepare` computes the next version (`type!:` bumps major,
  `feat` minor, `fix`/`perf` patch) and keeps one `chore(release): X.Y.Z` PR open
  on `release/next`. The PR is refreshed after each such merge, so it covers
  everything since the last tag.
- `prepare` writes the version, release date and release name to `_version.py`;
  the version to `pyproject.toml`, the editable entry in `uv.lock`,
  `dbt/dbt_project.yml` and the version cells of README's technology table; moves CHANGELOG's
  `## [Unreleased]` section under a dated version heading (or lists the merged
  commit subjects if that section is empty); and, on a minor or major bump,
  updates the supported-versions table in `SECURITY.md`. A patch release keeps
  the current release name; a minor or major release starts unnamed.
- Merging the release PR runs `release.py publish`, which tags the commit that set
  the version, pushes the tag, and publishes the GitHub release with that
  version's CHANGELOG section as its notes.

### What stays manual

- Use a conventional PR title (`feat`, `fix`, `perf`, `type!:` for breaking).
- For feat/fix PRs, add a user-facing line under `## [Unreleased]` in
  `CHANGELOG.md`.
- Review and merge the release PR. For a minor or major release, check
  `docs/overview.md` and the feature guides against what shipped first.
- To name a release, run `python3 scripts/release.py prepare --name "..."`
  locally and push to `release/next` just before merging the release PR. Any
  feat, fix or perf merge to `main` after that rebuilds `release/next` without
  the name, so it has to be done again.

Never edit version numbers by hand.

## History

See [CHANGELOG.md](../CHANGELOG.md) for history and
[_version.py](../_version.py) for the current version and release metadata.
