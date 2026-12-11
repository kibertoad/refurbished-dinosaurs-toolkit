# Releasing the packages

Every package is published by a GitHub Actions workflow on `main` that authenticates to its
registry through OIDC trusted publishing. No registry token is stored in the repository. Which
package is released, and at what version, depends on the ecosystem.

## npm: Changesets

`@scientific-method/executable-reader` and `@scientific-method/standard-checker`.

1. A pull request that changes one of them adds a changeset with `pnpm changeset`, choosing the
   package and the bump, and describing the change for the changelog.
2. When it merges, `release-npm.yml` runs `changeset version`, which applies the pending
   changesets to the versions and `CHANGELOG.md` entries. The workflow pushes that commit
   ("chore: update versions") straight to `main` and dispatches itself. There is no release pull
   request, so no `pull_request` checks start for it.
3. The dispatched run finds no pending changesets, builds the packages, and `changeset publish`
   publishes each version not yet on npm, with provenance, and pushes its
   `<package>@<version>` tag.

The workflow runs only when a push changes `.changeset/`, an npm package or the workspace files.

## PyPI and NuGet: release labels

The PyPI packages are versioned independently. The .NET runtime packages share a NuGet version;
the lift checker has its own.
Release paths and tag prefixes are defined in `tools/release/plan.ts`.

1. A pull request that changes `packages/scientific-method-engine/`, `packages/disc-archiver/`,
   `packages/dosbox-session/`, `packages/dotnet/`, `packages/lift-checker/` or `global.json` carries exactly one of the labels `release:major`,
   `release:minor`, `release:patch` or `release:skip`. `release-label.yml` fails the pull request otherwise. The
   paths are listed in `tools/release/plan.ts`. The check reads the changed files with
   `tools/lib/changed-files.ts`, the same module CI uses to pick its jobs, so a file moved out of
   a package counts as a change to that package, and a path with non-ASCII characters matches as
   written.
2. When it merges, `release-python.yml`, `release-disc-archiver.yml`,
   `release-dosbox-session.yml` or `release-dotnet.yml` starts because its paths changed. Its plan job (`plan.ts release <package>`; `release-dotnet.yml` has one for the runtime packages and one for the lift checker) lists every pull
   request merged into the package's paths since the package's latest tag
   (`scientific-method-engine@X.Y.Z`, `dinorefurb-disc-archiver@X.Y.Z`,
   `dinorefurb-dosbox-session@X.Y.Z`, `scientific-method-dotnet@X.Y.Z` or `dinorefurb-lift-checker@X.Y.Z`; all of history when there is none) and reads their labels.
   When all of them carry `release:skip`, the run ends.
3. Otherwise the next version is the latest tag's version (`0.0.0` when there is none) bumped by
   the largest of those labels. The publish job writes that version into the build, tests,
   publishes, then creates the tag and a GitHub release with the built files attached. For
   `scientific-method-engine` a separate job without publishing or write permission runs the
   tests, because they install the reader's npm packages, and the publish job waits for it.
   `dinorefurb-dosbox-session` does the same on a Windows runner, because a session refuses
   every other platform.

`release-disc-archiver.yml` then builds the standalone downloads on Windows, macOS and Linux and
attaches them to the same GitHub release. A failed bundle job can be rerun on its own; it
replaces the zips it uploads.

Only one release run per workflow goes at a time, and GitHub drops a waiting run when another
queues behind it. Nothing is lost that way: the run that goes ahead plans from all the pull
requests merged since the latest tag, including the dropped run's. For the same reason a
`release:skip` merge can publish a release that an earlier pull request asked for, if that earlier
release did not happen.

The plan finds each commit's pull request through the GitHub API, which links a merge commit to
its pull request a little after the merge. While a commit is less than three minutes old (by its
committer date, which GitHub sets to the merge time), the plan asks again instead of reading an
empty answer as a direct push. A commit pushed to `main` without a pull request does not affect
the version.

If a merged pull request has no release label (or more than one), the plan job fails and names
it. Fix the labels on the merged pull request and re-run the workflow.

The committed versions (`0.0.0` in `pyproject.toml` and `Directory.Build.props`) are placeholders.

Before a PyPI upload, `plan.ts check-published` reads the planned version from PyPI. When PyPI
already has it, every file there must be byte-identical to the file the job just built, or the job
fails before uploading or tagging. The builds are reproducible (hatchling on Linux), so a rerun of
the same commit builds the same files, while another commit planned to the same version does not.

If the publish job fails after uploading, rerun the failed job: the plan's version is reused,
the check finds the same files on PyPI, the upload skips them, and the tag and release are created.

### A version on PyPI without its tag

The plan reads the latest tag, so a version uploaded without its tag is planned again by the next
release run. That run's check fails, because it built another commit. To recover:

1. Create the missing tag at the commit that was uploaded: rerun the failed publish job of the
   run that uploaded it. If its tag step fails with `HTTP 403: Resource not accessible by
   integration`, GitHub has likely refused the workflow's token a tag at a commit whose workflow
   files differ from `main`'s. Create the release by hand instead, with
   `gh release create <tag> --target <commit> --title <tag> --generate-notes`, and attach the
   files from PyPI.
2. Re-run all jobs of the run whose check failed, so that its plan starts from the new tag.
   Re-running only the failed job reuses the old plan and fails again.

## One-time setup

### Repository

- Labels: create `release:major`, `release:minor`, `release:patch` and `release:skip`.
- `release-npm.yml` pushes the version commit to `main` with the workflow's token, so branch
  protection or a ruleset on `main`, if one is added, must let GitHub Actions push.
- Environments: create `pypi` and `nuget`. Add protection rules there if releases should wait for
  approval.
- Variables: set `NUGET_USER` to the nuget.org account that owns the packages.

### npm

- The `@scientific-method` organization exists. For each package, under Settings > Trusted
  publishing on npmjs.com, add GitHub Actions with repository
  `kibertoad/refurbished-dinosaurs-toolkit` and workflow `release-npm.yml`.
- npm only accepts a trusted publisher on a package that exists. Publish the first version of each
  package once by hand (`pnpm --filter <package> publish --access public` after `pnpm run build`),
  then add the trusted publisher and, under the package's publishing access, disallow tokens.

### PyPI

- Add a pending trusted publisher for the project `scientific-method-engine` with owner
  `kibertoad`, repository `refurbished-dinosaurs-toolkit`, workflow `release-python.yml` and
  environment `pypi`. The first run creates the project.
- Add one for the project `dinorefurb-disc-archiver` in the same way, with workflow
  `release-disc-archiver.yml`.
- Add one for the project `dinorefurb-dosbox-session` in the same way, with workflow
  `release-dosbox-session.yml`.

### NuGet

- On nuget.org, under Trusted Publishing, add a policy for repository owner `kibertoad`,
  repository `refurbished-dinosaurs-toolkit` and workflow file `release-dotnet.yml`, owned by the
  `NUGET_USER` account.
- New package IDs are created by the first push.

New runtime package IDs need NuGet trusted-publishing coverage before the first release. The
workflow packs and pushes every packable project in RefurbishedDinosaurs.slnx; its existing
scientific-method-dotnet tag series remains the shared version source.

The lift checker's jobs are in the same workflow, so the same policy covers
`RefurbishedDinosaurs.LiftChecker`. They check out Spice86 at the commit
`packages/lift-checker/Spice86.props` pins, build and test against it, and push the tool package,
which carries Spice86's assemblies ([ADR 0053](decisions/0053-lift-checker-bundles-pinned-spice86.md)).
