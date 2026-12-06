#!/usr/bin/env python3
"""Native, owner-local installation. No agent registration or provider login side effects."""
from __future__ import annotations
import sys

# The bootstrap can be run by the host Python directly from a published tree.
sys.dont_write_bytecode = True

if sys.version_info < (3, 10):
    raise SystemExit("Meal Concierge installation requires Python 3.10+ on PATH as python3. Install a supported Python and uv, then retry the same command.")

import argparse
from contextlib import contextmanager
from datetime import date, datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import platform
import plistlib
import re
import shutil
import socket
import stat
import subprocess
import time
import tempfile
import uuid
import urllib.error
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parent))
from runtime_ownership import file_lock, ownership, listener_ownership
from browser_prerequisites import discover_browser_paths, executable, browser_launch_settings
from recipe_portable import PUBLISHER_RECIPE_PACK_IDS

SOURCE = Path(__file__).resolve().parent
PYTHON = '3.12.12'
RECIPE_COLLECTION_NAME = 'Optional Recipe Collection'
# Compatibility fields supported by this runtime; artifact identity is resolved
# from the publisher's GitHub releases only when the user requests an import.
RECIPE_PACK = {
    'format': 'meal-concierge-recipes',
    'format_version': 1,
    'kind': 'bundled',
    'recipe_schema_version': 2,
    'normalizer_version': '3',
    'pack_id': PUBLISHER_RECIPE_PACK_IDS[0],
}
MAX_PACK_BYTES = 1024 * 1024 * 1024
RECIPE_PREPARATION_VERSION = 2
RECIPE_CHANNEL_URL = 'https://raw.githubusercontent.com/poisdahl/meal-concierge/recipe-channel/optional-recipes.json'


def progress(message):
    print(message, file=sys.stderr, flush=True)


def open_recipe_url(request):
    try:
        return urllib.request.urlopen(request, timeout=60)
    except urllib.error.HTTPError as exc:
        if exc.code in (403, 429):
            retry = exc.headers.get('Retry-After')
            reset = exc.headers.get('X-RateLimit-Reset')
            detail = f' Retry after {retry} (seconds or HTTP date).' if retry else ''
            if reset and reset.isdigit():
                detail += ' Rate limit resets at ' + datetime.fromtimestamp(int(reset), timezone.utc).isoformat() + '.'
            raise RuntimeError(f'Recipe download/discovery refused (HTTP {exc.code}); possibly rate limited.{detail} '
                               'No automatic retry or service stop. Keep the service running and retry preparation later.') from exc
        raise RuntimeError(f'Recipe download/discovery unavailable (HTTP {exc.code}); keep the service running and retry preparation later.') from exc


def validate_recipe_descriptor(value):
    if not isinstance(value, dict) or any(type(value.get(k)) is not type(v) or value[k] != v for k, v in RECIPE_PACK.items()):
        raise RuntimeError('recipe channel is invalid or requires a newer Meal Concierge runtime')
    version = value.get('pack_version')
    if not isinstance(version, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}', version):
        raise RuntimeError('invalid recipe release version')
    url = f'https://github.com/poisdahl/meal-concierge/releases/download/recipes-{version}/meal-concierge-recipes-{version}.zip'
    if (value.get('url') != url or type(value.get('bytes')) is not int
            or not 0 < value['bytes'] <= MAX_PACK_BYTES
            or not isinstance(value.get('sha256'), str)
            or not re.fullmatch(r'[0-9a-f]{64}', value['sha256'])):
        raise RuntimeError('recipe channel has an invalid digest, size or official URL')
    return {**RECIPE_PACK, 'display_name': RECIPE_COLLECTION_NAME,
            **{k: value[k] for k in ('pack_version', 'url', 'bytes', 'sha256')}}


def latest_recipe_pack():
    """Read the publisher channel, without the end user's GitHub REST quota."""
    request = urllib.request.Request(RECIPE_CHANNEL_URL, headers={'User-Agent': 'meal-concierge', 'Cache-Control': 'no-cache'})
    with open_recipe_url(request) as response:
        payload = response.read(16385)
    if len(payload) > 16384:
        raise RuntimeError('recipe channel descriptor is too large')
    return validate_recipe_descriptor(json.loads(payload))


def published_recipe_pack(token):
    """Publisher-only release discovery; clients use the published channel."""
    releases = []
    page = 1
    while True:
        request = urllib.request.Request(
            f'https://api.github.com/repos/poisdahl/meal-concierge/releases?per_page=100&page={page}',
            headers={'Accept': 'application/vnd.github+json', 'User-Agent': 'meal-concierge',
                     'Authorization': 'Bearer ' + token})
        with open_recipe_url(request) as response:
            batch = json.load(response)
        if not isinstance(batch, list):
            raise RuntimeError('invalid GitHub release listing')
        releases.extend(item for item in batch if not item.get('draft') and not item.get('prerelease')
                        and str(item.get('tag_name', '')).startswith('recipes-'))
        if len(batch) < 100:
            break
        page += 1
    if not releases:
        raise RuntimeError('no published recipe pack found')
    release = max(releases, key=lambda item: item['published_at'])
    tag = release['tag_name']
    version = tag.removeprefix('recipes-')
    name = f'meal-concierge-recipes-{version}.zip'
    assets = [asset for asset in release.get('assets', []) if asset.get('name') == name]
    if len(assets) != 1:
        raise RuntimeError('latest recipe release is missing its archive')
    asset = assets[0]
    digest = asset.get('digest', '')
    url = f'https://github.com/poisdahl/meal-concierge/releases/download/{tag}/{name}'
    if (not isinstance(digest, str) or not re.fullmatch(r'sha256:[0-9a-f]{64}', digest)
            or type(asset.get('size')) is not int or not 0 < asset['size'] <= MAX_PACK_BYTES
            or asset.get('browser_download_url') != url):
        raise RuntimeError('latest recipe release has an invalid digest, size or URL')
    return validate_recipe_descriptor({**RECIPE_PACK, 'display_name': RECIPE_COLLECTION_NAME,
            'pack_version': version, 'bytes': asset['size'],
            'sha256': digest.removeprefix('sha256:'), 'url': url})


def stage_recipe_pack(release, source=None, expected=None):
    """Verify both downloads and local copies against publisher release metadata."""
    expected = latest_recipe_pack() if expected is None else expected
    if not 0 < expected['bytes'] <= MAX_PACK_BYTES:
        raise RuntimeError('release recipe pack exceeds the supported archive size')
    destination = Path(release) / ('recipe-pack-' + uuid.uuid4().hex + '.zip')
    digest = hashlib.sha256()
    size = 0
    last_progress = time.monotonic()
    try:
        if source is None:
            handle = open_recipe_url(expected['url'])
        else:
            descriptor = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            handle = os.fdopen(descriptor, 'rb')
        with handle:
            if source is not None and not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                raise RuntimeError('recipe pack input must be a regular file')
            with destination.open('xb') as output:
                while chunk := handle.read(min(1024 * 1024, expected['bytes'] - size + 1)):
                    size += len(chunk)
                    if size > expected['bytes']:
                        raise RuntimeError('recipe pack is larger than its release descriptor')
                    digest.update(chunk)
                    output.write(chunk)
                    if time.monotonic() - last_progress >= 5:
                        progress(f'Recipe archive: {size}/{expected["bytes"]} bytes received')
                        last_progress = time.monotonic()
        if size != expected['bytes'] or digest.hexdigest() != expected['sha256']:
            raise RuntimeError('recipe pack differs from the selected published artifact')
        destination.chmod(0o400)
        return destination
    except BaseException:
        destination.unlink(missing_ok=True)
        raise


def recipe_pack_command(
    release, action, archive, meta=None, expected=None, *, allow_removals=False, preparation=None,
):
    if action == 'inspect-local':
        code = """import sys,json
sys.path.insert(0,sys.argv[1])
from recipe_portable import inspect_local_archive
report = inspect_local_archive(sys.argv[2],reserved_pack_ids=tuple(json.loads(sys.argv[3])))
meta = json.loads(sys.argv[4])
if meta is not None:
    from recipe_portable import withdrawal_preview
    with open(meta['paths']['config'], encoding='utf-8') as settings:
        report['withdrawals'] = withdrawal_preview(sys.argv[2],meta['paths']['state'],json.load(settings)['household'],report)
print(json.dumps(report))
"""
        args = [
            release / 'venv/bin/python', '-I', '-B', '-c', code, release, archive,
            json.dumps([RECIPE_PACK['pack_id']]), json.dumps(meta),
        ]
        result = subprocess.run([str(x) for x in args], capture_output=True, text=True)
        if result.returncode != 0:
            detail = (result.stdout or result.stderr).strip()[:2000]
            raise RuntimeError(f'recipe pack inspection failed ({result.returncode}): {detail}')
        return json.loads(result.stdout)
    expected = latest_recipe_pack() if expected is None else expected
    code = """import sys,json
sys.path.insert(0,sys.argv[1])
import install
from install import RECIPE_PACK
from recipe_portable import preflight_archive
expected=json.loads(sys.argv[3])
if json.loads(sys.argv[4]) and getattr(install, 'RECIPE_PREPARATION_VERSION', 0) != 2:
    raise RuntimeError('update the installed Meal Concierge runtime before preparing recipes')
if expected.get('kind') == 'bundled' and expected.get('normalizer_version') != RECIPE_PACK['normalizer_version']:
    raise RuntimeError('official recipe pack requires a different installed runtime normalizer')
report = preflight_archive(sys.argv[2],expected)
if json.loads(sys.argv[4]):
    from recipe_portable import withdrawal_preview
    meta=json.loads(sys.argv[5])
    with open(meta['paths']['config'], encoding='utf-8') as settings:
        report['withdrawals']=withdrawal_preview(sys.argv[2],meta['paths']['state'],json.load(settings)['household'],expected)
print(json.dumps(report))
"""
    args = [release / 'venv/bin/python', '-I', '-B', '-c', code, release, archive, json.dumps(expected), json.dumps(action == 'prepare'), json.dumps(meta)]
    if action == 'apply':
        # The applying process owns its locks itself. Killing this installer
        # cannot release ownership while its surviving child still writes.
        code = """import sys,json
from pathlib import Path
sys.path.insert(0,sys.argv[1])
import install
from install import RECIPE_PACK,apply_recipe_pack
if getattr(install,'RECIPE_PREPARATION_VERSION',0) != 2:
    raise RuntimeError('update the installed runtime before applying a collection with withdrawal review')
expected=json.loads(sys.argv[4])
if expected.get('kind') == 'bundled' and expected.get('normalizer_version') != RECIPE_PACK['normalizer_version']:
    raise RuntimeError('official recipe pack requires a different installed runtime normalizer')
extra = {'preparation': json.loads(sys.argv[6])} if len(sys.argv) > 6 else {}
apply_recipe_pack(Path(sys.argv[2]),json.loads(sys.argv[3]),expected,allow_removals=json.loads(sys.argv[5]),**extra)
"""
        args = [release / 'venv/bin/python', '-I', '-B', '-c', code, release, archive,
                json.dumps(meta), json.dumps(expected), json.dumps(allow_removals)]
        if preparation is not None:
            args.append(json.dumps(preparation))
    # Keep phase/count progress visible while preserving the child's JSON stdout.
    result = subprocess.run([str(x) for x in args], stdout=subprocess.PIPE,
                            stderr=None if action == 'apply' else subprocess.PIPE, text=True)
    if result.returncode not in ({0, 2} if action == 'apply' else {0}):
        detail = (result.stdout or result.stderr or 'see error output above').strip()[:2000]
        raise RuntimeError(f'recipe pack {action} failed ({result.returncode}): {detail}')
    return json.loads(result.stdout)


def recipe_collection_remove_command(release, meta):
    code = "import sys,json; sys.path.insert(0,sys.argv[1]); from install import remove_recipe_collection; remove_recipe_collection(json.loads(sys.argv[2]))"
    result = subprocess.run(
        [str(release / 'venv/bin/python'), '-I', '-B', '-c', code, str(release), json.dumps(meta)],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        detail = (result.stdout or result.stderr).strip()[:2000]
        raise RuntimeError(
            f'recipe collection removal failed ({result.returncode}): {detail}. '
            'Update Meal Concierge, then rerun remove-recipe-collection.'
        )
    return json.loads(result.stdout)


def local_recipe_collection_remove_command(release, meta, expected):
    code = "import sys,json; sys.path.insert(0,sys.argv[1]); from install import remove_recipe_pack; remove_recipe_pack(json.loads(sys.argv[2]),json.loads(sys.argv[3]))"
    result = subprocess.run(
        [str(release / 'venv/bin/python'), '-I', '-B', '-c', code, str(release),
         json.dumps(meta), json.dumps(expected)],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        detail = (result.stdout or result.stderr).strip()[:2000]
        raise RuntimeError(
            f'local recipe collection removal failed ({result.returncode}): {detail}. '
            'Update Meal Concierge, then rerun remove-recipe-pack with the same ZIP and SHA-256.'
        )
    return json.loads(result.stdout)


def collection_generation(meta):
    path = Path(meta['paths']['state']) / 'recipe-collection-update.json'
    return json.loads(path.read_text()) if path.exists() else None


def advance_collection_generation(meta, digest=None):
    path = Path(meta['paths']['state']) / 'recipe-collection-update.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json(path, {'pack_id': RECIPE_PACK['pack_id'], 'sha256': digest,
                      'action': 'apply' if digest else 'remove', 'generation': uuid.uuid4().hex})
    # Persist the attempt marker before any SQLite changes can become durable.
    with path.open('rb') as marker:
        os.fsync(marker.fileno())
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def prepare_recipes(home, meta, source=None):
    progress('Checking the published recipe collection; the service may stay running.')
    baseline = collection_generation(meta)
    expected = latest_recipe_pack()
    release = Path(meta['release'])
    root = home / 'recipe-preparations'
    root.mkdir(mode=0o700, exist_ok=True)
    destination = root / expected['sha256']
    progress(f'Preparing collection {expected["pack_version"]} ({expected["bytes"]} bytes).')
    with tempfile.TemporaryDirectory(prefix='.prepare-', dir=root) as temporary:
        # A previous failed/finished preparation can reuse its exact verified ZIP.
        cached = destination / 'archive.zip'
        archive = stage_recipe_pack(temporary, source if source is not None else (cached if cached.exists() else None), expected)
        progress('Verifying the complete archive and installed runtime compatibility.')
        report = recipe_pack_command(release, 'prepare', archive, expected=expected, meta=meta)
        if baseline != collection_generation(meta):
            raise RuntimeError('collection changed during preparation; repeat the preview')
        receipt = {'format': RECIPE_PREPARATION_VERSION, 'expected': expected,
                   'release': str(release), 'state': str(Path(meta['paths']['state']).resolve()),
                   'baseline': baseline, 'withdrawal_review': report['withdrawals']['review'], 'prepared_at': datetime.now(timezone.utc).isoformat()}
        destination.mkdir(mode=0o700, exist_ok=True)
        os.replace(archive, cached)
        write_json(destination / 'receipt.json', receipt)
    withdrawals = report['withdrawals']
    if withdrawals['count']:
        next_step = ('Review the withdrawals with the owner before importing. When approved and idle, run '
                     'import-recipes --prepared with this ID and --withdrawal-review with withdrawals.review.')
    else:
        next_step = 'When idle, run import-recipes --prepared with this ID.'
    next_step += ' If a persistent service owns the household, stop it before import and restart it through the same owner afterward.'
    return {'status': 'prepared', 'prepared': expected['sha256'], 'pack_version': expected['pack_version'],
            'sha256': expected['sha256'], 'records_count': report['records_count'],
            'prepared_at': receipt['prepared_at'], 'withdrawals': withdrawals, 'service_stop_required': False,
            'next': next_step}


def read_preparation(home, meta, identifier):
    if not re.fullmatch(r'[0-9a-f]{64}', identifier):
        raise RuntimeError('--prepared must be the exact ID returned by prepare-recipes')
    directory = home / 'recipe-preparations' / identifier
    path = directory / 'receipt.json'
    with path.open('rb') as source:
        data = source.read(16385)
    if len(data) > 16384:
        raise RuntimeError('invalid recipe preparation receipt')
    receipt = json.loads(data)
    expected = validate_recipe_descriptor(receipt['expected'])
    if (receipt.get('format') != RECIPE_PREPARATION_VERSION or expected['sha256'] != identifier
            or receipt.get('release') != str(meta['release'])
            or receipt.get('state') != str(Path(meta['paths']['state']).resolve())
            or 'baseline' not in receipt):
        raise RuntimeError('recipe preparation changed or belongs to a different runtime/installation; prepare again before stopping')
    return directory / 'archive.zip', expected, receipt


def apply_recipe_pack(archive, meta, expected, *, allow_removals=False, preparation=None):
    """Installed-runtime child entry point; no parent-owned lifetime locks."""
    from recipe_portable import apply_archive, withdrawal_preview
    with offline(meta):
        settings = json.loads(Path(meta['paths']['config']).read_text())
        review = withdrawal_preview(archive, meta['paths']['state'], settings['household'], expected)
        consent = (preparation or {}).get('withdrawal_consent')
        if (review['count'] or consent is not None) and (consent != review['review']
                or (preparation or {}).get('withdrawal_review') != review['review']):
            raise RuntimeError('collection withdrawals require a current preview and --withdrawal-review matching that preview')
        if expected.get('kind') == 'bundled':
            current = collection_generation(meta)
            if (preparation is not None and current != preparation['baseline']
                    and not (current and current.get('action') == 'apply'
                             and current.get('pack_id') == expected['pack_id']
                             and current.get('sha256') == expected['sha256'])):
                raise RuntimeError('collection changed after preparation; prepare again before stopping, or retry its exact current artifact')
            advance_collection_generation(meta, expected['sha256'])
        settings = json.loads(Path(meta['paths']['config']).read_text())
        last = [time.monotonic()]
        def report_progress(done, total):
            if done == 0 or done == total or time.monotonic() - last[0] >= 5:
                progress(f'Importing recipes: {done}/{total}')
                last[0] = time.monotonic()
        report = apply_archive(
            archive, Path(meta['paths']['state']), settings['household'], expected,
            allow_removals=allow_removals,
            progress=report_progress,
        )
        print(json.dumps(report))
    if report['status'] != 'complete':
        raise SystemExit(2)


def resolve_recipe_conflict(meta, prepared, recipe_id, expected_revision, disposition):
    """Installed-runtime entry: exact prepared publisher archive, stopped owner."""
    from recipe_portable import resolve_archive_conflict
    home = Path(meta['home'])
    with offline(meta):
        archive, expected, receipt = read_preparation(home, meta, prepared)
        current = collection_generation(meta)
        if (current != receipt['baseline'] and not (current and current.get('action') == 'apply'
                and current.get('pack_id') == expected['pack_id'] and current.get('sha256') == expected['sha256'])):
            raise RuntimeError('collection changed after preparation; prepare the exact archive again')
        # Like import, bind the attempted collection generation before mutation.
        # A failed disposition remains a reported, conservative maintenance attempt.
        advance_collection_generation(meta, expected['sha256'])
        settings = json.loads(Path(meta['paths']['config']).read_text())
        return resolve_archive_conflict(archive, meta['paths']['state'], settings['household'], expected,
            pack_recipe_id=recipe_id, expected_revision=expected_revision, disposition=disposition)


def recipe_conflict_command(release, meta, prepared, recipe_id, expected_revision, disposition):
    code = "import sys,json; sys.path.insert(0,sys.argv[1]); from install import resolve_recipe_conflict; print(json.dumps(resolve_recipe_conflict(*json.loads(sys.argv[2]))))"
    result = subprocess.run([str(release / 'venv/bin/python'), '-I', '-B', '-c', code, str(release),
                             json.dumps([meta, prepared, recipe_id, expected_revision, disposition])],
                            capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError('recipe conflict resolution failed: ' + (result.stderr or result.stdout).strip()[-1500:])
    return json.loads(result.stdout)


def remove_recipe_collection(meta):
    """Installed-runtime child entry point; no release lookup or download."""
    from recipe_portable import remove_collection
    with offline(meta):
        advance_collection_generation(meta)
        settings = json.loads(Path(meta['paths']['config']).read_text())
        report = remove_collection(
            Path(meta['paths']['state']),
            settings['household'],
            {**RECIPE_PACK, 'display_name': RECIPE_COLLECTION_NAME},
        )
        print(json.dumps(report))


def remove_recipe_pack(meta, expected):
    """Installed-runtime child entry point for one inspected local collection."""
    from recipe_portable import LOCAL_PACK_KIND, remove_collection
    if not isinstance(expected, dict) or expected.get('kind') != LOCAL_PACK_KIND:
        raise RuntimeError('remove-recipe-pack requires an inspected local collection')
    with offline(meta):
        settings = json.loads(Path(meta['paths']['config']).read_text())
        report = remove_collection(
            Path(meta['paths']['state']), settings['household'], expected,
        )
        print(json.dumps(report))


def run(*args, **kwargs):
    return subprocess.run([str(x) for x in args], check=True, **kwargs)


def write_json(path, value):
    from core import _atomic_json
    _atomic_json(Path(path), value)


def browser_paths(args, provider, existing=None, *, runtime_path=None):
    """Discover and validate the same browser prerequisites for every store."""
    if provider == 'none':
        return {}
    try:
        return discover_browser_paths(
            args.agent_browser, args.browser_executable, existing,
            runtime_path=runtime_path,
        )
    except (RuntimeError, OSError, UnicodeError, subprocess.SubprocessError) as exc:
        label = {'oda': 'Oda', 'mathem': 'Mathem', 'meny': 'MENY'}.get(provider, provider)
        raise RuntimeError(
            f'{label} browser prerequisites are not ready: {exc}. '
            'Install agent-browser@0.33.1 and non-snap Chrome/Chromium, then retry '
            'with --agent-browser and --browser-executable if discovery cannot find them. '
            'This check does not require store login.'
        ) from exc


def merged_runtime_path(stored, current):
    """Prefer validated update-host tools without dropping old service paths."""
    stored = stored if stored is not None else os.defpath
    entries = set(current.split(os.pathsep))
    additions = []
    for entry in stored.split(os.pathsep):
        if entry not in entries:
            entries.add(entry)
            additions.append(entry)
    return os.pathsep.join([current, *additions]) if additions else current


def configured_provider(settings):
    provider = str(settings.get('provider') or 'oda').casefold()
    if provider not in {'none', 'oda', 'meny', 'mathem'}:
        raise RuntimeError('provider must be none, oda, meny or mathem')
    return provider


CHATGPT_PLUGIN_ID = r'plugin_[A-Za-z0-9_-]{1,120}'


def chatgpt_plugin_id(value):
    if not isinstance(value, str):
        return None
    if re.fullmatch(CHATGPT_PLUGIN_ID, value):
        return value
    link = re.fullmatch(r'https://chatgpt\.com/plugins/(' + CHATGPT_PLUGIN_ID + r')/?(?:\?directoryTab=personal)?', value)
    if link:
        return link.group(1)

    # Personal plugin details copied by the desktop app identify the attached
    # entry in pluginName. The dev UUID in the route identifies its UI page.
    desktop = re.fullmatch(
        r'app://-/plugins/dev-(?:[0-9a-f]{32}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})'
        r'@created-by-me-remote\?([A-Za-z0-9_=&-]{1,256})', value)
    if not desktop:
        return None
    fields = desktop.group(1).split('&')
    if len(fields) != 4:
        return None
    fixed = {'directoryTab=personal', 'remoteMarketplaceName=created-by-me-remote', 'hostId=local'}
    entry = set(fields) - fixed
    if len(entry) != 1 or not fixed.issubset(fields):
        return None
    name = re.fullmatch(r'pluginName=(plugin_asdk_app_[0-9a-f]{32})', entry.pop())
    return name[1] if name else None


def oda_plugin_argument(value):
    plugin = chatgpt_plugin_id(value)
    if plugin is not None:
        return plugin
    raise argparse.ArgumentTypeError('use the exact Oda plugin ID or its ChatGPT plugin details link')


def hosted_oda_plugin(meta, settings):
    plugin = settings.get('hosted_oda_plugin')
    if plugin != meta.get('hosted_oda_plugin') or (plugin is not None and (
        configured_provider(settings) != 'oda' or meta['manager'] != 'external'
        or not isinstance(plugin, str) or not re.fullmatch(CHATGPT_PLUGIN_ID, plugin)
    )):
        raise RuntimeError('original hosted Oda installation binding changed')
    return plugin


def native_manager():
    if platform.system() == 'Linux':
        run('systemctl', '--user', 'show-environment', stdout=subprocess.DEVNULL)
        return 'systemd'
    if platform.system() == 'Darwin' and platform.machine() == 'arm64':
        run('launchctl', 'print', f'gui/{os.getuid()}', stdout=subprocess.DEVNULL)
        return 'launchd'
    raise RuntimeError('requires Linux/user-systemd or Apple Silicon macOS/launchd')


def unit_path(manager, name):
    if manager == 'systemd':
        return Path(os.environ.get('XDG_CONFIG_HOME', str(Path.home() / '.config'))) / 'systemd/user' / (name + '.service')
    return Path.home() / 'Library/LaunchAgents' / (name + '.plist')


def active(meta):
    if meta['manager'] == 'external':
        raise RuntimeError('inspect the external execution owner; use ownership checks for offline work')
    if meta['manager'] == 'systemd':
        result = subprocess.run(['systemctl', '--user', 'is-active', meta['name'] + '.service'], capture_output=True, text=True)
        return result.stdout.strip() not in {'inactive', 'failed', 'unknown'}
    return subprocess.run(['launchctl', 'print', f"gui/{os.getuid()}/{meta['name']}"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0


def assert_stopped(meta):
    if meta['manager'] == 'external':
        # Readiness is an ownership operation, not a read-only status probe.
        with data_ownership(meta):
            return
    if active(meta):
        raise RuntimeError('service owner is active; use the explicit stop command before offline backup/update')


def service_args(meta, release=None):
    root = Path(release or meta['code_root'])
    result = [str(root / 'venv/bin/python'), '-I', '-B', str(root / 'service.py')]
    for key, value in meta['paths'].items():
        result += ['--' + key.replace('_', '-'), value]
    for key, value in meta.get("browser_launch", {}).items():
        result += ["--browser-" + key, value]
    return result


def health(meta, *, diagnostics=False):
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(2)
        client.connect(meta['paths']['socket'])
        operation = 'maintenance_health' if diagnostics else 'health'
        client.sendall((json.dumps({'operation': operation, 'contract': 1}) + '\n').encode())
        data = b''
        while b'\n' not in data and len(data) <= 2 * 1024 * 1024:
            chunk = client.recv(65536)
            if not chunk:
                break
            data += chunk
    value = json.loads(data)
    if value.get('ok') is not True or value.get('contract') != 1:
        raise RuntimeError('incompatible service; update the stopped core before attachment')
    if not isinstance(value.get('result'), dict):
        raise RuntimeError('service returned incompatible health data')
    return value['result']


def selected_identity(meta):
    release = meta.get('release')
    if not release:
        return None
    from build_identity import read
    build = read(release)
    if build.get('installed_runtime_sha256') is None and not meta.get('runtime_identity'):
        return None  # Existing installations predate verified artifact reporting.
    if (not meta.get('code_root') or (Path(meta['code_root']) / 'current').resolve() != Path(release).resolve()):
        raise RuntimeError('current program differs from the installation manifest; inspect doctor')
    selected = candidate_identity(Path(release))
    expected = meta.get('runtime_identity')
    if expected and any(selected[k] != v for k,v in expected.items()):
        raise RuntimeError('selected build differs from the completed installation; inspect doctor')
    return selected


def verify_serving(meta, selected):
    result = health(meta, diagnostics=bool(selected))
    if selected and any(selected[key] != result.get(key) for key in ('installed_runtime_sha256', 'source_sha256')):
        raise RuntimeError('serving process differs from the selected release; inspect doctor')
    return result


def lifecycle(meta, action):
    if meta['manager'] == 'external':
        if action != 'run':
            raise RuntimeError('external lifecycle: use run in the native background executor; stop/reconcile that exact execution before running again')
        home = Path(meta['home'])
        if not (home / 'runtime.json').exists() or (home / 'pending-install.json').exists() or (home / 'maintenance.json').exists():
            raise RuntimeError('external run requires a completed installation; recover the stopped installation first')
        # The caller keeps the installer lock while this foreground child runs.
        # The child also owns state/listener locks if its parent is interrupted.
        selected_identity(meta)
        env = {**os.environ, 'PATH': meta['runtime_path'], 'PYTHONNOUSERSITE': '1'}
        run(*service_args(meta, meta['release']), env=env)
        return
    if action == 'run':
        raise RuntimeError('run is only for an externally managed installation; use the native start command')
    if action in {'start', 'restart'} and (Path(meta['home']) / 'maintenance.json').exists():
        raise RuntimeError('incomplete migration/update; retry the stopped update or recover offline before starting')
    if action == 'restart':
        lifecycle(meta, 'stop')
        lifecycle(meta, 'start')
        return
    selected = selected_identity(meta) if action == 'start' else None
    if meta['manager'] == 'systemd':
        run('systemctl', '--user', action, meta['name'] + '.service')
    elif action == 'stop':
        if active(meta):
            run('launchctl', 'bootout', f"gui/{os.getuid()}/{meta['name']}")
    elif not active(meta):
        run('launchctl', 'bootstrap', f'gui/{os.getuid()}', meta['unit'])
    if action == 'start':
        deadline = time.monotonic() + 20
        while True:
            try:
                verify_serving(meta, selected)
                return
            except (OSError, ValueError):
                if time.monotonic() >= deadline:
                    raise RuntimeError("service did not become ready; run doctor for technical status")
                time.sleep(.1)
    else:
        # launchd bootout can return before process exit; never take over early.
        deadline = time.monotonic() + 30
        while True:
            try:
                with offline(meta):
                    return
            except RuntimeError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(.1)


@contextmanager
def offline(meta):
    if meta['manager'] != 'external':
        assert_stopped(meta)
    with data_ownership(meta):
        yield


@contextmanager
def data_ownership(meta):
    p = meta['paths']
    with ownership(p['state'], p.get('browser_profile'), p.get('browser_home'), p.get('browser_socket_directory')), listener_ownership(p['socket']):
        yield


def copy_data(source, target):
    """Offline full-tree copy, including WAL, snapshots and assets. Never follow links."""
    source, target = Path(source), Path(target)
    if not source.is_dir() or source.is_symlink():
        raise RuntimeError('data source must be an existing regular directory')
    for root, dirs, files in os.walk(source, followlinks=False):
        for name in dirs + files:
            path = Path(root) / name
            if path.is_symlink() or not (path.is_file() or path.is_dir()):
                raise RuntimeError('data backup requires regular files/directories; relocate linked assets explicitly first')
    shutil.copytree(source, target)


def sync_backup_tree(destination):
    for root, _directories, files in os.walk(destination, topdown=False):
        for name in files:
            descriptor = os.open(Path(root) / name, os.O_RDONLY | os.O_NOFOLLOW)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        descriptor = os.open(root, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    # backup() can create several missing parent directories as well.
    for directory in destination.parents:
        descriptor = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def backup(meta, destination):
    destination = Path(destination).resolve()
    state = Path(meta['paths']['state']).resolve()
    if destination == state or destination.is_relative_to(state):
        raise RuntimeError('backup must be outside the state directory')
    if meta.get('code_root'):
        code = Path(meta['code_root']).resolve()
        if destination == code or destination.is_relative_to(code):
            raise RuntimeError('backup must be outside replaceable program files')
    destination.mkdir(mode=0o700, parents=True, exist_ok=False)
    copy_data(state, destination / 'state')
    shutil.copyfile(meta['paths']['config'], destination / 'config.json')
    write_json(destination / 'backup.json', {'format': 1, 'complete': True, 'release': meta.get('release'), 'note': 'Private offline state/config backup; no credentials or browser session. Restore only to empty state; reconcile later external outcomes.'})
    return str(destination)


def history_maintenance(meta, action, preview=None, destination=None):
    """Run in the installed interpreter; the writer holds its own lifetime locks."""
    from core import _atomic_json
    import history_retention as history

    path = Path(meta['paths']['state']) / 'state.json'

    def load():
        value = json.loads(path.read_text())
        # Reject non-finite JSON and unsupported state before making a backup.
        history.canonical(value)
        return value

    def report(plan):
        return {key: plan[key] for key in ('preview', 'as_of_date', 'retention_weeks',
                'cutoff_date', 'eligible_records', 'retained_records')}

    if action == 'history-preview':
        return report(history.plan(load()))
    if destination is None and action != 'history-rebaseline':
        raise RuntimeError('--backup is required for history archive/recovery')
    destination = Path(destination).resolve() if destination is not None else None
    with offline(meta), file_lock(path.parent / 'state.lock'):
        state = load()
        if action == 'history-rebaseline':
            state.pop(history.CLOCKS, None)
            history.track_changes(state)
            _atomic_json(path, state)
            return {'rebaselined': True, 'history_removed': False}
        if action == 'history-restore':
            document = json.loads((destination / 'history-archive.json').read_text())
            original = json.loads((destination / 'state/state.json').read_text())
            original_plan = history.plan(original, today=date.fromisoformat(document['preview']['as_of_date']))
            if history.archive(original, original_plan) != document:
                raise RuntimeError('history archive differs from its complete backup; nothing restored')
            restored = history.recover(state, document)
            _atomic_json(path, restored)
            return {'restored': True, 'archive': str(destination / 'history-archive.json'),
                    'external_journals_changed': False}
        planned = history.plan(state)
        if not preview or planned['preview'] != preview:
            raise RuntimeError('history preview is stale; inspect a fresh history-preview before archiving')
        if not planned['eligible_records']:
            return {**report(planned), 'archived': False}
        after = history.compact(state, planned)
        document = history.archive(state, planned)
        backup(meta, destination)
        if json.loads((destination / 'state/state.json').read_text()) != state:
            raise RuntimeError('history backup differs from the previewed state; nothing archived')
        archive_path = destination / 'history-archive.json'
        _atomic_json(archive_path, document)
        if json.loads(archive_path.read_text()) != document:
            raise RuntimeError('history archive verification failed; nothing archived')
        sync_backup_tree(destination)
        _atomic_json(path, after)
        return {**report(planned), 'archived': True, 'archive': str(archive_path)}


def history_command(meta, action, preview=None, destination=None):
    release = Path(meta['release'])
    if not (release / 'history_retention.py').is_file():
        raise RuntimeError('update the installed runtime before history maintenance')
    code = "import sys,json; sys.path.insert(0,sys.argv[1]); from install import history_maintenance; print(json.dumps(history_maintenance(*json.loads(sys.argv[2]))))"
    result = subprocess.run([str(release / 'venv/bin/python'), '-I', '-B', '-c', code,
                             str(release), json.dumps([meta, action, preview, str(destination) if destination else None])],
                            capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError('history maintenance failed: ' + (result.stderr or result.stdout).strip()[-2000:])
    return json.loads(result.stdout)


def configure_installed_bytecode(release):
    # Every supported launcher uses this wheel-locked venv. Its site startup
    # prevents ordinary imports from creating new runnable cache files after
    # qualification, including direct invocations that omit interpreter -B.
    run(release / 'venv/bin/python', '-I', '-B', '-c',
        "import pathlib,sys,sysconfig; p=pathlib.Path(sysconfig.get_path('purelib')); "
        "assert p.resolve().is_relative_to(pathlib.Path(sys.prefix).resolve()); "
        "(p/'000-meal-concierge-bytecode.pth').write_text('import sys; sys.dont_write_bytecode = True\\n')")


def stage_release(code_root, uv_binary=None):
    from build_identity import DOT_FILES, create, MANIFEST
    uv = executable(uv_binary, ['uv'], 'uv')
    release = code_root / ('release-' + uuid.uuid4().hex)
    release.mkdir(parents=True, mode=0o700)
    marker = release / '.program-staging.json'
    write_json(marker, {'format': 1, 'release': release.name, 'purpose': 'staging'})
    for path in SOURCE.glob('*.py'):
        shutil.copyfile(path, release / path.name)
    shutil.copyfile(SOURCE / 'runtime-requirements.txt', release / 'runtime-requirements.txt')
    shutil.copytree(SOURCE / 'skill', release / 'skill')
    for name, files in DOT_FILES.items():
        (release / name).mkdir()
        for filename in files:
            source = SOURCE / name / filename
            if source.parent.is_symlink() or not stat.S_ISREG(source.lstat().st_mode):
                raise RuntimeError('stage the original regular Dot package files from the selected checkout')
            shutil.copyfile(source, release / name / filename)
    run(uv, '--no-config', 'venv', '--python', PYTHON, release / 'venv')
    wheelhouse = SOURCE / 'wheels'
    wheel_links = ('--find-links', wheelhouse) if wheelhouse.is_dir() else ()
    run(uv, '--no-config', 'pip', 'sync', '--link-mode', 'copy', '--require-hashes', '--only-binary', ':all:',
        *wheel_links, '--python', release / 'venv/bin/python', release / 'runtime-requirements.txt')
    configure_installed_bytecode(release)
    # Check both versions AND the actual loaded modules inside this private venv.
    run(release / 'venv/bin/python', '-I', '-B', '-c', "import sys,importlib.metadata as m,pathlib,mcp,mcp.types; assert sys.version_info[:3]==(3,12,12); assert m.version('mcp')==m.version('mcp-types')=='2.2.0'; assert all(pathlib.Path(x.__file__).is_relative_to(sys.prefix) for x in [mcp,mcp.types]); print('runtime:',sys.version.split()[0],m.version('mcp'),m.version('mcp-types'),mcp.__file__,mcp.types.__file__)")
    # The Dot loads both retailer adapters on demand after discovery.
    run(release / 'venv/bin/python', '-I', '-B', '-c',
        "import pathlib, sys; sys.path.insert(0, sys.argv[1]); import hosted_oda_cart; "
        "from clients import dots_session; assert pathlib.Path(dots_session.__file__).parent.parent == pathlib.Path(sys.argv[1])", release)
    write_json(release / MANIFEST, create(SOURCE, release, PYTHON))
    marker.unlink()
    return release


def migrate(release, meta):
    code = "import sys,json; sys.path.insert(0,sys.argv[1]); from install import migrate_owned; migrate_owned(json.loads(sys.argv[2]))"
    run(release / 'venv/bin/python', '-I', '-B', '-c', code, release, json.dumps(meta))


def migrate_owned(meta):
    from core import StateStore
    from service import config
    from recipes import RecipeStore
    with data_ownership(meta):
        operation_id = meta.get('_migration_operation')
        if operation_id:
            from runtime_rollback import state_fingerprint
            pending = Path(meta['home']) / 'pending-install.json'
            record = bounded_json(pending, 8 * 1024 * 1024)
            operation = record['update_operation']
            if operation['id'] != operation_id or operation['phase'] != 'prepared':
                raise RuntimeError('interrupted migration operation changed')
            state_path = Path(meta['paths']['state'])
            if operation['prior_identity'] is not None and state_fingerprint(state_path) != operation['before_state_sha256']:
                # Uncertified changes appeared since the preimage was taken.
                # Migrate forward without making an old household restorable.
                operation['prior_identity'] = None
                write_json(pending, record)
        state = StateStore(Path(meta['paths']['state']), config(Path(meta['paths']['config'])))
        RecipeStore(state.directory / 'recipes.sqlite3', str(state.config['household'])).search(limit=1)
        if operation_id:
            operation.update(phase='migrated', after_state_sha256=state_fingerprint(state.directory))
            write_json(pending, record)



def program_preflight_owned(meta):
    """Rehearse the candidate's normal migrations on disposable coherent store copies."""
    import sqlite3
    from core import StateStore
    from service import config
    from recipes import RecipeStore
    settings = config(Path(meta['paths']['config']))
    source = Path(meta['paths']['state'])
    with tempfile.TemporaryDirectory(prefix='.program-preflight-', dir=meta['home']) as temporary:
        state = Path(temporary) / 'state'
        state.mkdir(mode=0o700)
        document = source / 'state.json'
        # This path is only for an existing installation. Missing authoritative
        # household state is a recovery problem, never permission to qualify a
        # fresh replacement household with default settings.
        write_json(state / 'state.json', bounded_json(document, 64 * 1024 * 1024))
        bank = source / 'recipes.sqlite3'
        if bank.exists():
            descriptor = os.open(bank, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                header = os.read(descriptor, 100)
                if (not stat.S_ISREG(os.fstat(descriptor).st_mode) or len(header) != 100
                        or header[:16] != b'SQLite format 3\x00' or header[18:20] != b'\x01\x01'):
                    raise RuntimeError('program preflight requires a regular rollback-journal recipe bank')
            finally:
                os.close(descriptor)
            with sqlite3.connect(bank.resolve().as_uri() + '?mode=ro', uri=True, timeout=2) as original:
                original.execute('PRAGMA query_only=ON')
                with sqlite3.connect(state / 'recipes.sqlite3') as copied:
                    original.backup(copied)
        migrated = StateStore(state, settings)
        RecipeStore(state / 'recipes.sqlite3', str(settings['household'])).search(limit=1)
        migrated.read()
    # No household fields, recipe text, credentials or paths are returned.
    return {'compatible': True, 'scope': 'disposable per-store migration rehearsal; rechecked offline before switch'}


def bounded_json(path, maximum=16384):
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, 'rb') as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > maximum:
            raise RuntimeError('maintenance metadata must be a bounded regular file')
        content = handle.read(maximum + 1)
        if len(content) > maximum:
            raise RuntimeError('maintenance metadata grew beyond its size bound')
        return json.loads(content)


def program_baseline(meta):
    value = {key: meta.get(key) for key in ('home', 'release', 'code_root', 'manager', 'name', 'paths', 'runtime_path', 'browser_launch', 'runtime_identity')}
    if 'hosted_oda_plugin' in meta:
        value['hosted_oda_plugin'] = meta['hosted_oda_plugin']
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def dots_planning_ledger(meta):
    """Recognize a selected foreground planning installation by its private ready ledger."""
    if not meta or meta.get('manager') != 'external' or meta.get('hosted_oda_plugin'):
        return None
    home, root = Path(meta['home']), Path(meta['code_root'])
    state, config = (Path(meta['paths'][key]) for key in ('state', 'config'))
    if (not state.is_relative_to(home) or not config.is_relative_to(home)
            or not os.path.lexists(state / '.foreground-receipts.json')):
        return None
    from foreground import original_path
    from hosted_oda_menu import ready_menu_ledger

    try:
        if (home != home.resolve(strict=True) or root != root.resolve(strict=True)
                or state != state.resolve(strict=True) or config != config.resolve(strict=True)
                or Path(meta['release']).parent != root or (root / 'current').resolve() != Path(meta['release'])
                or bounded_json(root / 'owner.json').get('home') != str(home)):
            return None
        original_path(home, directory=True)
        original_path(state, directory=True)
        original_path(config)
        if configured_provider(bounded_json(config)) == 'none':
            return ready_menu_ledger(meta)[1]
    except (OSError, ValueError, RuntimeError, argparse.ArgumentTypeError):
        # An incomplete foreground enrollment cannot witness a program transition.
        return None
    return None


def previous_dots_planning_ledger(previous):
    ledger = dots_planning_ledger(previous)
    if ledger:
        # Anchor the actual predecessor bytes before they cease to be selected.
        try:
            verified = candidate_identity(Path(previous['release']))
        except (OSError, RuntimeError, ValueError):
            return None
        declared = previous.get('runtime_identity') or {}
        if ('source_sha256' in declared and 'installed_runtime_sha256' in declared
                and all(verified.get(key) == value for key, value in declared.items())):
            return ledger
    return None


def dots_planning_programs(meta, ledger):
    from foreground import original_path

    path = Path(meta['home']) / f'.dots-planning-programs-{ledger}.json'
    if not os.path.lexists(path):
        return path, {}
    original_path(path)
    receipt = bounded_json(path, 8 * 1024 * 1024)
    if (not isinstance(receipt, dict) or receipt.get('format') != 1 or receipt.get('ledger') != ledger
            or not isinstance(receipt.get('programs'), dict)):
        raise RuntimeError('recover the original private Dots planning program history')
    return path, receipt['programs']


def has_dots_planning_lineage(meta, source_baseline):
    ledger = dots_planning_ledger(meta)
    if not ledger:
        return False
    _, programs = dots_planning_programs(meta, ledger)
    original = programs.get(source_baseline)
    return (isinstance(original, str) and re.fullmatch(r'[0-9a-f]{64}', original) is not None
            and programs.get(program_baseline(meta)) == original)


def prior_dots_rollback_baseline(current):
    """Keep a proven transition made before Dots program history was available."""
    from foreground import original_path
    from runtime_rollback import content_hash

    receipt_path = Path(current['home']) / 'rollback.json'
    if not os.path.lexists(receipt_path):
        return None
    try:
        original_path(receipt_path)
        receipt = bounded_json(receipt_path, 32 * 1024 * 1024)
        previous = receipt['previous_manifest']
        if (receipt['format'] != 1 or receipt['status'] != 'armed' or receipt['release'] != current['release']
                or previous['release'] != current.get('previous_release')
                or any(previous[k] != current[k] for k in ('home', 'code_root', 'paths', 'manager'))):
            return None
        state = Path(current['paths']['state'])
        for name in ('.foreground-receipts.json', 'foreground-calls/ledger.json'):
            if receipt['before'].get(name) != receipt['after'].get(name) or receipt['after'].get(name) != content_hash(state / name):
                return None
        return program_baseline(previous)
    except (OSError, ValueError, RuntimeError, KeyError, TypeError):
        return None


def record_dots_planning_update(operation, current):
    # Stored outside the mutable state and rollback files. A verified rollback
    # selects a previously witnessed member without erasing its later branch.
    ledger = operation.get('dots_planning_ledger')
    if not ledger or dots_planning_ledger(current) != ledger:
        return
    previous = operation['previous_manifest']
    if (any(previous[key] != current[key] for key in ('home', 'code_root', 'manager'))
            or any(previous['paths'][key] != current['paths'][key] for key in ('state', 'config', 'socket'))):
        raise RuntimeError('the original Dots planning installation changed during update')
    prior, target = program_baseline(previous), program_baseline(current)
    path, programs = dots_planning_programs(current, ledger)
    ancestor = operation.get('dots_planning_ancestor', prior)
    lineage = programs.get(ancestor, programs.get(prior, ancestor))
    if (not isinstance(lineage, str) or not re.fullmatch(r'[0-9a-f]{64}', lineage)
            or programs.get(prior, lineage) != lineage
            or programs.get(target, lineage) != lineage):
        raise RuntimeError('conflicting Dots planning program history; preserve the original records')
    members = {ancestor: lineage, prior: lineage, target: lineage}
    if any(programs.get(member) != lineage for member in members):
        write_json(path, {'format': 1, 'ledger': ledger, 'programs': {**programs, **members}})


def candidate_identity(release):
    from build_identity import create, read, verify_release_layout
    verify_release_layout(release)
    recorded = read(release)
    actual = create(release, release, PYTHON)
    if (recorded.get('identity_status') != 'recorded' or recorded.get('python') != PYTHON
            or recorded.get('source_sha256') != actual['source_sha256']
            or not actual['installed_runtime_sha256']
            or recorded.get('installed_runtime_sha256') != actual['installed_runtime_sha256']
            or recorded.get('dependencies_sha256') != actual['dependencies_sha256']):
        raise RuntimeError('prepared program bytes changed; prepare again before stopping')
    return recorded


def preflight_program(release, meta):
    candidate_identity(release)
    code = "import sys,json; sys.path.insert(0,sys.argv[1]); from install import program_preflight_owned; print(json.dumps(program_preflight_owned(json.loads(sys.argv[2]))))"
    result = subprocess.run([str(release / 'venv/bin/python'), '-I', '-B', '-c', code,
                             str(release), json.dumps(meta)], capture_output=True, text=True, timeout=120)
    if result.returncode:
        raise RuntimeError('candidate program compatibility preflight failed; existing installation unchanged')
    if json.loads(result.stdout).get('compatible') is not True:
        raise RuntimeError('candidate program did not complete compatibility preflight')


def completed_manifest(home):
    if any((home / name).exists() for name in ('maintenance.json', 'pending-store.json', 'pending-install.json')):
        raise RuntimeError('complete the interrupted maintenance before preparing another artifact')
    return bounded_json(home / 'runtime.json')


def prepare_program(home, meta, uv_binary=None):
    code_root = Path(meta['code_root']).resolve()
    with file_lock(code_root / '.installer.lock'):
        if completed_manifest(home) != meta:
            raise RuntimeError('installation changed before program preparation')
        owner = bounded_json(code_root / 'owner.json')
        if not isinstance(owner, dict) or owner.get('home') != str(home):
            raise RuntimeError('code root belongs to a different installation')
        release = stage_release(code_root, uv_binary)
        preflight_program(release, meta)
        identity = candidate_identity(release)
        receipt = {'format': 1, 'baseline': program_baseline(meta), 'release': str(release),
                   'identity': identity, 'prepared_at': datetime.now(timezone.utc).isoformat()}
        encoded = json.dumps(receipt, sort_keys=True, separators=(',', ':')).encode()
        identifier = hashlib.sha256(encoded).hexdigest()
        receipts = home / 'program-preparations'
        receipts.mkdir(mode=0o700, exist_ok=True)
        if receipts.is_symlink():
            raise RuntimeError('program preparation directory must not be linked')
        write_json(receipts / (identifier + '.json'), receipt)
    next_step = 'When idle, stop through the existing owner, update --prepared-program this ID, then start through that owner.'
    shopping_upgrade = {}
    if meta.get('hosted_oda_plugin'):
        next_step = 'When idle, update --prepared-program this ID and reopen the original foreground tools.'
        from hosted_oda_cart import LIBRARY_BINDING, read_private
        from hosted_oda_library_cart import FORMAT
        binding_path = Path(meta['paths']['state']) / LIBRARY_BINDING
        if os.path.lexists(binding_path):
            binding = read_private(binding_path)
            if binding.get('format') == FORMAT and binding.get('retired') is False and binding.get('version') == 0:
                next_step = ('Finish the interrupted library-shopping-bind in the original selected hosted home '
                             'with its original private Library file and enrollment options. After confirming '
                             'the first published revision, rerun prepare-program for the register upgrade.')
            elif binding.get('format') == FORMAT and binding.get('retired') is False:
                shopping_upgrade['library_shopping_upgrade_argv'] = [
                    str(release / 'venv/bin/python'), '-I', '-B', str(release / 'foreground.py'),
                    '--home', str(home), 'library-shopping-upgrade', '--prepared-program', identifier]
                next_step = ('Settle any open operation on the original build. Update its linked planning home '
                             'in place to the same release if present, then run library_shopping_upgrade_argv '
                             'with access to the original private Library file. After the confirmed upgrade, '
                             'run update --prepared-program with this ID on this hosted home.')
    elif meta.get('manager') == 'external':
        next_step = ('For foreground calls, update --prepared-program this ID when idle and reopen the same home. '
                     'For a running external service, stop it through its owner before updating.')
    return {'status': 'prepared', 'prepared_program': identifier, 'build': identity, **shopping_upgrade,
            'service_stop_required': False, 'next': next_step}


def read_program_preparation(home, meta, identifier):
    if not isinstance(identifier, str) or re.fullmatch(r'[0-9a-f]{64}', identifier) is None:
        raise RuntimeError('--prepared-program requires the exact preparation ID')
    receipt = bounded_json(home / 'program-preparations' / (identifier + '.json'))
    encoded = json.dumps(receipt, sort_keys=True, separators=(',', ':')).encode()
    if (hashlib.sha256(encoded).hexdigest() != identifier or receipt.get('format') != 1
            or receipt.get('baseline') != program_baseline(meta)):
        raise RuntimeError('program preparation belongs to a changed installation; prepare again')
    release = Path(receipt['release'])
    if (release.is_symlink() or release.parent.resolve() != Path(meta['code_root']).resolve()
            or re.fullmatch(r'release-[0-9a-f]{32}', release.name) is None
            or candidate_identity(release) != receipt['identity']):
        raise RuntimeError('prepared program identity or location changed')
    return release


def doctor(home):
    """Allowlisted technical status only; no configuration, journals or logs."""
    path = home / 'runtime.json'
    if not path.exists():
        return {'installation': 'missing', 'changed': False}
    try:
        meta = bounded_json(path)
        if (not isinstance(meta, dict) or not isinstance(meta.get('paths'), dict)
                or any(not isinstance(meta.get(key), str) for key in ('code_root', 'release', 'manager', 'name'))
                or not isinstance(meta['paths'].get('socket'), str)
                or any(not isinstance(value, str) for value in meta['paths'].values())):
            raise ValueError('invalid runtime metadata')
    except (OSError, RuntimeError, ValueError):
        return {'installation': 'metadata_unavailable', 'changed': False}
    result = {'installation': 'present', 'changed': False,
              'manager': meta.get('manager') if meta.get('manager') in {'external', 'launchd', 'systemd'} else 'unknown',
              'markers': {name: (home / name).exists() for name in
                          ('maintenance.json', 'pending-install.json', 'pending-store.json')}}
    try:
        result['owner_active'] = active(meta) if meta.get('manager') != 'external' else 'externally_managed'
    except (OSError, RuntimeError):
        result['owner_active'] = 'unavailable'
    current = Path(meta['code_root']) / 'current'
    try:
        result['current_matches_release'] = current.resolve() == Path(meta['release']).resolve()
    except (OSError, RuntimeError):
        result['current_matches_release'] = 'unavailable'
    result['browser_required'] = any(name in meta['paths'] for name in ('browser_binary', 'browser_executable'))
    result['browser_executables_present'] = all(
        meta['paths'].get(name) and Path(meta['paths'][name]).is_file() and os.access(meta['paths'][name], os.X_OK)
        for name in ('browser_binary', 'browser_executable')) if result['browser_required'] else None
    try:
        from build_identity import MANIFEST
        build = bounded_json(Path(meta['release']) / MANIFEST)
        if not isinstance(build, dict) or build.get('format') != 1:
            raise ValueError('invalid build identity')
        result['build'] = {'identity_status': 'recorded' if build.get('identity_status') == 'recorded' else 'unavailable'}
        for key, pattern in (('source_commit', r'[0-9a-f]{40}'), ('release_tag', r'v[0-9]+\.[0-9]+\.[0-9]+'),
                             ('python', r'[0-9]+\.[0-9]+\.[0-9]+')):
            value = build.get(key)
            if isinstance(value, str) and re.fullmatch(pattern, value):
                result['build'][key] = value
        if type(build.get('source_modified')) is bool:
            result['build']['source_modified'] = build['source_modified']
        if type(build.get('interface_version')) is int:
            result['build']['interface_version'] = build['interface_version']
    except (OSError, ValueError, RuntimeError):
        result['build'] = {'identity_status': 'unavailable'}
    try:
        checked = selected_identity(meta) or {}
        result['selected_runtime'] = ('selection_changed' if result['current_matches_release'] is not True
                                      else 'verified' if checked else 'unverified')
    except (OSError, RuntimeError, ValueError):
        checked = {}
        result['selected_runtime'] = 'unverified'
    if meta.get('hosted_oda_plugin'):
        result.update(transport='hosted_mcp', socket_health='not_applicable')
        return result
    result.update(socket_health='unavailable', email_work_pending='unknown', serving_selected_runtime='unknown')
    try:
        health_result = health(meta, diagnostics=True)
        result['socket_health'] = 'ready'
        if type(health_result.get('email_work_pending')) is bool:
            result['email_work_pending'] = health_result['email_work_pending']
        if checked and result['current_matches_release'] is True:
            result['serving_selected_runtime'] = all(checked[key] == health_result.get(key)
                for key in ('source_sha256', 'installed_runtime_sha256'))
    except (OSError, RuntimeError, ValueError):
        pass
    return result


def preparation_retention_preview(home, meta, older_than_days=30):
    """Inventory stale recipe archive caches; never delete receipts or bytes."""
    if not isinstance(older_than_days, int) or not 1 <= older_than_days <= 3650:
        raise RuntimeError('retention age must be 1 to 3650 days')
    if any((home / name).exists() for name in ('maintenance.json', 'pending-install.json', 'pending-store.json')):
        raise RuntimeError('resolve interrupted maintenance before a retention preview')
    root = home / 'recipe-preparations'
    result = {'dry_run': True, 'deleted': 0, 'candidates': [], 'protected': 0,
              'scope': 'stale recipe archive caches only; receipts, runtime trees and backups retained'}
    if not root.exists():
        return result
    if root.is_symlink():
        raise RuntimeError('recipe preparation directory must not be linked')
    entries = sorted(root.iterdir())
    if len(entries) > 1000:
        raise RuntimeError('preparation inventory exceeds the bounded preview limit')
    current_baseline = collection_generation(meta)
    for directory in entries:
        if (directory.is_symlink() or not directory.is_dir()
                or re.fullmatch(r'[0-9a-f]{64}', directory.name) is None):
            result['protected'] += 1
            continue
        try:
            receipt = bounded_json(directory / 'receipt.json')
            if not isinstance(receipt, dict) or not isinstance(receipt.get('expected'), dict):
                raise ValueError('invalid preparation receipt')
            prepared_at = datetime.fromisoformat(receipt['prepared_at'])
            archive = directory / 'archive.zip'
            info = archive.stat(follow_symlinks=False)
            if prepared_at.tzinfo is None or not stat.S_ISREG(info.st_mode):
                raise ValueError('irregular preparation')
            valid = (receipt.get('format') in (1, RECIPE_PREPARATION_VERSION)
                     and receipt.get('expected', {}).get('sha256') == directory.name
                     and receipt.get('state') == str(Path(meta['paths']['state']).resolve()))
            stale = receipt.get('release') != str(meta['release']) or receipt.get('baseline') != current_baseline
            old = (datetime.now(timezone.utc) - prepared_at).total_seconds() >= older_than_days * 86400
            if not valid or not stale or not old:
                result['protected'] += 1
                continue
            result['candidates'].append({'prepared': directory.name, 'bytes': info.st_size,
                                         'reason': 'old and bound to a superseded runtime or collection generation'})
        except (OSError, ValueError, KeyError, TypeError):
            result['protected'] += 1
    result['next'] = 'Review these exact IDs for outstanding owner tasks before any separately requested cleanup. This preview authorizes no deletion.'
    return result


def write_unit(meta):
    if meta['manager'] == 'external':
        return
    # The unit points at stable current paths. An atomic code switch never reloads an agent.
    args = service_args(meta, Path(meta['code_root']) / 'current')
    env = {'PATH': meta['runtime_path'], 'PYTHONNOUSERSITE': '1'}
    target = Path(meta['unit'])
    definition = Path(meta['home']) / ('service.plist' if meta['manager'] == 'launchd' else 'service.unit')
    target.parent.mkdir(parents=True, exist_ok=True)
    if meta['manager'] == 'systemd':
        def quote(s):
            if any(c in s for c in '\n\r\x00'):
                raise RuntimeError('unsupported newline/NUL in unit argument')
            return '"' + s.replace('\\', '\\\\').replace('"', '\\"').replace('%', '%%').replace('$', '$$') + '"'
        content = '[Unit]\nDescription=Meal Concierge\n[Service]\nType=simple\nUMask=0077\nExecStart=' + ' '.join(map(quote, args)) + '\nEnvironment=' + quote('PATH=' + env['PATH']) + '\nRestart=on-failure\nRestartSec=5\nTimeoutStopSec=30\n[Install]\nWantedBy=default.target\n'
        content = content.encode()
    else:
        content = plistlib.dumps({'Label': meta['name'], 'ProgramArguments': args, 'EnvironmentVariables': env, 'RunAtLoad': True, 'KeepAlive': {'SuccessfulExit': False}, 'ThrottleInterval': 5, 'StandardOutPath': str(Path(meta['home']) / 'service.out.log'), 'StandardErrorPath': str(Path(meta['home']) / 'service.err.log')})
    # Native registration is an exclusive link to this installation's durable
    # definition. Pending installs can retry, but cannot overwrite another owner.
    if target.is_symlink():
        if target.resolve() != definition.resolve():
            raise RuntimeError('service definition belongs to another installation')
    elif target.exists():
        raise RuntimeError('refusing to overwrite an existing service definition')
    candidate = definition.with_suffix('.tmp')
    candidate.write_bytes(content)
    candidate.chmod(0o600)
    os.replace(candidate, definition)
    if not target.is_symlink():
        target.symlink_to(definition)
    if meta['manager'] == 'systemd':
        run('systemctl', '--user', 'daemon-reload')
        run('systemctl', '--user', 'enable', meta['name'] + '.service')


def discover(home):
    candidates = {home, Path(os.environ.get('HERMES_HOME', str(Path.home() / '.hermes'))) / 'meal-concierge'}
    from build_identity import read as read_build_identity
    result = []
    for path in sorted(candidates):
        if not path.exists():
            continue
        row = {'home': str(path), 'standalone': (path / 'runtime.json').exists(),
               'config': (path / 'config.json').exists(), 'state': (path / 'state/state.json').exists()}
        if row['standalone']:
            meta = json.loads((path / 'runtime.json').read_text())
            row['installed_build'] = read_build_identity(Path(meta['code_root']) / 'current') if meta.get('code_root') else {'identity_status': 'unavailable'}
        result.append(row)
    return result


def configured_browser_launch(args, meta):
    settings = dict(meta.get("browser_launch", {"mode": "headless"}))
    if args.browser_mode is not None:
        settings["mode"] = args.browser_mode
        if args.browser_mode == "headless":
            settings = {"mode": "headless"}
    for key in ("display", "xauthority"):
        value = getattr(args, "browser_" + key)
        if value is not None:
            settings[key] = value
    return browser_launch_settings(**settings)


def _store_document_digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def _sync_backup(destination):
    for root, _directories, files in os.walk(destination, topdown=False):
        for name in files:
            descriptor = os.open(Path(root) / name, os.O_RDONLY | os.O_NOFOLLOW)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        descriptor = os.open(root, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    for directory in destination.parents:
        descriptor = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def connect_store(meta, args, home):
    """Connect one previously store-free household, stopped and replay-safe."""
    from core import _atomic_json, first_store_state
    provider = args.provider
    if provider not in {'oda', 'meny', 'mathem'}:
        raise RuntimeError('connect-store requires --provider oda, meny or mathem')
    if any(getattr(args, key) is not None for key in ('config', 'state', 'socket')):
        raise RuntimeError('connect-store preserves the existing config, state and service socket paths')
    pending = home / 'pending-store.json'
    maintenance = home / 'maintenance.json'
    if (home / 'pending-install.json').exists():
        raise RuntimeError('finish the pending installation before connecting a store')
    journal = json.loads(pending.read_text()) if pending.exists() else None
    marker = json.loads(maintenance.read_text()) if maintenance.exists() else None
    if marker is not None and (marker.get('kind') != 'first_store_connection' or journal is not None and marker != journal):
        raise RuntimeError('finish the existing maintenance operation before connecting a store')
    journal = journal or marker
    targets = {'state': Path(meta['paths']['state']) / 'state.json',
               'config': Path(meta['paths']['config']), 'runtime': home / 'runtime.json'}
    current = {key: json.loads(path.read_text()) for key, path in targets.items()}
    if journal is not None:
        if journal.get('kind') != 'first_store_connection' or journal.get('provider') != provider:
            raise RuntimeError('resume the pending store connection with its original provider')
        destination = Path(journal['backup'])
        staged = {key: json.loads((destination / ('connected-' + key + '.json')).read_text()) for key in targets}
        if {key: _store_document_digest(value) for key, value in staged.items()} != journal['after']:
            raise RuntimeError('pending store connection files changed; restore or inspect the exact backup')
        candidate = staged['runtime']
        for key in ('tokens', 'browser_home', 'browser_profile', 'browser_socket_directory'):
            value = getattr(args, key)
            if value is not None and str(Path(value).expanduser().resolve()) != candidate['paths'][key]:
                raise RuntimeError('resume with the original store connection paths')
        checked = browser_paths(args, provider, candidate['paths'], runtime_path=candidate['runtime_path'])
        if any(candidate['paths'].get(key) != value for key, value in checked.items()) or configured_browser_launch(args, candidate) != candidate['browser_launch']:
            raise RuntimeError('resume with the original browser configuration')
    else:
        if configured_provider(current['config']) != 'none':
            raise RuntimeError('connect-store applies only to a household without a store; provider switching is not supported')
        after = first_store_state(current['state'], provider)
        candidate = json.loads(json.dumps(meta))
        for key, default in {'tokens': home / 'tokens', 'browser_home': home / 'browser',
                             'browser_profile': home / 'browser/profile', 'browser_socket_directory': home / 'browser/run'}.items():
            candidate['paths'][key] = str(Path(getattr(args, key) or default).expanduser().resolve())
        candidate['paths'].update(browser_paths(args, provider))
        candidate['paths']['maintenance'] = str(maintenance)
        candidate['browser_launch'] = configured_browser_launch(args, candidate)
        candidate['runtime_path'] = merged_runtime_path(meta.get('runtime_path', os.defpath), os.environ.get('PATH', os.defpath))
        staged = {'state': after, 'config': {**current['config'], 'provider': provider}, 'runtime': candidate}
        destination = home / 'backups' / ('before-store-' + uuid.uuid4().hex)
        journal = {'format': 1, 'kind': 'first_store_connection', 'provider': provider,
                   'backup': str(destination),
                   'before': {key: _store_document_digest(value) for key, value in current.items()},
                   'after': {key: _store_document_digest(value) for key, value in staged.items()}}
    code_root = Path(candidate['code_root']).resolve()
    for key, value in candidate['paths'].items():
        if key not in {'browser_binary', 'browser_executable'}:
            path = Path(value).resolve()
            if path == code_root or path.is_relative_to(code_root) or code_root.is_relative_to(path):
                raise RuntimeError('code and private data paths must be disjoint')
    socket_limit = 103 if platform.system() == 'Darwin' else 107
    prefix = {'meny': 'meal-concierge-meny-', 'mathem': 'mathem-household-', 'oda': 'oda-household-'}[provider]
    session = prefix + str(staged['config'].get('instance') or 'household')
    sockets = [candidate['paths']['socket'], str(Path(candidate['paths']['browser_socket_directory']) / (session + '.sock'))]
    if any(len(os.fsencode(path)) > socket_limit for path in sockets):
        raise RuntimeError('Unix socket path is too long; choose a shorter --browser-socket-directory')
    with offline(candidate):
        observed = {key: json.loads(path.read_text()) for key, path in targets.items()}
        if any(_store_document_digest(value) not in {journal['before'][key], journal['after'][key]} for key, value in observed.items()):
            raise RuntimeError('household files changed outside the pending store connection; nothing overwritten')
        if not pending.exists() and not maintenance.exists():
            backup(meta, destination)
            _atomic_json(destination / 'runtime.json', current['runtime'])
            for key, value in staged.items():
                _atomic_json(destination / ('connected-' + key + '.json'), value)
            _sync_backup(destination)
            _atomic_json(pending, journal)
        _atomic_json(maintenance, journal)
        for key in ('state', 'config'):
            _atomic_json(targets[key], staged[key])
        write_unit(candidate)
        _atomic_json(targets['runtime'], candidate)
        pending.unlink(missing_ok=True)
        directory = os.open(home, os.O_RDONLY)
        try:
            os.fsync(directory)
            maintenance.unlink()
            os.fsync(directory)
        finally:
            os.close(directory)
    print('Store connected locally; service remains stopped. Start explicitly and complete store login separately.')
    print('Offline backup:', destination)


def ask_new_store():
    if not sys.stdin.isatty() or not sys.stderr.isatty():
        raise RuntimeError('ask the owner whether to connect Oda, MENY or Mathem, or continue without a store; '
                           'pass that choice with --provider oda, meny, mathem or none')
    choices = {'1': 'oda', '2': 'meny', '3': 'mathem', '4': 'none'}
    print('Would you like to connect a grocery store?\n1. Oda (Norway)\n2. MENY (Norway)\n'
          '3. Mathem (Sweden)\n4. Continue without a store', file=sys.stderr)
    while True:
        print('Enter a number or store name: ', end='', flush=True, file=sys.stderr)
        line = sys.stdin.readline()
        if not line:
            raise RuntimeError('no store choice received')
        answer = line.strip().casefold()
        if answer in ('no', 'skip', 'continue without a store'):
            return 'none'
        provider = choices.get(answer, answer)
        if provider in choices.values():
            return provider


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['doctor', 'rollback', 'retention-preview', 'retention-apply', 'history-preview', 'history-archive', 'history-restore', 'history-rebaseline', 'prepare-program', 'resolve-recipe-conflict', 'prepare-recipes', 'import-recipes', 'inspect-recipe-pack', 'import-recipe-pack', 'remove-recipe-collection', 'remove-recipe-pack', 'install', 'update', 'connect-store', 'store-login', 'check-browser', 'attach', 'start', 'stop', 'restart', 'run', 'backup', 'restore', 'discover'])
    parser.add_argument('--manager', choices=['native', 'external'], help='new installations default to native; external uses run under a host-owned executor')
    parser.add_argument('--home', type=Path, default=Path(os.environ.get('MEAL_CONCIERGE_HOME', str(Path.home() / '.local/share/meal-concierge'))))
    parser.add_argument('--code-root', type=Path)
    parser.add_argument('--uv', help='explicit uv executable when it is not on the host PATH')
    parser.add_argument('--name', default='meal-concierge' if platform.system() == 'Linux' else 'com.meal-concierge')
    parser.add_argument('--provider', choices=['none', 'oda', 'meny', 'mathem'])
    parser.add_argument('--initial-store-choice', choices=['none', 'oda', 'meny', 'mathem'],
                        help="new store-free installation: the owner's explicit answer to the store question")
    parser.add_argument('--oda-plugin', type=oda_plugin_argument,
                        help='new external Oda foreground installation with the connected ChatGPT plugin ID or its details link')
    parser.add_argument('--no-browser', action='store_true', help='store-login: use the local private OAuth handoff for a headless host')
    parser.add_argument('--household')
    parser.add_argument('--adopt', action='store_true')
    parser.add_argument('--legacy-unit', help='exact already stopped native service owner for adoption')
    for field in ['config', 'state', 'socket', 'tokens', 'browser-profile', 'browser-home', 'browser-socket-directory', 'agent-browser', 'browser-executable']:
        parser.add_argument('--' + field)
    parser.add_argument('--browser-mode', choices=['headless', 'headed'], help='persist launch mode; existing installations retain their current mode')
    parser.add_argument('--browser-display', help='visible Linux desktop DISPLAY for headed browser launches')
    parser.add_argument('--browser-xauthority', help='absolute display authorization file, if required by the host')
    parser.add_argument('--recipe-pack', type=Path, help='recipe-pack ZIP selected for an inspect/import/removal action')
    parser.add_argument('--prepared', help='exact preparation ID for an offline import-recipes')
    parser.add_argument('--pack-recipe-id', help='exact recipe identity from a collection conflict report')
    parser.add_argument('--expected-revision', type=int, help='exact current bank revision for conflict resolution')
    parser.add_argument('--resolution', choices=['keep_local', 'adopt_publisher'])
    parser.add_argument('--withdrawal-review', help='consent to the exact current withdrawal preview')
    parser.add_argument('--prepared-program', help='exact prepare-program ID for an offline update')
    parser.add_argument('--retention-review', help='exact retention-preview digest')
    parser.add_argument('--older-than-days', type=int, default=30, help='minimum age for the dry-run retention-preview')
    parser.add_argument('--expected-sha256', help='exact digest pin for a local collection import/removal')
    parser.add_argument('--allow-recipe-removals', action='store_true', help='allow an authoritative local pack to remove absent recipes from its own pack_id')
    parser.add_argument('--backup', type=Path)
    parser.add_argument('--history-preview', help='exact digest returned by history-preview, required for history-archive')
    args = parser.parse_args()
    os.umask(0o077)
    home = args.home.expanduser().resolve()
    if args.oda_plugin is not None and (
        args.action != 'install' or args.manager != 'external' or args.provider != 'oda' or args.adopt
        or any((args.tokens, args.agent_browser, args.browser_executable, args.browser_profile,
                args.browser_home, args.browser_socket_directory, args.browser_mode, args.browser_display,
                args.browser_xauthority))
    ):
        raise RuntimeError('--oda-plugin requires a new external Oda install without local tokens or browser settings')
    if args.initial_store_choice is not None and (args.action != 'install' or args.provider != 'none' or args.adopt):
        raise RuntimeError('--initial-store-choice applies to a new install with --provider none')
    if args.action == 'resolve-recipe-conflict':
        if not args.prepared or not args.pack_recipe_id or args.expected_revision is None or args.expected_revision < 1 or args.resolution is None:
            raise RuntimeError('resolve-recipe-conflict requires --prepared, --pack-recipe-id, --expected-revision and --resolution')
    elif any(value is not None for value in (args.pack_recipe_id, args.expected_revision, args.resolution)):
        raise RuntimeError('conflict disposition arguments apply only to resolve-recipe-conflict')
    if bool(args.retention_review) != (args.action == 'retention-apply'):
        raise RuntimeError('retention-apply requires --retention-review from the exact offline preview')
    if args.withdrawal_review is not None and (args.action not in {'import-recipes', 'import-recipe-pack'} or not re.fullmatch(r'[0-9a-f]{64}', args.withdrawal_review)):
        raise RuntimeError('--withdrawal-review requires an exact current import preview')
    if args.prepared_program is not None and args.action != 'update':
        raise RuntimeError('--prepared-program applies only to update')
    if args.history_preview is not None and args.action != 'history-archive':
        raise RuntimeError('--history-preview applies only to history-archive')
    pack_actions = {'prepare-recipes', 'import-recipes', 'inspect-recipe-pack', 'import-recipe-pack', 'remove-recipe-pack'}
    if args.prepared is not None and (args.action not in {'import-recipes', 'resolve-recipe-conflict'} or args.recipe_pack is not None):
        raise RuntimeError('--prepared applies only to import-recipes or resolve-recipe-conflict and cannot be combined with --recipe-pack')
    if args.recipe_pack is not None and args.action not in pack_actions:
        raise RuntimeError('--recipe-pack applies only to recipe-pack inspect/import/removal actions')
    if args.action in {'inspect-recipe-pack', 'import-recipe-pack', 'remove-recipe-pack'} and args.recipe_pack is None:
        raise RuntimeError('--recipe-pack is required for local collection inspection/import/removal')
    if args.expected_sha256 is not None and (
        args.action not in {'import-recipe-pack', 'remove-recipe-pack'}
        or re.fullmatch(r'[0-9a-f]{64}', args.expected_sha256) is None
    ):
        raise RuntimeError('--expected-sha256 must be a lowercase SHA-256 for a local collection import/removal')
    if args.action == 'remove-recipe-pack' and args.expected_sha256 is None:
        raise RuntimeError('remove-recipe-pack requires --expected-sha256 for the exact local collection')
    if args.allow_recipe_removals and args.action != 'import-recipe-pack':
        raise RuntimeError('--allow-recipe-removals applies only to import-recipe-pack')
    if args.allow_recipe_removals and args.expected_sha256 is None:
        raise RuntimeError('--allow-recipe-removals requires --expected-sha256 for the exact pack')
    if any(getattr(args, 'browser_' + key) is not None for key in ('mode', 'display', 'xauthority')) and args.action not in {'install', 'update', 'connect-store', 'check-browser'}:
        raise RuntimeError('browser launch settings apply only to install, update, connect-store or check-browser')
    if args.no_browser and args.action != 'store-login':
        raise RuntimeError('--no-browser applies only to store-login')
    if args.action == 'store-login':
        if args.provider or args.tokens or args.code_root or args.config:
            raise RuntimeError('store-login uses the existing installation provider and token location; select it with --home')
        meta = completed_manifest(home)
        if meta.get('hosted_oda_plugin'):
            raise RuntimeError('connect the official Oda plugin through ChatGPT; this installation uses foreground tools')
        code_root = Path(meta['code_root'])
        with file_lock(code_root / '.installer.lock'):
            if completed_manifest(home) != meta or bounded_json(code_root / 'owner.json').get('home') != str(home):
                raise RuntimeError('store-login installation changed')
            release = Path(meta['release'])
            if (code_root / 'current').resolve(strict=True) != release.resolve(strict=True):
                raise RuntimeError('complete the interrupted program switch before store-login')
            provider = configured_provider(json.loads(Path(meta['paths']['config']).read_text()))
            if provider == 'meny':
                raise RuntimeError('Sign in to MENY in the existing dedicated browser profile.')
            if provider == 'none':
                raise RuntimeError('Connect a store before signing in.')
            run(release / 'venv/bin/python', '-I', '-B', release / 'provider_oauth.py',
                '--provider', provider, '--tokens', meta['paths']['tokens'],
                *(['--no-browser'] if args.no_browser else []))
        return
    if args.action == 'discover':
        print(json.dumps(discover(home), indent=2)); return
    if args.action == 'doctor':
        print(json.dumps(doctor(home), indent=2)); return
    if args.action == 'check-browser':
        manifest = home / 'runtime.json'
        if not manifest.exists():
            raise RuntimeError('no completed installation; use install with the intended provider and household')
        meta = json.loads(manifest.read_text())
        settings = json.loads(Path(meta['paths']['config']).read_text())
        provider = configured_provider(settings)
        if hosted_oda_plugin(meta, settings):
            print(json.dumps({'provider': 'oda', 'transport': 'hosted_mcp', 'browser_required': False}))
            return
        if provider == 'none':
            print(json.dumps({'provider': provider, 'browser_required': False}))
            print('No store is configured; browser prerequisites are not required.')
            return
        changing_browser = (
            not all(meta['paths'].get(key) for key in ('browser_binary', 'browser_executable'))
            or args.agent_browser is not None or args.browser_executable is not None
        )
        stored_runtime_path = meta.get('runtime_path', os.defpath)
        runtime_path = (
            merged_runtime_path(stored_runtime_path, os.environ.get('PATH', os.defpath))
            if changing_browser else stored_runtime_path
        )
        checked = browser_paths(args, provider, meta['paths'], runtime_path=runtime_path)
        print(json.dumps({'provider': provider, **checked, 'browser_launch': configured_browser_launch(args, meta)}, indent=2))
        print('Browser prerequisites ready; no store login was performed.')
        return
    if args.action == 'inspect-recipe-pack':
        manifest = home / 'runtime.json'
        if (
            not manifest.exists()
            or (home / 'pending-install.json').exists()
            or (home / 'maintenance.json').exists()
        ):
            raise RuntimeError('complete the runtime update before inspecting a local recipe pack')
        meta = json.loads(manifest.read_text())
        report = recipe_pack_command(
            Path(meta['release']), 'inspect-local', args.recipe_pack, meta,
        )
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return
    if args.action == 'restore':
        if not args.backup:
            raise RuntimeError('--backup is required')
        marker = json.loads((args.backup / 'backup.json').read_text())
        if marker.get('format') != 1 or marker.get('complete') is not True:
            raise RuntimeError('backup is incomplete or unsupported')
        if (args.backup / 'config.json').is_symlink() or not (args.backup / 'state').is_dir():
            raise RuntimeError('backup data/config missing or linked')
        if home.exists():
            raise RuntimeError('restore only to a new empty home; never roll back current outcome journals')
        home.mkdir(parents=True, mode=0o700)
        copy_data(args.backup / 'state', home / 'state')
        shutil.copyfile(args.backup / 'config.json', home / 'config.json')
        print('Restored private data; review later external outcomes before explicit adoption. No service started.')
        return
    if args.action == 'attach':
        meta = json.loads((home / 'runtime.json').read_text())
        if meta.get('hosted_oda_plugin'):
            raise RuntimeError('this hosted Oda installation uses foreground tools')
        try:
            verify_serving(meta, selected_identity(meta))
        except (OSError, ValueError) as exc:
            raise RuntimeError('existing service is unavailable; use doctor for technical status and preserve the installation') from exc
        current = Path(meta['code_root']) / 'current'
        env = {'MEAL_CONCIERGE_SOCKET': meta['paths']['socket']}
        if os.environ.get('MEAL_CONCIERGE_EMAIL_CONFIG'):
            env['MEAL_CONCIERGE_EMAIL_CONFIG'] = str(Path(os.environ['MEAL_CONCIERGE_EMAIL_CONFIG']).expanduser().resolve())
        print(json.dumps({'command': str(current / 'venv/bin/python'), 'args': ['-I', '-B', str(current / 'mcp_server.py')], 'env': env, 'skill': str(current / 'skill/SKILL.md')}, indent=2)); return
    if args.action in {'prepare-program', 'prepare-recipes'}:
        # External 'run' owns the lifecycle lock for the entire service session.
        # Preparation only writes staged artifacts and uses the separate code lock.
        meta = completed_manifest(home)
        if args.manager is not None and (args.manager == 'external') != (meta['manager'] == 'external'):
            raise RuntimeError('existing installation manager differs')
        if args.action == 'prepare-program':
            result = prepare_program(home, meta, args.uv)
        else:
            code_root = Path(meta['code_root'])
            with file_lock(code_root / '.installer.lock'):
                if completed_manifest(home) != meta or bounded_json(code_root / 'owner.json').get('home') != str(home):
                    raise RuntimeError('collection preparation installation changed')
                result = prepare_recipes(home, meta, args.recipe_pack)
        print(json.dumps(result))
        return
    home.mkdir(parents=True, mode=0o700, exist_ok=True)
    with file_lock(home / '.installer.lock'):
        path = home / 'runtime.json'
        pending = home / 'pending-install.json'
        manifest = pending if args.action == 'update' and pending.exists() else path if path.exists() else pending
        settings = None
        prepared_release = None
        if manifest.exists():
            meta = json.loads(manifest.read_text())
            if args.manager is not None and (args.manager == 'external') != (meta['manager'] == 'external'):
                raise RuntimeError('existing installation manager differs; no implicit ownership transfer')
            if args.oda_plugin is not None and args.oda_plugin != meta.get('hosted_oda_plugin'):
                raise RuntimeError('repeat setup must use the original hosted Oda plugin')
            if meta.get('hosted_oda_plugin') and args.action in {'start', 'stop', 'restart', 'run', 'connect-store'}:
                raise RuntimeError('this hosted Oda installation uses foreground tools')
            if path.exists() and meta.get('hosted_oda_plugin') and args.action in {'update', 'rollback'}:
                from hosted_oda_cart import require_idle

                require_idle(Path(meta['paths']['state']), check_target_later=True)
            settings = meta.pop('initial_config', None)
            meta.pop('update_operation', None)
            if args.action == 'install' and path.exists():
                if meta.get('hosted_oda_plugin'):
                    raise RuntimeError('existing hosted Oda installation; reopen its current foreground tools or update the original home')
                raise RuntimeError('existing installation; use attach or an explicit stopped-service update')
            if args.action == 'connect-store':
                if not path.exists():
                    raise RuntimeError('connect-store requires a completed installation')
                connect_store(meta, args, home)
                return
            if (home / 'pending-store.json').exists() or ((home / 'maintenance.json').exists() and json.loads((home / 'maintenance.json').read_text()).get('kind') == 'first_store_connection'):
                raise RuntimeError('resume connect-store with its original provider before other maintenance or lifecycle actions')
            if (home / 'maintenance.json').exists() and bounded_json(home / 'maintenance.json').get('kind') == 'rollback' and args.action != 'rollback':
                raise RuntimeError('resume the interrupted rollback before other maintenance')
            if args.prepared_program is not None:
                if not path.exists() or pending.exists() or (home / 'maintenance.json').exists():
                    raise RuntimeError('complete the interrupted update before preparing another program')
                prepared_release = read_program_preparation(home, meta, args.prepared_program)
            if args.action in {'start', 'stop', 'restart', 'run'}:
                lifecycle(meta, args.action); return
            if args.action == 'rollback':
                from runtime_rollback import rollback
                with file_lock(Path(meta['code_root']) / '.installer.lock'):
                    print(json.dumps(rollback(home, meta)))
                return
            if args.action in {'retention-preview', 'retention-apply'}:
                import runtime_retention
                with file_lock(Path(meta['code_root']) / '.installer.lock'), offline(meta):
                    if args.action == 'retention-preview':
                        result = runtime_retention.public_preview(runtime_retention.inventory(home, meta, args.older_than_days))
                    else:
                        result = runtime_retention.apply(home, meta, args.older_than_days, args.retention_review)
                print(json.dumps(result, indent=2))
                return
            if args.action in {'history-preview', 'history-archive', 'history-restore', 'history-rebaseline'}:
                if not path.exists() or pending.exists() or (home / 'maintenance.json').exists():
                    raise RuntimeError('complete the runtime update before history maintenance')
                print(json.dumps(history_command(meta, args.action, args.history_preview, args.backup)))
                return
            if args.action == 'backup':
                if not args.backup:
                    raise RuntimeError('--backup destination is required')
                with offline(meta):
                    print(backup(meta, args.backup))
                return
            if args.action == 'resolve-recipe-conflict':
                if not path.exists() or pending.exists() or (home / 'maintenance.json').exists():
                    raise RuntimeError('complete the runtime update before resolving collection conflicts')
                assert_stopped(meta)
                print(json.dumps(recipe_conflict_command(Path(meta['release']), meta, args.prepared,
                    args.pack_recipe_id, args.expected_revision, args.resolution)))
                return
            if args.action in {'import-recipes', 'import-recipe-pack', 'remove-recipe-collection', 'remove-recipe-pack'}:
                if not path.exists() or pending.exists() or (home / 'maintenance.json').exists():
                    raise RuntimeError('complete the stopped runtime update before changing the recipe collection')
                assert_stopped(meta)
                release = Path(meta['release'])
                if args.action == 'remove-recipe-collection':
                    report = recipe_collection_remove_command(release, meta)
                    print(RECIPE_COLLECTION_NAME + ':', json.dumps(report))
                    return
                local_collection = args.action == 'import-recipe-pack'
                local_removal = args.action == 'remove-recipe-pack'
                preparation = None
                source = args.recipe_pack
                if args.prepared is not None:
                    source, expected, preparation = read_preparation(home, meta, args.prepared)
                else:
                    expected = (
                        recipe_pack_command(release, 'inspect-local', args.recipe_pack)
                        if local_collection or local_removal else latest_recipe_pack()
                    )
                if (
                    args.expected_sha256 is not None
                    and expected['sha256'] != args.expected_sha256
                ):
                    raise RuntimeError('local recipe pack differs from --expected-sha256')
                archive = stage_recipe_pack(release, source, expected)
                try:
                    if local_removal:
                        report = local_recipe_collection_remove_command(release, meta, expected)
                        label = expected.get('display_name', RECIPE_COLLECTION_NAME)
                        print(label + ':', json.dumps(report))
                        return
                    progress(f'Validating collection {expected["pack_version"]} before import.')
                    recipe_pack_command(release, 'preflight', archive, expected=expected)
                    if args.withdrawal_review:
                        if local_collection:
                            preparation = {'withdrawal_review': args.withdrawal_review}
                        if preparation is None:
                            raise RuntimeError('prepare the exact archive before confirming its withdrawals')
                        preparation = {**preparation, 'withdrawal_consent': args.withdrawal_review}
                    progress('Importing the verified collection; keep the service stopped until the command exits.')
                    report = recipe_pack_command(
                        release, 'apply', archive, meta, expected,
                        allow_removals=args.allow_recipe_removals,
                        **({'preparation': preparation} if preparation is not None else {}),
                    )
                    label = expected.get('display_name', RECIPE_COLLECTION_NAME)
                    print(label + ':', json.dumps({key: value for key, value in report.items() if key != 'results'}))
                    if report['status'] != 'complete':
                        raise RuntimeError('recipe import incomplete; committed recipe changes and conflicts preserved; resolve before retrying the same import')
                finally:
                    archive.unlink(missing_ok=True)
                return
        else:
            if args.action != 'install':
                raise RuntimeError('no standalone runtime manifest; discover and explicitly adopt existing paths first')
            manager = 'external' if args.manager == 'external' else native_manager()
            if re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,90}', args.name) is None:
                raise RuntimeError('invalid service name')
            unit = None if manager == 'external' else unit_path(manager, args.name)
            if unit is not None and unit.exists():
                raise RuntimeError('service definition already exists; choose a distinct name after stopping the old owner')
            found = [item for item in discover(home) if item['config'] or item['state'] or item['standalone']]
            if (found or args.config or args.state) and not args.adopt:
                raise RuntimeError('existing data/config discovered; explicit --adopt and exact paths are required')
            if args.adopt and not args.legacy_unit:
                raise RuntimeError('--adopt requires --legacy-unit naming the stopped old owner (or none for restored/offline data)')
            if args.legacy_unit and args.legacy_unit != 'none':
                if manager == 'external':
                    raise RuntimeError('retire the former supervisor separately before external adoption; no automatic manager transfer')
                old_name = args.legacy_unit.removesuffix('.service')
                assert_stopped({'manager': manager, 'name': old_name})
                if manager == 'systemd':
                    enabled = subprocess.run(['systemctl', '--user', 'is-enabled', old_name + '.service'], capture_output=True, text=True).stdout.strip()
                    if enabled not in {'disabled', 'not-found', 'masked'}:
                        raise RuntimeError('old owner must be disabled/masked before adoption; installer does not transfer scheduler/service authority')
                elif unit_path(manager, old_name).exists():
                    raise RuntimeError('old launchd plist must be retired before adoption so it cannot restart at login')
            config_path = Path(args.config or home / 'config.json').expanduser()
            try:
                config_path = config_path.resolve(strict=config_path.is_symlink())
            except FileNotFoundError as exc:
                raise RuntimeError('household config symlink has no target; restore its config before installation') from exc
            paths = {key: str(Path(getattr(args, key) or default).expanduser().resolve()) for key, default in {
                'state': home / 'state', 'socket': home / 'run/service.sock',
                'browser_home': home / 'browser', 'browser_profile': home / 'browser/profile',
                'browser_socket_directory': home / 'browser/run', 'tokens': home / 'tokens',
            }.items()}
            paths['config'] = str(config_path)
            if config_path.exists():
                settings = json.loads(config_path.read_text())
                provider = configured_provider(settings)
                if args.provider and args.provider != provider or args.household and args.household != settings.get('household'):
                    raise RuntimeError('existing config household/provider differs; no implicit conversion')
                if args.oda_plugin is not None and args.oda_plugin != settings.get('hosted_oda_plugin'):
                    raise RuntimeError('existing config uses a different Oda connection; no implicit conversion')
            else:
                if args.adopt or not args.household:
                    raise RuntimeError('new install requires --household; adoption requires an existing config')
                if args.provider is None:
                    args.provider = ask_new_store()
                    if args.provider == 'none':
                        args.initial_store_choice = 'none'
                settings = {'household': args.household, 'instance': 'household', 'provider': args.provider, 'confirmation_policy': 'fresh', 'primary_recipe_library_id': 'builtin', 'recipe_libraries': [{'library_id': 'builtin', 'provider': 'builtin', 'read_only': False}]}
                if args.initial_store_choice is not None:
                    settings['initial_store_choice'] = args.initial_store_choice
                if args.oda_plugin is not None:
                    settings['hosted_oda_plugin'] = args.oda_plugin
            if configured_provider(settings) == 'none' or settings.get('hosted_oda_plugin'):
                paths = {key: value for key, value in paths.items() if key in {'config', 'state', 'socket'}}
            else:
                paths.update(browser_paths(args, configured_provider(settings)))
            code_root = (args.code_root or Path.home() / '.local/lib/meal-concierge' / args.name).expanduser().resolve()
            # No replaceable tree may contain any user data, or vice versa.
            for target in [home, *[Path(v) for k, v in paths.items() if k not in {'browser_binary', 'browser_executable'}]]:
                if target == code_root or target.is_relative_to(code_root) or code_root.is_relative_to(target):
                    raise RuntimeError('code and private data paths must be disjoint')
            meta = {'format': 1, 'home': str(home), 'code_root': str(code_root), 'name': args.name, 'manager': manager, 'unit': str(unit) if unit is not None else None, 'paths': paths, 'runtime_path': os.environ.get('PATH', os.defpath)}
            if settings.get('hosted_oda_plugin'):
                meta['hosted_oda_plugin'] = settings['hosted_oda_plugin']
            if manager != 'external' and active(meta):
                raise RuntimeError('another service already uses this name')
        actual_settings = dict(settings or json.loads(Path(meta['paths']['config']).read_text()))
        actual_settings['provider'] = configured_provider(actual_settings)
        plugin = hosted_oda_plugin(meta, actual_settings)
        managed_store = actual_settings['provider'] != 'none' and plugin is None
        if managed_store:
            meta['browser_launch'] = configured_browser_launch(args, meta)
        if manifest.exists() and managed_store:
            # Validate prerequisites while a healthy owner may still be running.
            # Only after this succeeds do we require the caller to stop it and
            # publish the resolved paths as part of the normal atomic update.
            changing_browser = (
                not all(meta['paths'].get(key) for key in ('browser_binary', 'browser_executable'))
                or args.agent_browser is not None or args.browser_executable is not None
            )
            stored_runtime_path = meta.get('runtime_path', os.defpath)
            runtime_path = (
                merged_runtime_path(stored_runtime_path, os.environ.get('PATH', os.defpath))
                if changing_browser else stored_runtime_path
            )
            checked_browser_paths = browser_paths(
                args, actual_settings['provider'], meta['paths'], runtime_path=runtime_path,
            )
            assert_stopped(meta)
            meta['paths'].update(checked_browser_paths)
            if changing_browser:
                meta['runtime_path'] = runtime_path
        elif manifest.exists():
            assert_stopped(meta)
        socket_limit = 103 if platform.system() == 'Darwin' else 107
        socket_paths = [meta['paths']['socket']] if plugin is None else []
        if managed_store and (actual_settings.get('provider') != 'mathem' or meta['paths'].get('browser_binary')):
            prefix = {'meny': 'meal-concierge-meny-', 'mathem': 'mathem-household-'}.get(actual_settings.get('provider'), 'oda-household-')
            session = prefix + str(actual_settings.get('instance') or 'household')
            socket_paths.append(str(Path(meta['paths']['browser_socket_directory']) / (session + '.sock')))
        if any(len(os.fsencode(p)) > socket_limit for p in socket_paths):
            raise RuntimeError('Unix socket path is too long; choose shorter --socket / --browser-socket-directory paths')
        code_root = Path(meta['code_root'])
        with file_lock(code_root / '.installer.lock'):
            owner = code_root / 'owner.json'
            if owner.exists() and json.loads(owner.read_text()).get('home') != str(home):
                raise RuntimeError('code root belongs to a different installation')
            if not owner.exists():
                if (code_root / 'current').exists():
                    raise RuntimeError('unowned existing code root; use an empty code directory')
                write_json(owner, {'home': str(home)})
            publish(meta, path, home, settings, uv_binary=args.uv, prepared_release=prepared_release)


def publish(meta, path, home, settings, uv_binary=None, prepared_release=None):
    from build_identity import read
    from runtime_rollback import LOCKS, arm, old_identity, preimage_fingerprint, state_fingerprint
    pending = home / 'pending-install.json'
    maintenance = home / 'maintenance.json'
    prior_pending = bounded_json(pending, 8 * 1024 * 1024) if pending.exists() else {}
    operation = prior_pending.get('update_operation')
    code = Path(meta['code_root'])
    hosted_checkout = bool(meta.get('hosted_oda_plugin'))
    if operation is not None:
        release = Path(operation['candidate'])
        if (operation.get('format') not in ((1, 2) if hosted_checkout else (1,))
                or not re.fullmatch(r'[0-9a-f]{32}', operation['id'])
                or release.is_symlink() or release.parent.resolve() != code.resolve()
                or not re.fullmatch(r'release-[0-9a-f]{32}', release.name)
                or prepared_release is not None and Path(prepared_release) != release):
            raise RuntimeError('interrupted update belongs to a different program')
        if candidate_identity(release) != operation['candidate_identity']:
            raise RuntimeError('interrupted candidate changed; preserve the original backup')
    else:
        release = prepared_release or stage_release(code, uv_binary)
    if path.exists() and hosted_checkout:
        from hosted_oda_cart import require_idle

        require_idle(Path(meta['paths']['state']), target_program=Path(release))

    def activate_checkout_journal():
        if hosted_checkout:
            from hosted_oda_cart import require_idle

            require_idle(Path(meta['paths']['state']), target_program=Path(release), activate_checkout=True)

    with offline(meta):
        if operation and operation['phase'] == 'published':
            if bounded_json(path) != operation['published_manifest'] or (code / 'current').resolve() != release.resolve():
                raise RuntimeError('interrupted publication no longer matches the selected runtime')
            activate_checkout_journal()
            record_dots_planning_update(operation, operation['published_manifest'])
            maintenance.unlink(missing_ok=True)
            pending.unlink()
            return
        if path.exists():
            preflight_program(release, meta)
        meta['paths']['maintenance'] = str(maintenance)
        if operation is None:
            # Legacy pending records cannot prove the state of the pre-update
            # installation. They can finish forward but can never arm rollback.
            previous = bounded_json(path) if path.exists() and not prior_pending and not maintenance.exists() else None
            prior = Path(previous['release']) if previous and previous.get('release') else None
            destination = None
            state = Path(meta['paths']['state'])
            config = Path(meta['paths']['config'])
            # Ownership creates state/ and its empty locks even on the first install.
            if not config.exists():
                has_existing_state = state.exists() and any(
                    entry.name not in LOCKS or entry.is_symlink() or not entry.is_file() or entry.stat().st_size
                    for entry in state.iterdir()
                )
                if path.exists() or settings is None or config.is_symlink() or has_existing_state:
                    raise RuntimeError('missing household config; restore the existing config before installation')
            elif state.exists():
                destination = home / 'backups' / ('before-' + uuid.uuid4().hex)
                backup(meta, destination)
                sync_backup_tree(destination)
                print('Offline backup:', destination)
            # Earlier hosted installers must not finalize a pending checkout update.
            operation = {'format': 2 if hosted_checkout else 1, 'id': uuid.uuid4().hex, 'phase': 'prepared', 'candidate': str(release),
                         'candidate_identity': read(release), 'previous_manifest': previous,
                         'prior_identity': old_identity(prior) if prior and prior.is_dir() and destination else None,
                         'backup': str(destination) if destination else None,
                         'preimage_sha256': preimage_fingerprint(destination) if destination else None,
                         'before_state_sha256': state_fingerprint(destination / 'state') if destination else None}
            ledger = previous_dots_planning_ledger(previous)
            if ledger:
                operation['dots_planning_ledger'] = ledger
                ancestor = prior_dots_rollback_baseline(previous)
                if ancestor:
                    operation['dots_planning_ancestor'] = ancestor
            prior_pending = {**meta, 'initial_config': settings, 'update_operation': operation}
            write_json(pending, prior_pending)
        if operation['phase'] not in {'prepared', 'migrated'}:
            raise RuntimeError('interrupted update phase is unknown')
        destination = Path(operation['backup']) if operation['backup'] else None
        if destination and (destination.is_symlink() or destination.parent.resolve() != (home / 'backups').resolve()
                or not re.fullmatch(r'before-[0-9a-f]{32}', destination.name)
                or preimage_fingerprint(destination) != operation['preimage_sha256']):
            raise RuntimeError('original update backup changed; preserve all journals')
        if not Path(meta['paths']['config']).exists():
            write_json(meta['paths']['config'], settings)
        write_json(maintenance, {'candidate': str(release), 'operation': operation['id'],
                                 'reason': 'offline update incomplete; repair before starting'})
    if operation['phase'] == 'prepared':
        # Child owns its locks. A retry of a partially completed migration
        # uses the same selected release and never replaces the original backup.
        migrate(release, {**meta, '_migration_operation': operation['id'], 'home': str(home)})
    with offline(meta):
        prior_pending = bounded_json(pending, 8 * 1024 * 1024)
        operation = prior_pending['update_operation']
        build = candidate_identity(release)
        if build != operation['candidate_identity']:
            raise RuntimeError('candidate changed during migration; preserve the original backup')
        if operation['prior_identity'] is not None and (
                operation['phase'] != 'migrated' or operation.get('after_state_sha256') != state_fingerprint(Path(meta['paths']['state']))):
            operation['prior_identity'] = None
            write_json(pending, prior_pending)
        # The candidate can now resume with its durable maintenance record.
        # Fence old readers before exposing a published phase they can clear.
        activate_checkout_journal()
        write_unit(meta)
        current = code / 'current'
        replacement = current.with_name('.current-' + uuid.uuid4().hex)
        replacement.symlink_to(release.name)
        os.replace(replacement, current)
        if operation['prior_identity'] is not None:
            arm(home, meta, operation['previous_manifest'], destination, release, operation['id'], operation['prior_identity'])
        meta['previous_release'] = meta.get('release')
        meta['release'] = str(release)
        if build.get('installed_runtime_sha256'):
            meta['runtime_identity'] = {key: build[key] for key in ('source_sha256', 'installed_runtime_sha256',
                                        'dependencies_sha256', 'source_commit', 'release_tag', 'source_modified') if key in build}
        write_json(path, meta)
        record_dots_planning_update(operation, meta)
        operation.update(phase='published', published_manifest=meta)
        write_json(pending, prior_pending)
        maintenance.unlink()
        pending.unlink()
    if meta.get('hosted_oda_plugin'):
        current = Path(meta['code_root']) / 'current'
        print(f'Installed hosted Oda. Use {current / "foreground.py"} with --home {home} and tools.')
        return
    if meta.get('manager') == 'external' and configured_provider(
            settings or json.loads(Path(meta['paths']['config']).read_text())) == 'none':
        current = Path(meta['code_root']) / 'current'
        print(f'Foreground tools: {current / "venv/bin/python"} -I -B {current / "foreground.py"} --home {home} tools')
        print('For external service mode, use run and attach through its existing owner.')
        return
    print('Installed, stopped. Start explicitly; attach prints agent configuration without changing it.')
    print('Recipe collection is optional. Use prepare-recipes while running, then import-recipes --prepared ID while stopped.')


if __name__ == '__main__':
    try:
        main()
    except (RuntimeError, OSError, ValueError, subprocess.CalledProcessError) as exc:
        sys.exit(str(exc))
