# Install, update and maintain Meal Concierge

Start with the [shared setup prompt](https://github.com/poisdahl/meal-concierge#set-up-with-your-agent)
or use the README in your source checkout. The steps below cover release selection, host
requirements and how to install or reconnect a managed household.

On a managed host, Meal Concierge runs as a separate service. Your agent connects
to the household that holds its recipes, settings and store login. For a ChatGPT
Dot, use the [foreground installation and store guide](dots.md#install-with-your-dot).

## Choose a program release

For a new installation or a requested program update, use the
[official releases](https://github.com/poisdahl/meal-concierge/releases):

1. Choose the highest published stable program version with a tag of the form
   `vMAJOR.MINOR.PATCH`, comparing the three numbers numerically. Exclude drafts,
   prereleases and `recipes-*` collection releases. Read the selected release's
   notes; the repository's generic “Latest” release may refer to a recipe pack.
2. If the user names a version, select that exact published program release
   instead. If it cannot be found or fetched, report the problem without
   substituting another version or `main`.
3. Resolve its tag to a full commit and retain a clean checkout at that commit,
   outside the household data directory. Record both the tag and commit. Use
   that checkout's installer and matching client builders; consult its host
   guide for version-specific requirements. Keep the selected commit even if
   an older tagged guide still says to obtain “latest main”.

If the target cannot reach GitHub, you can use a checkout supplied for an
**exact release**. Verify its published tag and full commit on a connected
computer and give those values to the installing agent. Set `program_tag` to that tag.
In the supplied checkout, compare both `git rev-parse "refs/tags/${program_tag}^{commit}"` and
`git rev-parse HEAD` with that recorded commit. Check that `git status --porcelain`
is empty. When both hashes and the clean status match, use that checkout and
skip the remote lookup and clone below. If publication or identity is unknown,
report what remains unverified.

For a connected installation, look up the selected tag in the official
repository and record its full commit.
For an annotated tag, use the commit on the line ending in `^{}`. For a
lightweight tag, use the single hash returned. Replace `vMAJOR.MINOR.PATCH`
with the selected published tag.

```sh
program_tag='vMAJOR.MINOR.PATCH'
git ls-remote --exit-code https://github.com/poisdahl/meal-concierge.git \
  "refs/tags/$program_tag" "refs/tags/$program_tag^{}"
```

Clone the same tag into a new directory outside the household data. Choose a
writable path on the intended host.

```sh
source_dir="$HOME/meal-concierge-$program_tag"
git clone --branch "$program_tag" --depth 1 \
  https://github.com/poisdahl/meal-concierge.git "$source_dir"
cd "$source_dir"
git checkout --detach
git rev-parse HEAD
git status --short
```

Continue when `HEAD` equals the full commit recorded above and the status
output is empty. Retain this source directory for client packaging
and maintenance. A commit-specific GitHub source archive is also usable, but
does not carry Git metadata: retain its provenance separately and expect the
[running build](maintenance.md#identifying-the-running-build) to lack a Git commit
and release tag. Prefer the tagged Git checkout so agents can identify the
installed release directly from status.

`install.sh install` and `install.sh update` stage the source they run from.
They do not fetch the latest program or accept a program `--version` flag.
Do not use a plain clone of `main`, `git pull`, or a recipe release as a substitute
for selecting a program release. A development build requires an explicit request
and its own pinned commit. Repeating setup for an existing household retains its
installed version and attaches to it; it does not select a newer release.

## Install and attach

### What you need

- **Linux** with a working user systemd service manager, or **Apple Silicon
  macOS** with a logged-in user's launchd session. Grok uses its
  [cloud setup](grok.md). ChatGPT Dots use the [cloud foreground setup](dots.md).
  Claude Duet uses a [task-local installation and private project checkpoints](duet.md).
  Windows, Intel macOS and WSL are not covered here.
- **Python 3.10+** and **uv** for installation. The installer downloads its own
  Python 3.12.12 and dependencies; you do not manage that environment yourself.
- For browser use: **agent-browser 0.33.1** and **Chrome or non-snap Chromium**.
  The npm adapter may need Node.js 24+. Linux ARM64 needs a distribution Chromium.
  The [Grok guide](grok.md#browser-and-login) covers its native browser option.
- On Ubuntu 23.10 and later and other Linux hosts with
  `kernel.apparmor_restrict_unprivileged_userns=1`, Chrome or Chromium may stop
  at startup with "No usable sandbox". Ubuntu's `/etc/apparmor.d/chrome`
  applies to Google Chrome at `/opt/google/chrome/chrome`. If the installed
  browser uses a different path, check the exact executable by running
  `BROWSER --headless=new --user-data-dir="$(mktemp -d)" --dump-dom about:blank`
  as the service user. `check-browser` checks prerequisites without starting
  a browser session. If the launch reports this error, give the host
  administrator the message and executable path. The administrator can grant
  `userns` through an AppArmor profile for that exact, administrator-controlled
  path. Keep the browser sandbox and host-wide restriction enabled. See the
  per-executable profile option in [Chromium's guide](https://chromium.googlesource.com/chromium/src/+/main/docs/security/apparmor-userns-restrictions.md).
- A separate data directory for each household/store. Additional trusted agents
  should connect to the same installation instead of making copies.

Managed Oda, Mathem and MENY services validate browser dependencies during installation.
For Oda and Mathem, dependency validation is separate from both MCP authorization
and dedicated-browser login; installation does not open a browser or require a
store account session. The [hosted Oda setup on Dots](dots.md#oda-cart-reads)
uses Oda’s official MCP endpoint through an attached ChatGPT plugin.

### 1. Find or create the installation

Before creating anything, inspect known services and household data locations.
From an existing source checkout, you can also check conventional locations:

```sh
./install.sh discover
```

This checks selected and conventional locations only. For an existing healthy
household, retain its version and use `attach`; a repeated setup request is not
an update request. Do not replace another household or an existing service.

For a **new** installation, ask the owner in their language whether to connect
Oda (Norway), MENY (Norway), Mathem (Sweden), or continue without a store.
Use an explicit choice already supplied in the installation request. Keep an
existing household's current store. Connecting an account and placing an order
are separate steps. For a new managed installation, use the selected provider.
When the owner explicitly chooses to skip, use `--provider none --initial-store-choice none`
so a later first-use session can continue directly to household preferences.
For a planning home provisioned before asking, use `--provider none` alone.
For manual installation in a terminal, omit `--provider` to choose from the four
options interactively. An unattended installer requires an explicit provider.

Then [choose a program release](#choose-a-program-release)
and run from its retained checkout, replacing the example household and provider
(`oda`, `mathem` or `meny`), or use the store-free example below:

```sh
./install.sh install --provider oda --household "My household" \
  --agent-browser /absolute/path/to/agent-browser \
  --browser-executable /absolute/path/to/chrome
./install.sh start
./install.sh attach
```

For recipes, menus and ordinary lists without a store or browser:

```sh
./install.sh install --provider none --household "My household"
./install.sh start
./install.sh attach
```

`install` creates the service but leaves it stopped. `start` runs it; `attach`
returns the connection details and skill path. Add these using your
[agent's guide](../README.md#agent-support), then verify the tools from a new
conversation. A successful installation does not log into the store.

Data defaults to `~/.local/share/meal-concierge`. For another home, pass
`--home /absolute/data-home` to **every** command. Distinct installations also
need distinct `--name` and `--code-root` values. Keep program and data paths
separate. If a socket path is too long, choose short durable paths with
`--socket` and `--browser-socket-directory` before installing.

`--uv /absolute/path/to/uv` overrides uv discovery. The installer checks the
adapter version and verifies that the other executable is Chrome or non-snap
Chromium. Use the existing installation's paths when updating; never create a
second service to repair the first. See
[existing installation adoption](runtime-reference.md#existing-installations)
for a deliberate move from a legacy supervisor or Compose layout.

### 2. Connect the store (optional)

For a browser-free household, use `--provider none` with the installation
command above. Skip browser prerequisites and store login. Verify setup, a saved
recipe, a menu and its shopping list instead. Existing installations with a
store keep their current provider and ordering behavior.

To connect the first store later, stop this installation and run:

```sh
./install.sh stop --home /absolute/data-home
./install.sh connect-store --home /absolute/data-home --provider oda
./install.sh start --home /absolute/data-home
```

Use `mathem` or `meny` for those stores. Install the chosen store's browser
prerequisites first and supply its browser paths if needed. The operation keeps
the existing private paths and takes an offline backup. It preserves recipes,
menus, preferences and list additions, and asks for setup review again. It does
not authorize a store account, start the service or order anything. Interrupted
connection must be resumed with the same command before other maintenance;
see [recovery details](runtime-reference.md#first-store-connection).


Follow [store login](#provider-oauth) below. Online recipes from your selected,
connected store are available without importing a local collection. A new local
recipe bank can be empty; this does not mean the installation failed.

### 3. Check the result

In the actual agent conversation, ask to show Meal Concierge setup, the selected
household and store, and available recipes. Confirm the skill and tools load.
Compare the service's running build with the selected release commit using
[build verification](maintenance.md#identifying-the-running-build).
After login, check a recipe/product search and cart read. Report core setup,
store connection and checkout readiness separately. These checks do not place
an order or send email.

## Provider OAuth

For an installer-managed Oda or Mathem household, run this on its host in
the runtime owner's private terminal. Use the household’s actual home.

```sh
./install.sh store-login --home /absolute/data-home
```

Complete authorization in the browser. The installer uses the household's
configured store, program and token directory. Ask the agent to check the
store connection and read the cart. For a deployment managed by another host
or container, follow its private sign-in procedure. For a Dot, follow the
[ChatGPT store connection guide](dots.md#connect-a-store-app-in-chatgpt).

For checkout, also log into the **same account** in the installation's dedicated
browser and check its delivery address and saved payment method. Authorization
of the connection does not log in that browser. MENY uses the dedicated browser
for its whole store connection and requires home delivery and Vipps setup.

On a remote host, have the installing agent provide a private browser/login
handoff. The [headless login instructions](runtime-reference.md#provider-oauth)
explain `--no-browser` and forwarding the local callback port. Do not put
passwords, tokens or callback URLs in chat, or copy cookies from another browser.
Close the visible login browser before the supervised browser reuses its profile.

An older Mathem installation may not yet record browser executables. Before its
next update, follow the preflight and update below; the update records the
requirements without changing the household, OAuth tokens or existing private
browser paths. Log in only after the program update. See
[browser setup details](runtime-reference.md#provider-oauth).

## Updates, failures and recovery

### Update the program

Start with [bounded maintenance](maintenance.md): read only the relevant update
sections, reuse installation details and verify the defined checks rather than
running a full product audit.

The [program update prompt](https://github.com/poisdahl/meal-concierge#update-meal-concierge)
is in the project's README. The procedure below updates the existing service.

[Choose the target program release](#choose-a-program-release) first; use an exact
published version when requested. If the same unmodified build is already running,
verify it and report that no program update is needed. Otherwise retain the target checkout
before stopping anything. While the existing service is still running, validate
the dependencies from that checkout:

```sh
./install.sh check-browser --home /absolute/data-home
```

If discovery fails, install the named requirements and retry with
`--agent-browser /absolute/path` and `--browser-executable /absolute/path`.
Repeat those explicit arguments on `update`; `check-browser` is read-only and does
not save them, open a browser or require store login. For a legacy Mathem browser
upgrade or an explicit browser replacement, run the check and update in the same
host environment. The validated update environment takes precedence and any
missing entries from the existing service `PATH` are retained, so an npm adapter
can keep finding Node without discarding previously available helper locations.

After the check passes, stage the selected program and its dependencies while
the current service is available. Keep the returned exact preparation ID:

```sh
./install.sh prepare-program --home /absolute/data-home
```

Preparation downloads dependencies and rehearses the candidate's normal JSON and
recipe-bank migrations on private disposable copies, without stopping or changing
the installed household. The SQLite copy is coherent within that bank; this is
not a cross-store backup or proof of future external outcomes. A failed download
or compatibility check leaves the existing program available. The receipt binds
the exact staged source/dependency identity and installation baseline. Changed
candidate bytes or an intervening program update require fresh preparation.
If the stopped apply is interrupted, retain its markers and follow the existing
stopped-update recovery procedure from the same pinned checkout.
The rehearsal checks the normal JSON/SQLite migration path, including stored
image references. It does not copy or inspect media bytes, validate browser
sessions, contact a retailer, or certify the household's recipe content.

Inspect active shopping, payment, delivery and email work.
Wait for it to finish and resolve uncertain results before maintenance. For a
native installation, retain the same home and run:

```sh
./install.sh stop --home /absolute/data-home
./install.sh update --home /absolute/data-home --prepared-program PREPARATION_ID
./install.sh start --home /absolute/data-home
./install.sh attach --home /absolute/data-home
```

The prepared update performs no dependency download while stopped. It repeats
the compatibility rehearsal under the existing offline ownership checks, then
makes an offline backup of state and configuration before migration.
It preserves recipes, local edits, favorites, saved menus, settings and existing
login paths. It does not import or refresh the optional collection. Refresh the
client package or skill using your agent's guide and start a new conversation.
Verify the same household and saved data, and compare the
[running build](maintenance.md#identifying-the-running-build) with the target commit.
Selecting an older tag is not a supported shortcut for undoing state migrations;
use the recovery guidance below for an interrupted update.

### Technical status, rollback and retention

The installer verifies each downloaded wheel against the SHA-256 hashes for its
pinned PyPI release. The installation requires a matching wheel for every
dependency on the selected architecture. The prepared identity binds the lock,
installed distributions, interpreter, staged source and runnable bytecode. The
installed Python disables new bytecode writes during ordinary launches. Preparation or final
validation fails when covered bytes change.

An interrupted update resumes the same staged release and verifies the original
backup. The migration process records the migrated household while it owns the
data. An update interrupted under an older installer can finish forward. Missing
pre-update evidence or later changes keep the original backup private and disable
automatic rollback.

Run `./install.sh doctor --home /absolute/data-home` for manager and marker
status, selected and running build identity, verification of installed runtime
files, browser executable availability and socket health. A running core can
report whether email work is pending as a boolean. A down or older core reports
unknown. This command has no log, recipient, message, order or provider fields.

An explicitly stopped installation can use `./install.sh rollback --home
/absolute/data-home` after a completed update with an intact pre-use receipt.
The installer verifies the prior release, backup, configuration and post-update
household bytes. Opening the updated household runtime durably fences rollback
before the first application operation. A changed household, missing legacy
evidence or possible use requires forward recovery with the original journals.
The prior service stays stopped. After an interrupted rollback, repeat the
same command with the original home and backup.

While the owner is stopped, review cleanup with

```sh
./install.sh retention-preview --home /absolute/data-home --older-than-days 30
./install.sh retention-apply --home /absolute/data-home --older-than-days 30 --retention-review REVIEW
```

The returned manifest identifies exact stale preparations, interrupted staging
copies, superseded program releases and duplicate complete backups. Unique
backup contents, including possible-effect journals, retain an exact copy.
Current, previous, recoverable and referenced program files stay protected.
The installer rechecks each candidate, quarantines the reviewed object under
its original filesystem and persists cleanup progress. Retry interrupted cleanup
with the original review ID. Changed candidates require a new preview.

### Recover an interrupted attempt

A timeout does not prove the installer or service stopped. Have the installing
agent inspect the original process and installation before retrying. Keep all
data and login files; do not reinstall, reset the host or delete locks/maintenance
markers to force progress.

An interrupted install/update may need the stopped `update` recovery using the
same source and paths. An interrupted recipe import instead needs inspection of
its report and, once resolved, `import-recipes`. See
[detailed recovery](runtime-reference.md#updates-failures-and-recovery).
Never restore an old backup over a possibly completed order, payment or email;
reconcile the original operation first.

## Versioned recipe package integration

### Add or update the recipe collection

> Synchronize the latest Optional Recipe Collection into my existing Meal
> Concierge installation using the installer’s pack operation in docs/maintenance.md.
> Show the withdrawal preview if any entries, edits or favorites would be removed.
> If there are withdrawals, import only if I approve the whole preview. Tell me
> the imported version and any conflicts.

The same request **adds the collection for the first time or updates it later**.
If you have an older program version, update the program first. This also applies
to installations that received the old `2026-09-06.5` collection automatically:
a code update leaves that collection unchanged until you request an import.

From current source, prepare first while the service stays running. Keep the
`prepared` ID from the JSON output.

```sh
./install.sh prepare-recipes --home /absolute/data-home
```

If preparation reports a nonzero `withdrawals.count`, review the withdrawal
preview's counts and sample of affected entries. Leave the current collection
in place until the owner's approval covers that preview. Confirm the prepared
version and wait for active work to finish before applying the import. Stop a
persistent service through its existing owner, or apply between foreground calls.

Use the returned ID for a preparation without withdrawals.

```sh
./install.sh import-recipes --home /absolute/data-home --prepared PREPARED_ID
```

For approved withdrawals, pass the exact `withdrawals.review` from the
preparation as `WITHDRAWAL_REVIEW`.

```sh
./install.sh import-recipes --home /absolute/data-home --prepared PREPARED_ID --withdrawal-review WITHDRAWAL_REVIEW
```

The installer rejects a missing or stale review digest before applying changes.
If the digest becomes stale, prepare again and check whether the owner's approval
covers the new preview. After a partial import or a lost reply, inspect the
original result before preparing the same intended archive again. Use the new
preview's count and review when retrying. Restart a persistent service through
its existing owner after import exits, when recovery permits.

Preparation reads the publisher-maintained collection descriptor, then verifies
checksum, size, format and installed-runtime compatibility. Ordinary updates
make no GitHub REST API request. Grok and other external hosts retain their
existing execution owner for stop/start. You do not need to find a version number
or edit a configuration file. Import reports its result; review any conflicts before
retrying an incomplete import. Existing collection recipes can advance to the
new publisher version while preserving local edits, favorites and archive state
for records that remain in the collection. Once every incoming record has been
read, an authoritative update permanently deletes same-pack entries absent from
the new release. That deletion includes any local revisions, archive state and
favorite belonging to the removed entry. Other local recipes, collections and
favorites are outside the cleanup. An invalid pack or an interruption before the
complete record pass does not perform absent-entry deletion.

Use `prepare-recipes --recipe-pack /absolute/pack.zip` to reuse a downloaded
archive; it must match the current publisher descriptor. `import-recipes
--prepared ID` is fully offline and rechecks the prepared bytes. It never
silently switches to a newer release. Preparations survive failures for exact
retry; a changed runtime or an intervening different collection update/removal
requires fresh preparation. A network failure leaves the service running: report
the error and any retry time promptly, without polling or silently waiting.
Use the host execution handle and stderr phase/count progress to track a long
operation; if detached, inspect that same execution before retrying. Once an
import has exited (including an error), restore the service through its owner
when no update/recovery marker prevents starting it. Do not claim a partial import
completed. See [preparation and recovery details](runtime-reference.md#versioned-recipe-package-integration).

#### Resolve an explicit local recipe conflict

A `locally_modified` conflict preserves the household's exact recipe. After
reviewing that recipe and the prepared publisher version, choose one disposition
for its reported pack recipe ID and current bank revision:

```sh
./install.sh resolve-recipe-conflict --home /absolute/data-home \
  --prepared PREPARED_ID --pack-recipe-id PACK_RECIPE_ID \
  --expected-revision CURRENT_REVISION --resolution keep_local
```

Use `adopt_publisher` instead to accept the exact verified publisher content.
Run while idle and stopped through the existing owner. The command re-verifies
the prepared archive and binds the disposition to its whole SHA-256 and the
current recipe revision. It preserves the stable recipe ID, previous revisions,
favorites and genuine local status choices. Adopting publisher content otherwise
follows its ready/draft status. It does not change other recipes or household
settings. Retry the same prepared import to finish the collection sync, then
restart through the same owner when recovery markers permit.

`keep_local` accepts that exact local revision for that exact archive, so an
unchanged retry completes without erasing the edit. A new local revision or
different archive conflicts again and needs a new decision. This is a scoped
maintenance receipt, preserved by full installation backups. Private recipe-only
exports omit the receipt; a restored local edit remains intact and asks again
on its next sync. A disposition never overrides authoritative publisher
withdrawals or creates permanent permission to ignore future changes.

For an independently approved **local** collection archive that is not on the
publisher channel, use the applicable reviewed import path for that pack. A
user-selected pack follows the
[local collection procedure](runtime-reference.md#user-selected-collection-packs);
an unpublished candidate for the reserved publisher pack needs its separately
reviewed maintenance path. If a host file transfer caps each file below the
archive size, split it with the
standard-library helper on the source host, transfer the manifest and every
part as files, then reassemble on the destination host:

```sh
python3 recipe_pack_transfer.py split --source /absolute/approved.zip \
  --parts-dir /absolute/transfer-parts --expected-bytes APPROVED_BYTES \
  --expected-sha256 APPROVED_SHA256
# Transfer transfer-parts/pack-transfer.json and every transfer-parts/part-* file.
python3 recipe_pack_transfer.py assemble \
  --manifest /absolute/transfer-parts/pack-transfer.json \
  --output /absolute/inbox/approved.zip --expected-bytes APPROVED_BYTES \
  --expected-sha256 APPROVED_SHA256
```

The expected whole-archive size and SHA-256 must come from the independent
approval, not the transferred manifest. The default parts are 64 MiB, below
Grok Bot's observed 100 MiB `CopyToBox` per-file cap; `--max-part-bytes` can
be lowered for another transport. Reassembly checks part order, size and
digest and the whole archive before exposing the output path. It refuses to
overwrite an existing file. The helper does not import or publish the archive;
after reassembly, use the appropriate read-only pack inspection and stopped
import with the same approved SHA-256. Do not send archive bytes
through model context or publish a private collection to work around a host
transfer limit.

### Remove the recipe collection

> Permanently remove the Optional Recipe Collection from my Meal Concierge
> installation. Preserve every other local recipe and favorite, and reclaim
> storage used only by the collection.

Update an older Meal Concierge runtime first. When the exact installation is
idle, stop it, run the removal, then start it through the same owner:

```sh
./install.sh stop --home /absolute/data-home
./install.sh remove-recipe-collection --home /absolute/data-home
./install.sh start --home /absolute/data-home
```

The removal command is offline: it does not resolve or download a release. It
hard-deletes all bundled entries carrying the collection's fixed internal
identity, including local edits, archive state and favorites on those exact
entries. Other user recipes, other collections and their favorites remain. It
then removes collection assets that no remaining recipe, household-state
snapshot or retained migration backup references, removes the collection's
stored pack metadata and compacts the recipe database. Delivery artifacts and
household history remain. Rerun the same command if storage cleanup was
interrupted; it is idempotent.

## Externally managed hosts

Grok's cloud service uses `--manager external` and its native background
executor; it does not use `start`/`stop`. Follow the [Grok guide](grok.md) for
stopping and starting its exact execution around updates or recipe imports.
Data must remain in persistent storage. For another explicitly managed host,
see [external ownership](runtime-reference.md#externally-managed-hosts).

## Complete private data backup and relocated restore

Ask the installing agent to back up or move the installation. For a manual
backup, stop the service and choose a new private destination:

```sh
./install.sh backup --home /absolute/data-home --backup /absolute/new-backup
```

Restart the service afterward. The backup includes state, recipes, images and
configuration. It does **not** include browser profiles, OAuth tokens or external
credentials outside the state tree; preserve those separately in private storage.

Restore only to a new empty home. Use the
[restore and adoption instructions](runtime-reference.md#complete-private-data-backup-and-relocated-restore)
to reconnect the service without overwriting newer data or reviving old payments.
For removal, stop the exact service and remove its agent/native registration;
keep the data unless you explicitly want it deleted.
