# Securing the public GitHub repository

This repository is the public half of an open-core product. Two things follow from that, and they
pull in opposite directions.

The first is the ordinary consequence: anyone can read the build configuration, the dependency
choices and the CI. The second is the one that matters more here. The central claim of this product
is *not one row of your data reaches us*, and the reason the client library is open source at all is
so a sceptic can check that claim by reading the code rather than believing a page on a website.
That makes the integrity of what ships the product argument itself. A repository where someone else
can quietly change `telemetry.py` is a repository whose invitation to read the code means nothing.

The engine repository — `low-cost-and-low-latency-orderbook-dbengine` — has the same document, and
this one deliberately mirrors it so a reader knows both repositories are held to one standard. Where
they differ, the difference is called out rather than left to be noticed.

**What is different here, in one list:**

- **This library gets published to PyPI and npm.** The engine ships source; this ships an artefact
  that runs inside other people's applications and holds their database credentials. A compromised
  release here is a far worse event than a compromised release there, which is what §4 is about.
- **Every name this library needs is ours** ✅ — `smart-data-engine-sdk` on PyPI, the
  `@smart-data-engines` scope on npm and the `com.smartdataengines` namespace on Maven Central, all
  three on 12 September 2026. Until that day `python/README.md` and three of the library's own
  runtime error messages named a distribution nobody owned, which is why this was the most urgent
  item on this page for two weeks. See §4.1.
- **Releasing is a tag and holds no credential** ✅ — both registries authenticate the workflow over
  OIDC, so there is no publishing token in this repository, in its Actions secrets or on a laptop.
  See §4.2, which was a list of intentions until 12 September.
- **Three languages, so four analyses and twenty required checks** (§1). The count is derived from
  `main.json` by a test, because it was wrong here by one until 12 September and nothing counted it.
- **The default branch is `main`, not `master`.** The rulesets differ in that one string, and a
  ruleset targeting the wrong ref is silently inert.
- **No runtime dependencies at all** in either package (§7), which removes most of the engine's §7
  problem and replaces it with a different one: a large `devDependencies` tree that only CI installs.

Everything below is either a file in this repository (marked ✅), a setting applied through the API
(marked ✅ with the value that was verified afterwards), or something that still needs a human
(marked ⚙️).

## 1. Protect the default branch

### What is in place ✅

A ruleset named `main` is active on `refs/heads/main` with **no bypass actors**, enforcing:

- `deletion` — the branch cannot be deleted
- `non_fast_forward` — no force pushes
- `required_linear_history` — no merge commits, so `git log main` stays readable
- `pull_request` — direct pushes are blocked, with `required_review_thread_resolution: true` so an
  unresolved comment cannot be merged past, and `allowed_merge_methods: [squash, rebase]`
- `required_status_checks` with `strict: true` and **twenty contexts**

The twenty are the whole matrix, not a representative sample:

```
python (3.11)   python (3.12)   python (3.13)   python (3.14)
typescript (18) typescript (20) typescript (22) typescript (24) typescript (26)
contract        supply-chain    orderbook
cpp (gcc-12)    cpp (clang-16)  cpp-sanitizers
analyze (python)  analyze (javascript-typescript)  analyze (actions)  analyze (c-cpp)
CodeQL
```

`CodeQL` is not a fifth analysis job, and it is easy to miss. The four `analyze (...)` contexts come
from our own workflow and go green when the *job* succeeds; `CodeQL` is posted by GitHub's code
scanning integration and is the one that fails when the analysis has produced a **new alert**.
Requiring the four without it would require that the scan ran, not that it found nothing. There are
zero open alerts today, so requiring it costs nothing to adopt — which is the only moment it is cheap.

Requiring all nine language-version cells rather than one is specific to this repository and worth the
minute it costs. The product's guarantee is that four implementations encode a model to identical
bytes; a canonical encoding that drifts with a Python release or a Node release is precisely the
failure the byte contract exists to prevent, and a matrix cell that runs but blocks nothing is how
that drift would arrive looking green.

The C++ library adds three. `cpp (gcc-12)` and `cpp (clang-16)` build it and run its suite with the
oldest compiler of each family `cpp/README.md` names, every warning an error: the floor is where
C++20 support differs, and a floor nobody compiles against is a claim rather than a fact.
`cpp-sanitizers` runs the same suite under AddressSanitizer and UndefinedBehaviorSanitizer, built
with the newest Clang on the runner, because a parser of documents somebody else wrote is where an
out-of-bounds read hides behind a green test.

`orderbook` builds our own engine from the commit `.github/orderbook-engine.txt` pins and runs every
orderbook slice against it, in-process and over TCP, plain and with credentials and TLS. Nothing else
can run those slices: the engine's client is not on any package index. It also starts PostgreSQL and
ClickHouse, for the one scenario that needs all three engines: a group moves between the first two
while a group on the orderbook, which carries no write generation, stays and keeps working.

`contract` is the cheapest and most valuable of the twenty: it rebuilds the wheel and checks the PEP 561
marker is inside it, re-derives every committed hashing digest with `openssl`, and refuses a change to
the one hand-written conformance vector without a deliberate edit to the workflow.

The ruleset is kept as JSON in `.github/rulesets/` ✅ so the configuration is reviewable in a diff
rather than living only in the web UI. That directory's README covers applying it, verifying it, and
the two mistakes this configuration invites — see §1.2.

### 1.1 Why `bypass_actors` is empty

The rules exist to catch the maintainer's own mistakes. A standing bypass for yourself removes exactly
the case they were bought for, and it leaves no trace when used. The escape hatch for a genuinely
stuck queue is `gh pr merge --admin`, which is visible on the pull request afterwards; note on the PR
why it was needed.

### 1.2 Two ways this configuration fails quietly

**A required context is an exact string, and a matrix job is not named what the file calls it.** The
job id is `python`; the context is `python (3.11)`. Requiring `python` would create a check that never
reports — and a required check that never reports is not an error, it is a permanent block. Read the
names off a real run:

```bash
gh pr checks <number>
```

**Adding a matrix entry adds a context nobody requires.** Adding Python 3.14 to `ci.yml` produces
`python (3.14)`, which runs on every PR and gates nothing until it is added to `main.json` and
re-applied. The workflow and the ruleset drift, and the drift looks like green.

Both of those are now checked mechanically rather than warned about. `.github/rulesets/check_contexts.py`
derives the contexts the workflows will actually report — job id or `name:`, with matrix values
appended the way GitHub appends them — and compares that set against `main.json` in both directions.
It runs in the `contract` job, so a renamed job or a new matrix cell fails the pull request that
introduced it. `CodeQL` is the one allowlisted exception, because no job of ours produces it; the
allowlist is checked too, so removing that context from the ruleset fails as dead configuration.

What it cannot see is the **live** ruleset on GitHub, which needs a token the job does not have and
should not. It covers the half that drifts when somebody edits a workflow, which is the half that
drifts. After changing `main.json`, re-apply it — see `.github/rulesets/README.md`.

### 1.3 `required_signatures` is deliberately absent ⚙️

Add it only after registering an SSH or GPG **signing** key on the account and confirming a commit
shows as Verified. Today the commits here are unsigned, so enabling it first would lock the maintainer
out of `main` completely — including out of pushing the fix. See §6.

### Tags ✅

A second ruleset named `release tags` targets `refs/tags/v*` and enforces `deletion` and
`non_fast_forward`. This matters more here than in the engine: a tag is what a release workflow builds
from, so a silently moved tag is a published package containing code nobody reviewed.

## 2. GitHub's scanning

| Feature | State | Why |
|---|---|---|
| Secret scanning | ✅ enabled | Catches a leaked key the moment it is pushed. Free for public repositories. |
| Push protection | ✅ enabled | Blocks the push instead of reporting it afterwards. |
| Dependabot alerts | ✅ enabled | Vulnerability alerts for dependencies. |
| Dependabot security updates | ✅ enabled | Opens the bump PR, rather than only telling you one is needed. |
| Private vulnerability reporting | ✅ enabled | Lets a researcher report privately instead of opening a public issue — which, given `SECURITY.md` invites exactly that, was previously a broken promise. |
| Code scanning (CodeQL) | ✅ `.github/workflows/codeql.yml` | Four analyses; see §3.1. |
| Non-provider secret patterns | ⚙️ needs the organisation | See below. |
| Secret scanning validity checks | ⚙️ needs the organisation | See below. |

The last two are worth a paragraph, because of *how* they fail. `PATCH /repos/{owner}/{repo}` accepts
both with HTTP 200 and leaves them `disabled`; the response body reports the old value. They are
organisation-level Secret Protection features, not repository ones. The lesson generalises past these
two settings: **a 200 from this API is not evidence that a setting changed.** Read the value back.

A leaked secret must be **rotated, not deleted**. Removing a commit does not un-leak it: GitHub keeps
unreachable objects reachable through the API for a while, and forks keep copies indefinitely.

## 3. Harden CI ✅

In the tree:

- `.github/workflows/ci.yml` — lint, `mypy --strict`, the full test suite on three Python versions
  against a real PostgreSQL, `tsc` and `vitest` on three Node versions, plus the `contract` job
- `.github/workflows/codeql.yml` — see §3.1
- `.github/dependabot.yml` — three ecosystems: actions, `pip` under `python/`, `npm` under
  `typescript/`

Rules that hold:

- **Third-party actions are pinned to full commit SHAs** ✅, with the version in a trailing comment. A
  tag is a mutable pointer: whoever controls `actions/checkout` can move `@v4` to different code, and
  a step whose contents can change without a diff here has no place in a repository this one is judged
  by. Dependabot understands this form and bumps the SHA and the comment together.

  **Resolve the SHA with the peel suffix**, or you will pin the wrong object:

  ```bash
  git ls-remote https://github.com/<owner>/<repo>.git 'refs/tags/<tag>^{}'
  ```

  Without `^{}` the answer for an **annotated** tag is the tag object's SHA, not the commit's. The
  three `actions/*` tags used here are lightweight, so the ref already is the commit and both forms
  agree — which is exactly what makes this easy to get away with and then get wrong.
  `github/codeql-action` uses annotated tags, and the first pins in this repository were its tag
  objects. The symptom is diagnostic and worth recognising: **Dependabot opens a PR that appears to
  bump a version to itself**, `v4.37.9` → `v4.37.9`, changing only the SHA. Nothing is insecure — a
  tag object's SHA is content-addressed too, and it names one fixed commit — but the pin is not the
  thing the comment claims, and every future bump will carry that noise.
- **The repository now *requires* SHA pinning** ✅ (`sha_pinning_required: true` on
  `/actions/permissions`), so an unpinned action is refused rather than merely discouraged. The cost is
  worth stating: a workflow that unpins one does not fail a test, it fails to start — which reads as
  infrastructure trouble rather than as policy.
- **Least-privilege `permissions:`** ✅ — `contents: read` at workflow level in both workflows,
  widened only where needed (CodeQL needs `security-events: write`). The repository default for
  `GITHUB_TOKEN` is read-only ✅ and workflows cannot approve pull requests ✅.

  This line claimed `ci.yml` had a `permissions:` block before it had one. It did not, and the thing
  that noticed was the `actions` analysis added in §3.1, which reported
  `actions/missing-workflow-permissions` against all three of its jobs on its first run. Nothing was
  exploitable, since the repository default is read-only — but a workflow that does not state its
  permissions is one repository setting away from a write token, and the point of declaring them is
  that the workflow stops depending on a setting somewhere else. Third claim in this document written
  before it was true; the analysis that caught it was added in the same commit as the claim.
- **Never use `pull_request_target`** with a checkout of the PR head. That combination hands a fork's
  code a write token. `pull_request` is the safe trigger and is what both workflows use.
- **Do not interpolate untrusted input into `run:`** — a PR title or branch name containing `$(...)`
  is shell injection. Pass values through `env:`. This is one of the things `analyze (actions)` is
  there to catch.
- **Fork pull requests need approval before workflows run** ✅ — set to
  `all_external_contributors`, not GitHub's default of first-time contributors only. A second PR from
  the same account should not be exempt from review just because the first one was benign.

### 3.1 CodeQL: three languages and the workflows, and the default query suite on purpose

`python`, `javascript-typescript`, `c-cpp` and `actions`. `actions` analyses the workflow files
themselves, which is what notices a future edit unpinning an action or interpolating a PR title into
a shell. `c-cpp` is the only one built rather than read from source: the job compiles the library
with the flags a client uses, so the analysis sees what is compiled rather than what an extractor
guesses without them.

The query suite is the **default**, not `security-and-quality`, and that is a decision with a scar
behind it. In the engine repository `security-and-quality` reported `cpp/loop-variable-changed` 29
times on a `for` loop that consumed flag values with `argv[++i]`. Every PR touching that file opened a
review thread, and with `required_review_thread_resolution` on the ruleset each one needed a manual
resolution — for a finding nobody intended to act on. A required analysis in that state does not add
safety; it trains the habit of clicking past findings. Widen this to `security-extended` after a few
months of clean runs, and only then.

The price of requiring a CodeQL check is worth stating too, because it has already been paid once: **a
CodeQL infrastructure failure blocks merges exactly as firmly as a real finding.** In August 2026
Dependabot split a `codeql-action` bump into two PRs, one for `init` and one for `analyze`, and each
failed alone with `Loaded a configuration file for version '4.37.7', but running version '3.37.7'` —
the two steps have to move together. `.github/dependabot.yml` here groups `github/codeql-action*` into
one PR ✅ so that specific failure cannot repeat.

### 3.2 The one dependency deliberately not pinned

`ci.yml` runs a `postgres:15-alpine` service container by tag, not by digest. That is an accepted
exception, not an oversight:

- Dependabot does not bump service images in workflow files, so a digest here would be pinned once
  and then rot — trading a mutable tag for an image that stops receiving patches.
- The threat is bounded: the container holds no secret, receives no untrusted input, and the token in
  that job is read-only on a public repository.

If that calculus changes — a release workflow with a publishing credential in the same job, say — pin
it by digest and accept the manual bumps.

## 4. Publishing, which is the part the engine does not have

One package is published and **no secret exists in this repository or its Actions settings** — not
because none has been added yet, but because the release workflow authenticates over OIDC and there is
nothing for a secret to hold. That was decided before the first upload, which was the point: the wrong
version of this is very hard to walk back, since a long-lived PyPI token in a repository secret is a
credential that publishes to every Python installation in the world, sitting in a place read access is
enough to eventually reach.

The token that claimed the name did exist, on a laptop, in `~/.pypirc` — and the file was mode `664`
when it was found, with the production token in it. It is mode `600` now and the tokens were kept
deliberately rather than revoked. A credential lives as long as its file, not as long as the
intention, so that is a standing item rather than a closed one.

### 4.1 The names are registered ✅ (12 September 2026)

Measured, not remembered — the instrument for each row is named in `publishing.md`, because an earlier
revision of this table recorded a name as available on four separate days using an endpoint that
cannot answer the question:

| Name | Registry | State |
|---|---|---|
| `smart-data-engine-sdk` | PyPI | **ours** — published 12 September 2026 |
| `smart_data_engine_sdk` | PyPI | **ours** — normalises to the same name, so the publish claimed both spellings |
| `smart-data-engine` | PyPI | **refused** — too similar to `smartdata-engine`, a project somebody else registered with zero releases |
| `@smart-data-engines/sde` | npm | **ours** — scope held by the `smart-data-engines` organisation since 12 September 2026; nothing published under it yet |
| `com.smartdataengines` | Maven Central | **ours** — namespace verified 12 September 2026 by DNS TXT, covering Java and Kotlin, with nothing published |
| `sde` | PyPI | taken by someone else — which is why the import is `sde` and the distribution is not |

Three places in this repository already name the distribution, and the last one is the reason this is
not merely tidiness:

- `python/README.md` — an installation section with `pip install smart-data-engine-sdk` and both extras
- `python/pyproject.toml` — `name = "smart-data-engine-sdk"`, which is what a publish would claim
- **`sde/placement.py` and `sde/engines/postgres.py` — runtime error messages.** A user who loads a
  signed map without the extra is told, by the library, at the moment something failed, to run
  `pip install 'smart-data-engine-sdk[signed]'`. That is the worst possible moment to be pointed at a name
  somebody else controls: the person is debugging, they will copy the command, and the instruction came
  from inside the code they trusted.

All three commands now resolve to our own code, which is what closed this item.
**[`publishing.md`](publishing.md) is the runbook** — the steps, the commands, the parts that cannot
be undone, and what each measurement was taken with.

Two things learned while writing it are worth having here, because both change what "register the
name" costs. **npm reserves a scope with the organisation**, so `@smart-data-engines` can be held
permanently without publishing anything, which makes that half free and immediate. **PyPI has no
reservation at all**, and the feature that looks like one is not: a pending trusted publisher "does
not create a project or reserve a project's name until it is actually used to publish", and it is
invalidated if somebody else takes the name first. So the PyPI half costs a real upload, and since
"PyPI does not allow for a filename to be reused, even once a project has been deleted and recreated",
it costs a version number permanently.

An earlier revision of this document said the *root* README carried that instruction. It does not — it
installs from the working tree with `pip install -e`. Corrected rather than quietly reworded, because a
security document that misstates a checkable fact spends the authority it needs for the claims that
cannot be checked as easily.

### 4.2 The publish workflow ✅ (12 September 2026)

This was a list of intentions until the names were claimed. It is now
`.github/workflows/release.yml`, and every line below is a property of that file rather than a plan
for it:

- **OIDC trusted publishing**, not a token ✅. The workflow proves its identity to each registry with
  a short-lived token GitHub mints per run, so there is no long-lived credential to leak, rotate or
  find in a log. The PyPI publisher is additionally scoped to the `pypi` environment, which means a
  token minted by any *other* job in this repository is refused at the registry.
- **Provenance** ✅, and not via a flag. Trusted publishing makes npm generate the attestation itself,
  so `--provenance` is deliberately *not* passed — a flag is something a future edit can drop in
  silence. PyPI attestations come the same way. The one gap is named in `publishing.md` §5.4: the
  first npm publish has to happen by hand, because npm requires a package to exist before a trusted
  publisher can be configured for it, so `0.1.0-dev.0` carries no attestation and every version a
  client would pin does. The releases with provenance include `0.1.0-rc.1`, `0.1.0`, `0.2.0` and `0.3.0`.
- **Two GitHub Environments with a required reviewer** ✅, not a repository secret — and each one is
  locked to its own tag pattern, so nothing but a `python-v*` tag can ask to use the PyPI one. A merge
  cannot become a publish without a person.
- **Publish from a tag, and only from a tag** ✅, under the tag ruleset in §1, which now covers
  `python-v*` and `typescript-v*` as well as `v*`. `check_contexts.py` fails if a pattern the workflow
  publishes from is not one the ruleset protects — an unprotected tag can be deleted and repointed
  after the release, which is the one thing a released version must not be.
- **No job that ran repository or dependency code holds the publishing identity** ✅. Build and
  publish are separate jobs; the publish jobs do not even check out this repository, and
  `check_contexts.py` fails if one of them ever does.
- **Every action pinned to a commit SHA** ✅, checked mechanically rather than by convention. A tag is
  a mutable pointer, and `pypa/gh-action-pypi-publish` is an annotated tag, so resolving it without
  `^{}` pins the tag object instead of the commit and Dependabot then offers a version as an upgrade
  from itself.
- **Watch the lockfile in a bump.** `npm ci` installs exactly what `package-lock.json` says, which is
  the protection; it is also why a lockfile change in a Dependabot PR deserves a look at the diff
  rather than a glance at the green tick.

## 5. Repository access ⚙️

- **Enforce 2FA** on the `Smart-Data-Engines` organisation ⚙️ (Settings → Authentication security).
  Hardware key or TOTP, not SMS. One member today, which is the cheapest possible moment to turn it on.
  Not reachable from the API: `PATCH /orgs/{org}` accepts `two_factor_requirement_enabled` with a 200
  and leaves it `false`, the same trap as the two secret-scanning flags in §2.
- **New repositories in the organisation start protected** ✅. This was worth fixing once rather than
  per repository: every `*_enabled_for_new_repositories` flag on the organisation was `false`, so a
  new repository — the Java, Rust, C# and Go libraries are all coming — would have begun life with no
  secret scanning, no push protection and no Dependabot, and would have needed somebody to remember
  this document. Now enabled at the organisation: secret scanning, push protection, Dependabot alerts,
  Dependabot security updates, dependency graph. GitHub Advanced Security is deliberately left off,
  since turning it on for new repositories is a billing decision rather than a hygiene one.
- Grant the minimum role: `write` for contributors, `admin` only where genuinely needed. Today there
  is one collaborator, `krzysztof-smartdataengines`, with `admin`.
- Review third-party OAuth apps and installed GitHub Apps periodically. Every app with write access is
  another path into the repository, and it is a path that does not show up in `git log`.
- `.github/CODEOWNERS` ✅ routes changes in sensitive paths — the byte contract, the conformance
  vectors, the three files `SECURITY.md` points a sceptic at, and the trust decisions in
  `placement.py` and `hashing.py`.

### 5.1 Verify the CODEOWNERS handle, because a wrong one is invisible

GitHub **silently ignores** an owner who does not exist or lacks write access. The file keeps looking
like protection and provides none. This is not hypothetical: the engine repository has shipped
`@kmacewicz` — a real GitHub user, but not a collaborator and not an organisation member — for months,
and all eight of its lines are inert.

```bash
gh api 'repos/Smart-Data-Engines/smart-data-engine-sdk/codeowners/errors?ref=refs/heads/main' \
  --jq '.errors'
```

An empty `errors` array is the only acceptable answer. Re-run it after adding or removing anyone.

The fully-qualified ref is not decoration. On this repository the bare endpoint and `?ref=main` both
answer **404**, and only `?ref=refs/heads/main` returns the array — so following the obvious form of
the command tells you the check is broken when in fact the file is fine. The engine repository answers
the bare form. Same endpoint, same account, different behaviour; use the long form and stop guessing.

Note that `required_approving_review_count` is `0` and `require_code_owner_review` is `false` while
there is one maintainer — a review you grant yourself is theatre. `CODEOWNERS` is therefore
documentation of what is load-bearing today, and becomes enforcement the day a second person has write
access; turn both settings on together at that point.

## 6. Signed commits ⚙️

Signing proves a commit came from the maintainer, which matters for a repository strangers are asked
to trust and matters more for one whose artefacts they will install.

```bash
# SSH signing is the simplest path if you already push over SSH
git config --global gpg.format ssh
git config --global user.signingkey ~/.ssh/id_ed25519.pub
git config --global commit.gpgsign true
git config --global tag.gpgsign true
```

Then add the same public key as a **signing key** in GitHub → Settings → SSH and GPG keys. A key
registered as an *authentication* key does not count as a signing key — it will keep working for
pushes and produce Unverified commits, which is the confusing failure. Confirm with:

```bash
gh api repos/Smart-Data-Engines/smart-data-engine-sdk/commits \
  --jq '.[:3][] | "\(.sha[0:8]) \(.commit.verification.verified) \(.commit.verification.reason)"'
```

Only once that prints `true` should `required_signatures` go into the ruleset (§1.3). Doing it in the
other order locks you out of your own branch, and out of pushing the fix.

## 7. Supply chain of our own dependencies ✅

Both packages have **zero runtime dependencies**, by design rather than by luck: this library goes
into someone else's application, so every dependency would be one they inherit and a version conflict
they might have to resolve. `cryptography` (signature verification) and `psycopg` (the PostgreSQL
adapter) are extras, installed only by a deployment that needs them.

That removes most of the engine's §7 problem — it has four `FetchContent` dependencies pinned by SHA —
and leaves a narrower one:

- **The npm `devDependencies` tree.** `typescript` and `vitest` pull in hundreds of transitive
  packages that CI installs on every run. `npm ci` from the committed `package-lock.json` is what makes
  that reproducible, so the lockfile is a security artefact and belongs in the diff review.
- **`pip install -e '.[dev,signed,postgres]'` resolves from PyPI at CI time.** Acceptable for a CI
  install that publishes nothing. It stops being acceptable the day a job in the same workflow holds a
  publishing credential — see §4.2 on keeping build and publish apart.
- **Extras reach clients.** A vulnerability in `cryptography` is one our users inherit through us, so
  Dependabot alerts on `python/pyproject.toml` are not advisory.

Since 7 November 2026 the required `supply-chain` job checks what the libraries bring, on every
change:

- `pip-audit` runs over the Python library installed with every extra a client may choose, and fails
  on any known vulnerability.
- `npm audit --omit=dev --audit-level=high` runs over what a client installs from npm. Today that is
  nothing but the package itself: `pg` is a peer the application brings.
- A CycloneDX bill of materials is built for each, `sbom-python.cdx.json` and `sbom-npm.cdx.json`,
  and kept as the run's `sbom` artifact. The npm bill is identified by its purl, because npm fills
  the component's name from the directory.

A release attests the bill of each artefact it publishes, built from the artefact itself and
attested before the upload ([`publishing.md` §5.6](publishing.md#56-the-bill-of-materials-of-each-artefact)).

## 8. What a reader of this repository should also find ✅

These make the posture legible to somebody evaluating the project, which for this repository is a
commercial function and not a courtesy:

- `SECURITY.md` ✅ — how to report a vulnerability, what response to expect, what is in scope, and what
  is deliberately **not** a vulnerability (an unsigned map is accepted; the map format is public). It
  now leads with GitHub's private reporting form rather than an email address, since §2 turned that on:
  a researcher gets a private thread and does not have to trust that a mailbox is read
- `LICENSE` ✅ — Apache 2.0, with `NOTICE`
- `CONTRIBUTING.md` ✅ and `CODE_OF_CONDUCT.md` ✅
- `docs/format-contract.md` ✅ — the byte contract a fifth implementation is written from
- Green CI and CodeQL badges in the README ✅ — evidence the checks run, not merely that they exist.
  Added on 27 August 2026; this line claimed them for a while before they were there, which is the same
  failure as a checklist item marked done, in the same document, on the same day

## 9. Threat model in one paragraph

This repository holds no secrets and no customer data, so the realistic threats are: (a) someone gets
malicious or broken code onto `main` and it reaches a release, (b) a published artefact is replaced or
forged, either through a leaked registry token or through the distribution name never having been
registered, (c) a dependency is compromised and lands in a client's application through our extras,
(d) a credential from a client engagement is committed by accident, (e) a leaked maintainer token is
used to rewrite history or publish a fake release. Twenty required status checks on a protected branch
with no bypass actors handle (a); trusted publishing with provenance, an environment with a reviewer,
tag protection and — first of all — **registering the names** handle (b); Dependabot with a committed
lockfile handles (c); secret scanning with push protection handles (d); 2FA, signed commits and tag
protection handle (e).

The threat this repository has and the engine does not is (b), and within (b) the unregistered
distribution name is the one an attacker needs no access at all to exploit.

## Checklist

```
✅ ci.yml: lint, mypy --strict, tests on every supported Python, tsc + vitest on every supported Node,
   against a real PostgreSQL and ClickHouse (the versions: docs/platforms.md)
✅ ci.yml: contract job — PEP 561 marker in the wheel, openssl-verified digests, frozen vector
✅ codeql.yml — python, javascript-typescript, c-cpp and actions
✅ dependabot.yml — actions, pip (python/), npm (typescript/); codeql-action grouped
✅ third-party actions pinned to full commit SHAs
✅ SHA pinning required at the repository level
✅ SECURITY.md, LICENSE, NOTICE, CONTRIBUTING.md, CODE_OF_CONDUCT.md
✅ CODEOWNERS with a handle verified against /codeowners/errors
✅ pull_request_template.md and issue templates
✅ rulesets kept as JSON in .github/rulesets/
✅ branch ruleset on main: PR required, no force push, no deletion, linear history, no bypass actors
✅ branch ruleset: all twenty status checks required, strict
✅ tag ruleset on refs/tags/v*, python-v* and typescript-v*
✅ secret scanning + push protection
✅ Dependabot alerts + security updates
✅ private vulnerability reporting
✅ Actions: read-only default token, cannot approve PRs
✅ Actions: fork PR approval required for all external contributors
✅ merge commits off — squash and rebase only, consistent with required_linear_history
✅ smart-data-engine-sdk on PyPI, claimed 12 September 2026, 0.1.0 released 27 September 2026,
   0.2.0 on 10 October 2026 and 0.3.0 on 18 December 2026
✅ @smart-data-engines scope on npm, held by the organisation since 12 September 2026;
   @smart-data-engines/sde 0.1.0 released 27 September 2026, 0.2.0 on 10 October 2026
   and 0.3.0 on 18 December 2026
✅ organisation defaults for new repositories: scanning, push protection, Dependabot, dep graph
✅ registry accounts with 2FA: PyPI requires it, and npm asked for the second factor on 27 September
✅ release.yml: OIDC trusted publishing, attestations and provenance, an environment with a reviewer
   per registry; first run 27 September 2026
⚙️ org-wide 2FA on Smart-Data-Engines — UI only, the API reports success and changes nothing
⚙️ SSH/GPG signing key registered as a *signing* key, then required_signatures in the ruleset
⚙️ non-provider secret patterns + validity checks (organisation-level Secret Protection)
```
