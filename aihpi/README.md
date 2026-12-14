# AIHPI Fork

Fork-specific code for [aihpi/tool-litellm](https://github.com/aihpi/tool-litellm), a fork of
[BerriAI/litellm](https://github.com/BerriAI/litellm).

## The one rule

**Never commit a change to a file that exists upstream.** That is what makes the nightly upstream
merge conflict-free. Everything the fork needs is either a new file, or a patch applied at build
time by `branding/apply.sh`.

To check you have not broken this:

```bash
git fetch upstream main
git diff upstream/main --name-only -- litellm/ | grep -v "_experimental/out"
```

Every path listed must be a file that does **not** exist upstream. Today that is the legal
components, the HPI logos and favicons, `uiAssetPath.ts`, and `custom_authentik_sso.py`, plus
`deploy/docker/build_admin_ui.sh`, a known exception: the fork changed it to always rebuild the
UI, so it conflicts whenever upstream edits it. The root `.gitignore` is the only other one.

## How the patches get applied

`branding/apply.sh` runs as a step in `.github/workflows/build-and-publish.yaml`, **before**
`docker build`. It is not in the Dockerfile, because `litellm/deploy/docker/Dockerfile` is an
upstream file and editing it would reintroduce the merge conflict we are avoiding.

Consequence: **a `docker build` without `apply.sh` produces an unbranded image with no Authentik.**
There is no error, it just silently lacks the fork's changes. Always build with:

```bash
bash aihpi/branding/apply.sh && docker build -f litellm/deploy/docker/Dockerfile -t litellm-aihpi:local .
```

`apply.sh` is idempotent, so re-running it is safe.

## Local development

`apply.sh` edits real files under `litellm/`. In CI that tree is throwaway; locally it
leaves you with dirty files that look like your own edits. Revert them when you are done:

```bash
git checkout -- litellm/
```

`litellm/aihpi/` is gitignored, but the patched upstream files are **not**. Check `git status`
before committing so a patched file never lands in a commit.

Running the whole thing locally, with a database:

```bash
docker network create litellm-net

docker run -d --name litellm-pg --network litellm-net \
  -e POSTGRES_USER=llm -e POSTGRES_PASSWORD=llm -e POSTGRES_DB=litellm postgres:16-alpine

bash aihpi/branding/apply.sh && docker build -f litellm/deploy/docker/Dockerfile -t litellm-aihpi:local .

docker run -d --name litellm-aihpi-test --network litellm-net -p 4000:4000 \
  -e LITELLM_WORKER_STARTUP_HOOKS=litellm.aihpi:register \
  -e LITELLM_MASTER_KEY=sk-1234 \
  -e DATABASE_URL=postgresql://llm:llm@litellm-pg:5432/litellm \
  litellm-aihpi:local --port 4000
```

The UI is at http://localhost:4000/ui/ (login `admin` / `sk-1234`). Note that `/ui/` redirects a
logged-out user to `/sso/key/generate`, a legacy server-rendered page that is **not** branded; the
branded login page is `/ui/login`.

Teardown:

```bash
docker rm -f litellm-aihpi-test litellm-pg && docker network rm litellm-net
```

## Contents

```
aihpi/
  __init__.py                   register() -- the proxy startup hook
  provider.py                   CustomLLM subclass: embedding + image_edit
  routes.py                     fork's own FastAPI routes, added at startup
  manifest.txt                  the whole-file copies and what they replace
  baseline.sha256               hash + git blob id of upstream's version per copy
  rebaseline.sh                 re-record baselines after re-syncing a copy
  resolve_upstream_hunks.py     nightly merge: takes upstream's side where ours is upstream's own code
  test_authentik_ui_sso.py      first Authentik login creates the user despite upstream's free seat limit
  authentik/ui_sso.py           copy: the Authentik SSO handler
  branding/
    apply.sh                    applies every patch, then the copies above
    layout.tsx                  copy: dashboard shell with the HPI banner and footer
    provider_create_field.json  AIHPI entry for the UI's add-model provider list
```

## The AIHPI provider

Registered at runtime through litellm's own `custom_provider_map`, so no core file needs to know it
exists. `apply.sh` copies the package to `litellm/aihpi/` because the built wheel only ships the
`litellm` package, so a top-level `aihpi` module is not importable at runtime.

Enable it with:

```
LITELLM_WORKER_STARTUP_HOOKS=litellm.aihpi:register
```

Note the `litellm.` prefix. A bare `aihpi:register` fails inside the image.

## When the Docker build fails after an upstream merge

This is the designed failure mode. The merge stays clean and the build tells you what moved.

`apply.sh` finds its edit sites by matching on exact strings. If upstream changes one, the script
exits with the file name and the message *"upstream changed X; update aihpi/branding/apply.sh"*.
The anchors are:

| File | Anchor |
|---|---|
| `src/app/login/LoginPage.tsx` | the `LoginLogo()` component (exported, also used by `ControlPlaneLogin`), whose body is replaced with the HPI title and logos |
| `src/components/LeftNav.tsx` | `aria-label="LiteLLM home"` must exist (the logo is hidden by CSS, not removed) |
| `src/app/layout.tsx` | the `export const metadata: Metadata = {...}` block |
| `src/app/globals.css` | the `--primary` / `--primary-foreground` declarations |
| `discovery_endpoints/ui_discovery_endpoints.py` | `sso_configured: Final = has_user_setup_sso()` |
| `health_endpoints/_health_endpoints.py` | the `prompt="test from litellm"` pair in `ahealth_check` |

Fix by opening the file, finding where the code moved, and updating the anchor in `apply.sh`.

`branding/layout.tsx` is the other whole-file copy, listed in `manifest.txt` alongside `ui_sso.py`
and covered by the same guard and nightly re-sync.

### Stale whole-file copies

A whole-file copy goes stale on *any* upstream change to that file, while an anchored patch only
trips when the lines it targets move. Upstream commits to the files this fork touches ran at roughly
one a day, so the copies were failing the build far more often than our own additions warranted.
Two files still need to be copies. `ui_sso.py` has 225 changed lines across 24 hunks, mostly one-line
`authentik_client_id` threading, where twenty-two anchors would be more fragile than one copy.
`layout.tsx` restructures the app shell into a column so the legal footer is a real row rather than an
overlay. Everything else is a patch in `branding/apply.sh`.

Prefer adding over patching, and patching over copying. `proxy_server.py` used to be copied here,
17k lines that upstream touches in nearly every commit, and it existed for exactly one route. That
route now lives in `routes.py` and is registered from the startup hook, so the file is untouched. If
a future addition is a route, a callback, or anything registerable at runtime, move it out the same
way instead of growing this directory.

`apply.sh` guards the copies. `baseline.sha256` records the sha256 and the git blob id of upstream's
version the copy was taken from, and the file is checked before being overwritten:

- hash matches our copy: already applied, skip
- hash matches the baseline: safe, apply
- neither: **build fails**, naming the file

In practice you should rarely see that failure, because the merge workflow repairs it first. Its
`Re-sync whole-file copies onto upstream` step runs after the merge and before the push: it fetches
the baseline blob with `git cat-file`, 3-way merges our additions onto upstream's new version with
`git merge-file`, re-runs `rebaseline.sh` and commits the result. Deterministic, not the LLM
resolver used for real merge conflicts, because the base is exact and this is auth code. A genuine
overlap fails the step, so nothing is pushed and the branch stays buildable.

To resolve one by hand:

1. for **every** copy the step named (it reports all of them, not just the first), fetch the
   old baseline blob from `baseline.sha256` and run
   `git merge-file -L ours -L baseline -L upstream aihpi/<copy> <(git cat-file blob <blob>) <upstream path>`
2. resolve the markers, keeping upstream's work and re-adding only ours
3. from a pristine tree (`git checkout -- litellm/`), run `bash aihpi/rebaseline.sh`. It refuses
   to baseline a copy that upstream changed but you did not touch, because that would hide the
   stale copy from the build guard

`rebaseline.sh` refuses to run on a dirty tree, because baselining a patched tree would record our
own output as the baseline and disable the guard permanently.

## When the nightly merge opens an issue

Most conflicts in upstream files are upstream arguing with an older copy of itself: content we merged
from their staging branch that later landed on main in a different form. `resolve_upstream_hunks.py`
takes upstream's side of a hunk only when `git blame` shows every line on our side came from
upstream's own history and no merge-base line has gone missing from our file, so fork work and
deletions are never dropped. Everything else, including the staging commits that never reached main,
goes on to the LLM resolver and then to an issue. Repeat failures comment on the open issue instead
of opening a new one.

The merge also stops, and opens the same issue, when the fork tests fail on the merged tree: a copy
can re-sync without conflicts and still break, as on 2026-12-13 when upstream dropped an import our
lines in `ui_sso.py` used (#262). The tests run in their own job with a read-only token, and only
the push job, on a fresh runner, holds `UPSTREAM_MERGE_TOKEN`, so upstream's code and its
dependencies never run next to that token. The merged commit moves between the jobs as a git bundle.

When upstream moves a directory, git moves our files in it along and reports each as a "file
location" conflict (`AU` in `git status`). The script leaves those alone, binary files included.
Accept the new location with `git add`, then point `branding/apply.sh` and `manifest.txt` at the new
paths. #244 was such a move: `ui/` went to `litellm/ui/` and the Dockerfile to
`litellm/deploy/docker/`.

To finish a merge by hand, merge `upstream/main`, run the script over the conflicted files, resolve
what it leaves, then do the copy re-sync described above. Its tests build a criss-cross merge like
the real one: `python -m pytest aihpi/test_resolve_upstream_hunks.py`

## Why branding is applied where it is

Three independent theming systems, which is why one CSS override was not enough:

- **antd** emits its own `--ant-color-primary` scoped to a generated class, which outranks a `:root`
  rule, and derives hover/active/border from the token. So the colour goes through
  `ConfigProvider`, not CSS.
- **Tremor** reads `@theme` variables in `globals.css`, and Tailwind v4 bakes utilities from those
  values at build time. So the declarations are rewritten in place, not overridden later.
- **Static assets.** The nav logo is served by `/get_image`, so `apply.sh` overwrites the bundled
  `litellm/proxy/logo.png` and `logo_dark.png`, and fails if upstream renames them again.
  The tab icon needs `src/app/favicon.ico` replaced, because Next.js auto-emits a `<link>` from that
  file *ahead* of anything declared in `metadata`.
