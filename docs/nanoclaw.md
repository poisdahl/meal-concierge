# NanoClaw

Connect an existing NanoClaw installation to Meal Concierge on the host.
The household service keeps its data, store login and browser outside disposable
agent containers. NanoClaw receives a connection and the shared skill.

## Install with an AI agent

Send this to Codex, Claude Code or another agent with access to your NanoClaw host:

> Set up Meal Concierge from https://github.com/poisdahl/meal-concierge
> for my existing NanoClaw installation. Follow docs/nanoclaw.md.
> Connect to my existing household if present; otherwise install the latest
> published stable program release using docs/runtime.md#choose-a-program-release.
> Pin its tag to a full commit; do not install main. Identify the host and household. For a new setup,
> ask whether I want to connect Oda, MENY or Mathem, or continue without a store.
> Use my intended trusted NanoClaw group.
> Preserve my data and settings. Verify the running build, tools and skill. If I
> choose a store, help me sign in privately and verify a cart read. If I choose
> no store, show me a menu and its shopping list. Report the release tag and
> running commit.

This connects to the existing household when one is already installed.
For a program update, use the [update prompt](../README.md#update-meal-concierge).
To choose a specific release, use the
[exact-version instructions](../README.md#program-releases-and-exact-versions).

## Requirements

- A working NanoClaw host and container runtime. The template targets NanoClaw
  **2.3.0**, commit `b76fcb3db0236b36a4d50bed02e89eff472d0e67`, using Agent Plugins
  1.0. Check compatibility before using another version.
- A supported [host service and prerequisites](runtime.md#install-and-attach).
- Linux Python **3.12.12** and the [pinned dependencies](../runtime-requirements.txt)
  for the container's architecture. The template does not install them; a macOS
  host's Python binary cannot serve as the container's Linux runtime.
- Containers running with the household service owner's numeric UID. Every
  participant in an attached group shares that authority; use a trusted group.

## Manual setup

### 1. Install or reuse the household service

Follow [Install and attach](runtime.md#install-and-attach). Inspect existing
installations first; connect to the intended household without installing it
again. Keep the checkout and full source commit recorded for future updates.

The service needs a **dedicated socket directory**, containing only
`service.sock` and its empty `service.sock.owner.lock`. Configure this separately
from household state, credentials and browser files. Mount the directory, not
just the socket file, so a connection can survive service restarts. Keep this
directory dedicated for the whole lifetime of the attachment.

### 2. Generate and register the template

From the retained product checkout, use a new output directory:

```sh
python3 clients/nanoclaw.py \
  --output /absolute/new-attachment \
  --python-base /absolute/linux-python-base \
  --site-packages /absolute/locked-venv/lib/python3.12/site-packages \
  --socket-directory /absolute/dedicated-socket-directory
```

Copy the generated `template/` into the existing NanoClaw installation's
`templates/meal-concierge/`. For a new trusted group:

```sh
ncl groups create --template meal-concierge --name 'Meal Concierge' --yes --json
```

Keep the returned group ID. For an existing group, inspect its configuration and
use the installed version's template/restamp procedure; do not create duplicate
groups on repeated setup.

### 3. Add the required mounts

Read the generated `attachment.json`. Append its three `allowlistRoots` to the
host's existing NanoClaw mount allowlist. For each `additionalMounts` entry,
substitute the returned paths in:

```sh
ncl groups config add-mount --id GROUP_ID \
  --host HOST_PATH --container CONTAINER_PATH --ro
```

Preserve other entries and inspect existing destination mounts for conflicts.
Do not mount the whole household, provider tokens, browser endpoint, source
checkout or Docker socket. Restart only the affected group when idle. The native
template supplies the MCP registration and group-private skill; it must not
start another household service.

## Check and first use

In the attached group's actual conversation, ask NanoClaw to load the Meal
Concierge skill and show setup, the selected household/store, store connection
and available recipe sources. Verify that an unrelated group has no attachment.
For a store-free household, ask the group agent for a menu and its shopping
list. If you chose a store, complete [store login](runtime.md#provider-oauth)
on the host, then verify an authenticated cart read from the group.

An empty new local bank is normal. Recipes from your selected, connected store
are available without the optional collection. See
[first use](usage.md) and [adding recipes](recipe-import.md). Installation does
not enable orders, outgoing messages or schedules.

Use the installed skill for text and photo input. PDF input needs a working
native reader in the NanoClaw container: the current template does not include
the standalone PDF fallback helper. If the native reader cannot read the PDF,
report that limit and use another supported client or provide the pages as
images. For cover transfer, the
package includes `bridge/cli.py` beside the MCP bridge; it uses the same mounted
Python runtime, `PYTHONPATH` and `MEAL_CONCIERGE_SOCKET`. `recipes/cover_import`
accepts prepared image bytes through stdin; `recipes/cover_get` requires
`--image-output` with a new explicit filename. Keep encoded image data out of
model text. Attachment display and delivery depend on the group's native chat
adapter; a filename in chat is not a delivered image.

For output PDFs, `bridge/cli.py --delivery-output /new/private/recipes.pdf`
accepts an exact `recipe_delivery` read request on stdin and verifies the exported
attachment. Transfer it through the supported native destination; export alone
is not delivery. This output helper is separate from the PDF input reader above.

The generated attachment does not include a managed email executor or mount host
email credentials. Its email tool explicitly reports `unavailable`. A verified
native email integration can use the shared skill's unmanaged delivery path;
otherwise use an authorized supported chat destination or a client with the
original managed sender. Missing client capability does not resolve a previous
uncertain send and never authorizes sending a duplicate through another route.

## Updates and help

Update the host service through the [runtime procedure](runtime.md#updates-failures-and-recovery).
Regenerate the attachment from the matching product release, apply NanoClaw's
native template restamp procedure and recheck tools and skill in the group.
Preserve household data, store ownership and existing operation records.

Code updates preserve recipes, including collections imported by older
versions. Update the
code before separately requesting
[the latest optional collection](runtime.md#versioned-recipe-package-integration).

After an uncertain cart change, checkout or send, check the original operation
before retrying. Scheduled retries must keep the same occurrence identity.
Configure model authentication through NanoClaw's established provider setup;
Meal Concierge's template does not install or maintain model credentials.
