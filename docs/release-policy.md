# TransFolio Release Policy

Maintainers use this guide to choose a version, verify the release commit, publish it, and recover from a failed release. Development changes follow the [contributing guide](../CONTRIBUTING.md).

## Version Numbers

Use three numeric components with no leading zeroes. Select the largest bump required by the changes since the last published stable release. Stable bump rules follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html) with the project convention for `0.x` below.

| Bump | When to use it | Example |
| --- | --- | --- |
| Patch | Backward-compatible fixes, including compatible security and packaging fixes | `0.1.0` → `0.1.1` |
| Minor | Backward-compatible features or public deprecations. During `0.x`, also use a minor bump for an explicitly approved breaking change. | `0.1.1` → `0.2.0` |
| Major | Declare the first stable compatibility baseline at `1.0.0`. Starting at `1.0.0`, bump the major version for an incompatible public change. | `1.0.0` → `2.0.0` |

Treat documented CLI commands, flags, JSON and exit codes, MCP tools and schemas, Vault formats, and installation and upgrade behavior as public compatibility surfaces. Follow [AGENTS.md](../AGENTS.md) for changes requiring prior confirmation. Document affected users and the migration or recovery path for every approved break, including during `0.x`. Increment the CLI contract or Vault schema version only when the corresponding contract changes and the change has been approved.

### Three Decoupled Version Layers

These versions describe separate compatibility surfaces and must not be bumped together automatically:

1. **Package version** (`X.Y.Z` or `X.Y.Z{a|b|rc}N`): bump only in a dedicated `chore(release): prepare <version>` commit. Regular feature and fix PRs do not bump the package version.
2. **CLI `CONTRACT_VERSION`**: bump only for an approved CLI envelope contract change.
3. **Vault `vault_format_version`**: bump only for an approved Vault storage layout or schema change.

## Release Stages and Tags

Use canonical [PEP 440](https://packaging.python.org/en/latest/specifications/version-specifiers/#pre-releases) spelling for package versions and for the version portion of tags.

| Stage | Package version | Public Git tag | Entry criteria |
| --- | --- | --- | --- |
| Alpha | `0.3.0a1` | `preview/v0.3.0a1` | Core scenarios are testable. Explain incomplete features and known limitations. |
| Beta | `0.3.0b1` | `preview/v0.3.0b1` | Planned features are complete. Stabilize the public interfaces and test installation, upgrades and affected workflows. |
| Release candidate (RC) | `0.3.0rc1` | `preview/v0.3.0rc1` | Scope is frozen. Only release blockers, verification fixes and release documentation enter the candidate. |
| Stable | `0.3.0` | `v0.3.0` | Release gates pass on the final commit, the maintainer signs off, and the public notes are ready. |

### Monotonic Prerelease Increment Rules

Prerelease stage order is forward-only: `aN` → `bN` → `rcN` → stable, with `N >= 1` and no leading zeroes. Skipping earlier stages, such as starting at `rc1`, is allowed; moving backward is prohibited. For the same target version, increment the number monotonically across milestones or replacement candidates: `preview/v0.1.0rc1` → `preview/v0.1.0rc2` → `preview/v0.1.0rc3` → `v0.1.0`. Never delete, overwrite, or reuse a pushed tag. Starting a new target version resets stage numbering to `1`, for example `preview/v0.2.0rc1` after `v0.1.0`.

Minor and major releases require at least one verified RC. A narrowly scoped compatible patch may go directly to stable with the full release checks. The first stable trajectory is `preview/v0.1.0rc1` → `preview/v0.1.0rc2` → `preview/v0.1.0rc3` → `v0.1.0`, followed by `0.1.0` → `0.1.1` or `0.2.0`, and later `1.0.0` → `2.0.0` for an incompatible public change.

Previews are distributed as Actions artifacts or as GitHub prereleases for opt-in testing. The Release workflow matches pushes of `v*` tags and sends them through the PyPI publishing path. Reserve that prefix for stable tags. The `preview/v…` namespace leaves preview distribution to the maintainer, and PyPI serves stable packages. `scripts/check_release_metadata.py --tag` enforces this binding (rejecting bare `v*` tags for prereleases and `preview/v*` tags for stable versions) so an accidental bare `v*` prerelease tag push fails in `verify-and-build` before `publish-pypi` can run.

## Prepare and Verify a Build

1. Create `release/<X.Y.Z>` from upstream `main`, or use the [hotfix base](#hotfixes) for a stable-only patch. Review the release scope and select the target version before changing metadata.
2. Set the same version in each of these fields.

   - `project.version` in `pyproject.toml`
   - `__version__` in `src/knowledge_wiki/__init__.py`
   - `version` and `packages[0].version` in `server.json`
   - `version` in both `.codex-plugin/plugin.json` and `.claude-plugin/plugin.json`
   - `plugins[0].version` for `transfolio` in `.claude-plugin/marketplace.json`

3. Prepare notes with the user-facing changes, known issues, and any installation, migration or recovery steps. For a stable release, move the entries shipping from `[Unreleased]` into `## [X.Y.Z] - YYYY-MM-DD` in [CHANGELOG.md](../CHANGELOG.md) and retain the `[Unreleased]` heading. Check any existing heading for the target so the release has a single entry.
4. Run the checks below from the repository root. The benchmark must report `fixture_integrity_ok: true` and `overall_pass: true`.

   ```bash
   python3 scripts/check_release_metadata.py
   bash -n install.sh
   PYTHONPATH=src python3 -m unittest discover -s tests -q
   PYTHONPATH=src python3 benchmarks/v1/evaluate.py --mode reference
   ```

5. In GitHub Actions, manually run **Release** on the branch containing the exact commit to test. Record the run ID and commit SHA. Wait for the `verify-and-build` job to pass. It checks release metadata, runs the unit suite, builds the wheel and sdist, runs `twine check`, and smoke-tests a fresh wheel install. The unit suite runs the Benchmark v1 reference gate once through `TestBenchmarkV1`. The smoke test exercises `folio --help`, a synthetic demo Vault, topics, and MCP client config generation. Download the `dist` artifact from that run. A manual run builds and verifies the packages without publishing them. When source installation or bundled Skills change, also smoke-test the source installation and Skills in an isolated environment. Test migrations or updates against a copy of a representative Vault.

## Share a Preview

Share the successful manual Release run and its `dist` artifact for internal testing. For a public preview, attach the verified wheel and sdist to a GitHub prerelease. Work from the candidate checkout with `origin` pointing to the upstream repository. Fetch tags, check the chosen version is unused, and set the version, manual run ID and notes path below.

```bash
version=0.3.0rc1
run_id=123456789
notes=preview-notes.md
repo=torchuan-lab/transfolio
tag="preview/v${version}"
tested_commit=$(gh run view "$run_id" --repo "$repo" --json workflowName,event,conclusion,headSha \
  --jq 'select(.workflowName == "Release" and .event == "workflow_dispatch" and .conclusion == "success") | .headSha') &&
  test -n "$tested_commit" &&
  test "$(git rev-parse HEAD)" = "$tested_commit" &&
  python3 scripts/check_release_metadata.py --tag "$tag" &&
  artifacts=$(mktemp -d) &&
  gh run download "$run_id" --repo "$repo" --name dist --dir "$artifacts" &&
  test -f "$artifacts"/transfolio-"$version"-*.whl &&
  test -f "$artifacts/transfolio-$version.tar.gz" &&
  test -f "$notes" &&
  git tag -a "$tag" "$tested_commit" -m "Preview $version" &&
  git push origin "refs/tags/$tag" &&
  gh release create "$tag" "$artifacts"/*.whl "$artifacts"/*.tar.gz \
    --repo "$repo" --prerelease --latest=false --verify-tag --notes-file "$notes"
```

The metadata check enforces `preview/v$version` for prereleases and `v$version` for stable tags. Verify the GitHub release shows **Pre-release**, resolves to the tested commit, and has both distributions. Include the version and installation steps in the notes. Testers install the downloaded wheel in a fresh virtual environment with a command such as `python -m pip install ./transfolio-0.3.0rc1-py3-none-any.whl` and use a test Vault. Record the exact tested RC SHA and the results even when the candidate is shared internally.

## Publish a Stable Release

1. Set the final version on the release branch. Open a release PR into `main` titled `chore(release): prepare X.Y.Z`. If a release has an RC, compare its tree against the final PR head and again against the merged commit. On each checked-out commit use `git diff "$rc_commit" HEAD`, where `rc_commit` is the verified RC SHA. The only differences should be final version values and release notes. If a code or configuration change entered since the verified RC, cut and verify a new RC before promoting it. The [hotfix procedure](#hotfixes) uses the reviewed stable-based branch for publication.
2. Verify the exact merged publication commit with a manual Release run. For releases from `main`, also wait for CI on that commit. Ensure the checkout is clean, the version is unused locally, on GitHub and on PyPI, and the `pypi` Trusted Publishing environment is ready. Set `tested_commit` to the verified commit SHA and run the commands below from its checkout with `origin` pointing upstream.

   ```bash
   version=0.3.0
   tag="v${version}"
   test "$(git rev-parse HEAD)" = "$tested_commit" &&
     python3 scripts/check_release_metadata.py --tag "$tag" &&
     git tag -a "$tag" "$tested_commit" -m "Release $version" &&
     git push origin "refs/tags/$tag"
   ```

3. Follow the Release run for the tag. It verifies and builds, uploads to PyPI using Trusted Publishing, then creates the GitHub Release and attaches the wheel and sdist. Review the generated notes and update them from the changelog. Confirm the tag commit, the published version and distributions on both services, and install the pinned package in a clean environment with `python -m pip install "transfolio==$version"`. Check `folio --help` and the workflows affected by the release before announcing it.
4. If publishing to the MCP Registry, validate and publish the stable manifest from the tagged checkout separately after checking the matching PyPI package is available.

## Hotfixes

When all changes on `main` belong in the next release, land the fix through the normal PR flow and release from `main`. If an urgent compatible patch must exclude pending changes, create `release/<X.Y.Z>` at the latest published stable tag. Branch `hotfix/<short-slug>` from that branch and review the code fix in a PR to the release branch.

Prepare the version and changelog in a separate reviewed PR to the same release branch. The CI workflow targets `main`, so run the local gates and manual Release build on the final stable-based commit before tagging. Previews for a later release may continue. Finish the hotfix before publishing a later stable release and forward-port the fix and its changelog entry to `main` through a PR. Preserve the version planned on `main` during the forward-port and reverify its RC with the fix included.

## Recover from a Failed Release

- If a workflow or infrastructure step fails, determine which distributions or release entries already exist. Retry the failed step on the same commit if it can safely use the original verified artifacts. For a GitHub-only failure, such as an interrupted preview upload or a stable release whose PyPI upload succeeded, use the existing tag and complete the GitHub release or draft with the original artifacts. For a partial PyPI upload, confirm the published digests match before completing the missing uploads. If the files differ or the original artifacts are unavailable, use a new version.
- If a tag or artifact is wrong, preserve the public tag and stop distribution of the faulty build. Identify the replacement in the GitHub notes. Cut a new prerelease number for a faulty preview or the next applicable stable version for a faulty final release. For an unusable or unsafe package, record the reason and [yank the affected PyPI release](https://docs.pypi.org/project-management/yanking/) when warranted. Publish an advisory or correction with the affected versions and the fixed version or recovery steps.
- Treat a pushed release tag, its commit, and its published distribution files as immutable. Correct explanatory release notes in place.
