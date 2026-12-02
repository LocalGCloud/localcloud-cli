# Release LocalCloud CLI

This is the operator runbook for publishing a LocalCloud CLI release. The release workflow is manual-only. It does not build, publish, or depend on the LocalCloud Docker image being present on Docker Hub. The CLI always resolves the runtime image by the mutable `agentcloud/localcloud:latest` tag at run time (see `DEFAULT_IMAGE` in `src/localcloud_cli/config.py`), never a pinned digest, so users always get the newest qualified image without needing to update the CLI itself.

## Access required

You need admin access to:

- `LocalGCloud/localcloud-cli`
- `LocalGCloud/homebrew-tap`

No cross-repository token is required. Each manual workflow writes only to its own repository using that repository's `GITHUB_TOKEN`.

The telemetry release gate also needs these settings in `LocalGCloud/localcloud-cli`:

- secret `POSTHOG_PERSONAL_API_KEY`: a PostHog personal API key with only the
  `query:read` scope;
- variable `POSTHOG_PROJECT_ID`: the numeric ID of the PostHog project that
  owns the shared ingestion key (`DEFAULT_API_KEY` in
  `src/localcloud_cli/telemetry.py`). The server, the Console (through the
  server), and the website send to the same project with the same key. No
  repository stores the numeric ID; copy it from that project's settings in
  PostHog.

Until both are set, "Verify frozen telemetry reaches PostHog" skips and the
release continues without proving delivery.
Release checks send events under distinct IDs that start with `lcc_0000`. Add
`distinct_id` "does not match regex" `^lcc_0000` to the project's internal and
test user filters so these events stay out of product dashboards.

## 1. Publish the Docker runtime (independent of CLI releases)

Publishing and qualifying `agentcloud/localcloud:latest` is managed entirely
through the private LocalCloud repository, on its own schedule. It is not a
prerequisite for a CLI release: the CLI release workflow no longer inspects or
requires Docker Hub state, because the shipped CLI always pulls the runtime
image by the mutable `:latest` tag rather than a pinned digest.

```sh
VERSION=0.1.0
gh workflow enable docker-publish.yml --repo jhsenjaliya/localcloud
gh workflow run docker-publish.yml \
  --repo jhsenjaliya/localcloud \
  --ref "v${VERSION}"
```

Do not enable the workflow until its manual-only trigger is present on the
private repository's default branch. Let the run finish to completion (do not
cancel it) so `docker-publish.yml`'s own platform qualification gate promotes
`latest` atomically as a multi-arch (`linux/amd64` + `linux/arm64`) image.

You can independently confirm the public image's architecture coverage and
ownership label at any time:

```sh
docker buildx imagetools inspect agentcloud/localcloud:latest
test "$(docker image inspect \
  --format '{{ index .Config.Labels "com.localcloud.runtime-ownership" }}' \
  agentcloud/localcloud:latest)" = "data-volume-v1"
```

An older CLI can ignore new labels; a new CLI may attach to a compatible older
container but must not create or replace a managed runtime from an image
without the capability label. Because the CLI resolves `latest` at run time,
keep the published image itself backward compatible with CLI versions still in
the field.

## 2. Prepare the CLI source

In `LocalGCloud/localcloud-cli`:

1. Update `uv.lock` if package metadata or dependencies changed.
2. Regenerate `THIRD_PARTY_NOTICES` when locked dependencies changed.
3. Ensure your local branch is `main` and up to date with `origin/main`.
4. Sync the packaged configuration defaults from the LocalCloud release this CLI ships with, and
   commit the result. The runtime image strips the comments from its
   `/opt/localcloud/localcloud.defaults.yaml`, so sync from the documented source at the release
   commit, then check that the image's copy (read from a container the script creates but never
   starts) parses to the same data. The script fails if the document is not a valid
   `localcloud.yaml` base or a comment needs review before it is published:

   ```sh
   uv run python scripts/sync-gateway-defaults.py --from ../localcloud-go/pkg/config/localcloud.defaults.yaml
   uv run python scripts/sync-gateway-defaults.py --image agentcloud/localcloud:VERSION --check
   ```

   Update [Gateway settings](docs/configuration.md#gateway-settings) for any setting the diff adds,
   changes, or retires.
5. Complete the [Container Lifecycle Test Runbook](docs/lifecycle-testing.md) on an isolated data volume to qualify the current runtime image and CLI operations.
6. Run the Docker-marked contract tests against the runtime image this release defaults to.
   They need the image locally (they never pull), and they use their own throwaway volume and host
   ports 5960-5999:

   ```sh
   uv run --frozen --extra test python -m pytest -q -m docker \
     tests/integration/test_mcp_contract.py tests/integration/test_image_channel_lifecycle.py
   ```

   `test_mcp_contract.py` checks the gateway's MCP replies against the MCP schema, which clients
   such as Claude Code enforce. Set `LOCALCLOUD_IMAGE` to check another image.

Note: You do not need to manually edit `__version__` in `src/localcloud_cli/__init__.py`. Running `./scripts/release.sh --release VERSION` will automatically update the version in `src/localcloud_cli/__init__.py`, commit the change (`chore(release): bump version to VERSION`), and push it to `origin/main` before running tests and tagging.

A dirty working tree is listed with a warning and requires explicit `yes` confirmation; those local changes are not included in the published release.

To build and smoke-test a pre-extracted one-folder bundle for the current host
without publishing anything:

```sh
./scripts/release.sh --build-only
```

Running `./scripts/release.sh` without arguments is equivalent. This build is
native: Apple Silicon macOS produces a Darwin ARM64 executable, not Linux or
AMD64 artifacts.

## 3. Run the automated release

After the prepared CLI source is committed and pushed:

```sh
VERSION=0.1.0
./scripts/release.sh --release "$VERSION"
```

To replace an existing, uncompleted release attempt with the prepared `main` commit:

```sh
VERSION=0.1.0
./scripts/release.sh -f --release "$VERSION"
```

> [!WARNING]
> **Published releases are immutable.** Never use `-f` to release new code under an already-published version tag.
> Replacing GitHub release assets changes their SHA-256 checksums, which causes `brew install` to fail with a checksum mismatch for all Homebrew users who have cached the tap or downloads.
> Always bump `__version__` in `src/localcloud_cli/__init__.py` to the next patch version (e.g. `0.1.4`) for new code or fixes.

Force mode retargets conflicting local and `origin` tags to the prepared release
commit. It also repairs a matching lightweight tag as an annotated tag before
dispatching the workflow. The remote update uses a force-with-lease check so a
concurrent tag change is rejected rather than overwritten. It then rebuilds and
signs every asset before the workflow deletes and recreates the GitHub release.

The script:

- automatically updates `__version__` in `src/localcloud_cli/__init__.py`, commits only that file, and pushes to `origin/main` if the version does not already match `VERSION`;
- validates the branch, remote revision, committed version, lockfile, and
  notices;
- warns and asks for confirmation when the local working tree is dirty;
- runs the non-Docker test suite and a native frozen-binary smoke test;
- creates and pushes the annotated `v${VERSION}` tag for a new release;
- rejects conflicting tags by default, or retargets them to the prepared commit
  when force replacement was explicitly requested;
- rejects lightweight tags by default, or recreates them as annotated tags when
  force replacement was explicitly requested;
- dispatches and watches `cli-release.yml` when the GitHub release is absent
  or force replacement was explicitly requested;
- verifies the exact archive, checksum, formula, and Sigstore asset set; and
- dispatches and watches the idempotent Homebrew tap publisher.

The GitHub workflow remains responsible for the native builds: macOS on ARM64,
and Linux on ARM64 and AMD64 runners. The local script does not cross-compile. A matching
tag may be reused after a failed workflow. If a complete GitHub release already
exists, the default behavior verifies and reuses it before resuming Homebrew
publication. With `--force`, a conflicting tag is moved to the current prepared
commit before the workflow starts. All build and signing jobs must then succeed
before the workflow deletes the existing release and immediately recreates it.

The build embeds the 12-character commit hash and release date in every native
binary built within Git (or from annotated release tags in CI). `localcloud --version`
reports both values alongside the semantic version, while running directly from
Python source (`uv run lc --version`) retains the semantic-version-only form.

Official artifacts and their full validation are built by GitHub Actions from
the clean tagged commit. Local preflight checks run in the current working tree,
so confirmed local changes can still affect or fail that validation.

## 4. Manual recovery commands

The automation above is the primary release path. After an interrupted run,
the supported recovery is to rerun the same command while `main`,
`origin/main`, and the source version still identify the intended release
commit:

```sh
VERSION=0.1.0
./scripts/release.sh --release "$VERSION"
```

This repeats the local preflight. When a matching GitHub release already
exists, the default behavior verifies the complete asset set, reuses the
release, skips the duplicate CLI build/publish workflow, and dispatches the
idempotent Homebrew publisher. Use `-f` when the published assets must be fully
rebuilt from the current prepared `main` commit, including when the existing
tag identifies an earlier commit.

The underlying commands are retained for low-level diagnosis or recovery.
Rerunning `cli-release.yml` for an already published tag is rejected unless its
`force` input is explicitly set to `true`:

```sh
VERSION=0.1.0

uv lock --check
test "$(uv run --frozen lc --version)" = "localcloud ${VERSION}"
uv run --frozen --extra test python -m pytest
uv run --frozen --extra release python scripts/generate-third-party-notices.py
git diff --exit-code -- THIRD_PARTY_NOTICES
uv run --frozen --extra release python scripts/check-third-party-licenses.py
uv run --frozen --extra release python -m PyInstaller --clean --noconfirm localcloud.spec
install -m 0755 scripts/localcloud-launcher.sh dist/localcloud
uv run --frozen python scripts/check-mcp-handshake.py dist/localcloud --timeout 30
uv run --frozen python scripts/check-startup-feedback.py dist/localcloud --timeout 2.0
case "$(./dist/localcloud --version)" in "localcloud ${VERSION}"*) ;; *) exit 1 ;; esac
./dist/localcloud --help >/dev/null
./dist/localcloud guide >/dev/null

git tag -a "v${VERSION}" -m "Release LocalCloud CLI ${VERSION}"
git push origin main
git push origin "v${VERSION}"

# Use force=true only to delete and recreate an existing release.
cli_run_url=$(gh workflow run cli-release.yml \
  --repo LocalGCloud/localcloud-cli \
  --ref "v${VERSION}" \
  -f force=false)
gh run watch "${cli_run_url##*/}" \
  --repo LocalGCloud/localcloud-cli \
  --exit-status

tap_run_url=$(gh workflow run publish-formula.yml \
  --repo LocalGCloud/homebrew-tap \
  -f "version=${VERSION}")
gh run watch "${tap_run_url##*/}" \
  --repo LocalGCloud/homebrew-tap \
  --exit-status
```

`cli-release.yml` verifies the selected tag, runs source validation with
`pytest -m "not docker"`, builds all three native archives, and creates the
GitHub release. On each platform, the frozen binary runs `start` with an
unreachable Docker host. When the PostHog settings above are configured, the
workflow then requires PostHog to accept the
resulting `cli_startup_error` and `cli_heartbeat` events within three `start`
attempts and to return them from its query API within 10 minutes, tagged
`source: cli` and `$lib: localcloud-cli` with the release version and commit,
retrying transient query failures
(`tests/test_posthog_delivery.py`). It does not pull or otherwise depend on Docker Hub state — the
release notes cite the runtime image by its mutable `:latest` tag, and no job
in the workflow requires Docker. Release creation is fail-closed by default.
With `force=true`, the per-tag concurrency lock serializes replacement runs,
and the publish job deletes the existing release only after every archive and
signature is ready; it never deletes the tag. The tap workflow then downloads,
installs, tests, and commits the published formula; when the formula is already
identical, it makes no commit.

## 5. Verify public channels

```sh
VERSION=0.1.0
RELEASE_COMMIT=$(git rev-parse --short=12 "v${VERSION}^{commit}")
RELEASE_DATE=$(git for-each-ref \
  --format='%(taggerdate:short)' "refs/tags/v${VERSION}")
gh release view "v${VERSION}" --repo LocalGCloud/localcloud-cli
brew update
brew info LocalGCloud/tap/localcloud
brew install LocalGCloud/tap/localcloud
brew test LocalGCloud/tap/localcloud
localcloud_version=$(localcloud --version) &&
lc_version=$(lc --version) &&
test "$localcloud_version" = \
  "localcloud ${VERSION} (commit ${RELEASE_COMMIT}, released ${RELEASE_DATE})" &&
test "$lc_version" = "$localcloud_version"
lc doctor
```

The fully qualified `brew install LocalGCloud/tap/localcloud` command
automatically taps the third-party repository when necessary. For an existing
tap checkout, run `brew update` first so Homebrew fetches the latest formula
commit before `brew info` or installation.

Confirm that the release contains these files:

- `localcloud-darwin-arm64.tar.gz`
- `localcloud-linux-arm64.tar.gz`
- `localcloud-linux-amd64.tar.gz`
- `SHA256SUMS`
- `localcloud.rb`
- one `.sigstore.json` bundle for each archive and for `SHA256SUMS`

Deploy the website installer only after the GitHub release and Homebrew formula resolve publicly. Then verify `https://local.cloud/install.sh` on a clean supported host.

### Plugin, MCP bundle, and registry versions

These versions are independent of the CLI version. Do not bump them as part of
every CLI release.

| File | Version means | Bump when |
| :--- | :--- | :--- |
| `plugins/localcloud/plugin.json`, `plugins/localcloud/.claude-plugin/plugin.json`, and the `version` in `.claude-plugin/marketplace.json` | The marketplace plugin (`localcloud-plugin.zip`) | Anything under `plugins/` changes. All three must match. `scripts/build-marketplace-plugin.py` and the tests reject a mismatch between the two manifests |
| `server.json` (`version`, the `.mcpb` URL in `identifier`, and `fileSha256`) | The published `.mcpb` bundle on the official MCP Registry | A new `.mcpb` has been built and uploaded. Never before |

CI builds `localcloud-plugin.zip` for every release but does not build the
`.mcpb`. Build it by hand against a published release. The builder checks the
native archive checksums, validates and extracts the final MCPB, runs the pinned
MCPB manifest validator, and writes `MCPB_SHA256SUMS` only after those checks pass:

```sh
python3 scripts/build-mcpb.py "$VERSION" --output dist/mcp   # prints path and sha256
```

Upload the bundle and `MCPB_SHA256SUMS` to the `v${VERSION}` release. Download
both back from the public release, compare the downloaded checksum file with
the local one, then validate the downloaded bytes before updating the registry:

```sh
# Run from this checkout after building dist/mcp.
scratch=$(mktemp -d)
base="https://github.com/LocalGCloud/localcloud-cli/releases/download/v${VERSION}"
curl -fLSs "$base/MCPB_SHA256SUMS" -o "$scratch/MCPB_SHA256SUMS"
cmp dist/mcp/MCPB_SHA256SUMS "$scratch/MCPB_SHA256SUMS"
expected_sha256=$(cut -d ' ' -f1 dist/mcp/MCPB_SHA256SUMS)
curl -fLSs "$base/localcloud-mcp-${VERSION}.mcpb" -o "$scratch/localcloud-mcp-${VERSION}.mcpb"
python3 scripts/check-mcpb.py "$scratch/localcloud-mcp-${VERSION}.mcpb" \
  --version "$VERSION" --sha256 "$expected_sha256"
```

Set `server.json` `version`, `identifier`
(`.../download/v${VERSION}/localcloud-mcp-${VERSION}.mcpb`) and `fileSha256`
from that verified digest, then publish to the registry. Read the exact version
and `latest` back from the registry and verify their URL and hash. `server.json`
must always name an `.mcpb` that exists with that exact checksum, so it can lag the
CLI version. Its `minimumCliVersion` and `minimumRuntimeVersion` are compatibility
floors, not the latest versions.

## 6. Troubleshooting

**`error: source version X does not match Y`**

Step 2 was skipped or incomplete: `__version__` in `src/localcloud_cli/__init__.py`
still holds the last released version, not the one you're releasing. Bump it
(step 2), commit, and push to `main` before retrying.

If you've already done that and the error persists, check for a stale local
tag from a previous interrupted release attempt:

```sh
git rev-parse -q --verify "refs/tags/v${VERSION}^{}"
```

`prepare_tag` reuses a local `v${VERSION}` tag only if it already points at
`HEAD`. A tag left over from an attempt that failed *before* the source was
ever bumped and pushed points at an older commit, and blocks a normal release
on the next run. Force mode intentionally retargets it. If it was never pushed
to `origin` (confirm with
`git ls-remote --tags origin "refs/tags/v${VERSION}"`) and no GitHub release
exists for it, it is also safe to delete and let the script recreate it at the
correct commit:

```sh
git tag -d "v${VERSION}"
```
