# Hermes

Connect an existing Hermes installation to Meal Concierge on the same host.
The household service runs independently of Hermes conversations.

## Install with an AI agent

Send this to Codex, Claude Code or another agent with access to your Hermes host:

> Set up Meal Concierge from https://github.com/poisdahl/meal-concierge
> for my existing Hermes installation. Follow docs/hermes.md.
> Connect to my existing household if present; otherwise install the latest
> published stable program release using docs/runtime.md#choose-a-program-release.
> Pin its tag to a full commit; do not install main. Identify the host and household. For a new setup,
> ask whether I want to connect Oda, MENY or Mathem, or continue without a store.
> Preserve my data and settings. Verify the running build, tools and skill. If I
> choose a store, help me sign in privately and verify a cart read. If I choose
> no store, show me a menu and its shopping list. Report the release tag and
> running commit.

This connects to the existing household when one is already installed.
For a program update, use the [update prompt](../README.md#update-meal-concierge).
To choose a specific release, use the
[exact-version instructions](../README.md#program-releases-and-exact-versions).

## Requirements

- A working Hermes installation and access to its intended profile configuration.
- A supported [runtime host and prerequisites](runtime.md#install-and-attach).
- The Hermes MCP process must run on that host as the household service owner.
  A separate container or remote execution environment needs an explicit,
  supported attachment arrangement.

## Manual setup

### 1. Install or reuse the household service

Follow [Install and attach](runtime.md#install-and-attach). Inspect existing
installations first; connect to the intended household without installing it
again. Keep the checkout and full source commit recorded for future updates.

From that checkout, obtain the running service's connection details:

```sh
python3 install.py attach --home /absolute/data-home
```

### 2. Configure Hermes MCP

Identify the active Hermes profile's `config.yaml` (normally
`~/.hermes/config.yaml`; profiles or `HERMES_HOME` can change this). Merge an
entry into `mcp_servers`, preserving existing servers. Copy `command`, `args`
and **all** `env` values from `attach`. For example:

```yaml
mcp_servers:
  meal_concierge:
    command: /absolute/program/current/venv/bin/python
    args:
      - -I
      - /absolute/program/current/mcp_server.py
    env:
      MEAL_CONCIERGE_SOCKET: /absolute/data-home/run/service.sock
    timeout: 700
```

Use the returned paths and arguments, not the example values. If `attach`
includes `MEAL_CONCIERGE_EMAIL_CONFIG`, keep it too. The connection launches the
bridge to the existing service. Do not register a second direct Oda or Mathem
client using the same token files. See the
[Hermes MCP configuration](https://github.com/NousResearch/hermes-agent/blob/main/tools/mcp_tool.py).

### 3. Install the shared skill

Link the directory containing the returned `skill` path into the active
profile's `skills/meal-concierge/`. Use the installed `current/skill` path so the
shared instructions and PDF helper stay connected to the private runtime. For
a new skill in the default profile, after checking the destination is unused:

```sh
mkdir -p "$HOME/.hermes/skills"
ln -s /absolute/program/current/skill "$HOME/.hermes/skills/meal-concierge"
```

For another profile, use that profile's actual skills directory. Preserve a
matching existing link; inspect any different copy before replacing it.
Copying only `SKILL.md` omits helpers, and copying the skill away from its
runtime breaks the PDF helper's relative paths. Hermes discovers linked profile
skills from this directory; see its
[skill implementation](https://github.com/NousResearch/hermes-agent/blob/main/tools/skills_tool.py).

## Check and first use

Open a new Hermes session, or use the installed version's normal MCP reload
flow. For a running gateway, apply its normal reload/restart procedure when idle.
Ask Hermes to load the Meal Concierge skill and show setup, the selected
household/store, store connection and available recipe sources.

For a store-free household, ask Hermes to plan a meal and show its shopping list.
If you chose a store, complete [store login](runtime.md#provider-oauth) and verify
an authenticated cart read. A new local bank may be empty. See [first use](usage.md)
and [adding recipes](recipe-import.md).
Installation does not enable orders, outgoing email or schedules.

Only trusted household users should access an attached Hermes chat: the service
uses the host owner's authority, not separate identities for each chat member.

## Updates and help

Use the [update prompt](../README.md#update-meal-concierge) or update the existing service through the [runtime procedure](runtime.md#updates-failures-and-recovery),
then reload Hermes to pick up the linked installed skill.
Check the MCP connection and skill again. Code updates keep existing recipes,
including collections imported by older
versions; update the code before separately requesting
[the latest optional collection](runtime.md#versioned-recipe-package-integration).

After an uncertain cart change, checkout or send, check the original operation
before retrying. For attachment errors, compare the active profile, returned
paths, owner and service status.
