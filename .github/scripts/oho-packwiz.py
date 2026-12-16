"""Publish only official Forge files that match the binaries on oho."""

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import tomllib
from datetime import date, datetime, time as wall_time, timedelta
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen
from zoneinfo import ZoneInfo


KST = ZoneInfo('Asia/Seoul')
FALIX = 'https://client.falixnodes.net/api/v2/servers/3570466'
MODRINTH = 'https://api.modrinth.com/v2'
FORGE_CDN = 'edge.forgecdn.net'


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def get_json(url, key=None):
    headers = {'Accept': 'application/json', 'User-Agent': 'JBKernix-Packwiz-oho/1.0'}
    if key:
        headers['Authorization'] = f'Bearer {key}'
    with build_opener(NoRedirect).open(Request(url, headers=headers), timeout=25) as response:
        return json.load(response)


def falix(path):
    return get_json(FALIX + path, os.environ['FALIX_API_KEY'])['data']


def event_time(event):
    return datetime.fromisoformat(event['created_at']).astimezone(KST)


def verify_schedule(schedule_id, day, planned_time, action):
    prefix = f'/schedules/{schedule_id}'
    detail = falix(prefix)
    if not detail['is_active'] or detail['is_processing']:
        raise RuntimeError(f'Falix schedule {schedule_id} is disabled or still processing')
    # Take the newest terminal event in the window, so a failure blocks an earlier success.
    start = datetime.combine(day, planned_time, KST)
    end = datetime.combine(day, wall_time(6), KST)
    logs = falix(prefix + '/logs?limit=100')
    terminal = [entry for entry in logs if start <= event_time(entry) < end
                and entry['event'] in {'schedule_completed', 'schedule_failed'}]
    if not terminal:
        raise RuntimeError(f'Falix schedule {schedule_id} has no Sunday completion')
    completed = max(terminal, key=lambda entry: (event_time(entry), entry['id']))
    if completed['event'] != 'schedule_completed' or completed['status'] != 'success':
        raise RuntimeError(f'Falix schedule {schedule_id} failed')
    preceding = [entry for entry in logs if entry['id'] < completed['id']]
    final_task = max(preceding, key=lambda entry: entry['id'], default={})
    if (final_task.get('event'), final_task.get('status'), final_task.get('action')) != (
        'task_completed', 'success', action,
    ) or not start <= event_time(final_task) <= event_time(completed):
        raise RuntimeError(f'Falix schedule {schedule_id} lacks a successful final task')
    print(f'Falix schedule {schedule_id} succeeded at {event_time(completed).isoformat()}', flush=True)


def verify_ready(day, publish, attempts=12):
    earliest_restart = datetime.combine(day, wall_time(4, 50), KST)
    for attempt in range(attempts):
        status = falix('/console/status')
        if status['server_id'] != 3570466 or status['server_name'] != 'oho':
            raise RuntimeError('Falix returned an unexpected server')
        uptime = status.get('resources', {}).get('uptime')
        if status['status'] == 'running' and status['node_ready'] and (
            not publish or isinstance(uptime, (int, float)) and uptime > 0
            and datetime.now(KST) - timedelta(seconds=uptime) >= earliest_restart
        ):
            return
        if attempt < attempts - 1:
            time.sleep(10)
    raise RuntimeError('oho is not ready after its optimization restart')


def mod_filename(value):
    name = re.sub(r'%2b', '+', value, flags=re.IGNORECASE)
    if not re.fullmatch(r'[\w .()+%~\[\]-]+\.jar', name, re.ASCII):
        raise RuntimeError(f'Unexpected JAR filename: {name!r}')
    return name


def file_matches(data, filename, server_hash):
    download = data['download']
    algorithm, expected = download['hash-format'], download['hash'].lower()
    if algorithm == 'sha512':
        return expected == server_hash
    if algorithm not in {'sha1', 'sha256'}:
        raise RuntimeError(f'Unsupported download hash for {filename}')
    url = download.get('url')
    if not url and download.get('mode') == 'metadata:curseforge':
        file_id = str(int(data['update']['curseforge']['file-id']))
        url = f'https://{FORGE_CDN}/files/{file_id[:-3]}/{int(file_id[-3:])}/{quote(filename, safe="")}'
    allowed = {'cdn.modrinth.com', FORGE_CDN, 'mediafilez.forgecdn.net', 'media.forgecdn.net'}
    if not url or urlsplit(url).scheme != 'https' or urlsplit(url).netloc not in allowed:
        raise RuntimeError(f'Unknown download source for {filename}')
    old_hash, new_hash = hashlib.new(algorithm), hashlib.sha512()
    with urlopen(Request(url, headers={'User-Agent': 'JBKernix-Packwiz-oho/1.0'}), timeout=30) as response:
        if urlsplit(response.url).scheme != 'https' or urlsplit(response.url).netloc not in allowed:
            raise RuntimeError(f'Unexpected download host for {filename}')
        for block in iter(lambda: response.read(1024 * 1024), b''):
            old_hash.update(block)
            new_hash.update(block)
    return old_hash.hexdigest() == expected and new_hash.hexdigest() == server_hash


def official_version(mod):
    project_id, version_id = mod.get('project_id'), mod.get('version_id')
    if not mod.get('matched') or not all(re.fullmatch(r'[A-Za-z0-9]{8}', value or '')
                                         for value in (project_id, version_id)):
        raise RuntimeError(f'No verified Modrinth artifact for {mod["filename"]}')
    version = get_json(f'{MODRINTH}/version/{version_id}')
    if (version['project_id'] != project_id or 'forge' not in version['loaders']
            or '1.20.1' not in version['game_versions']):
        raise RuntimeError(f'Incompatible Modrinth release {version_id}')
    filename = mod_filename(mod['filename'])
    matches = [file for file in version['files'] if file['filename'] == filename
               and file['hashes']['sha512'].lower() == mod['hash'] and file['size'] == mod['size']]
    if len(matches) != 1:
        raise RuntimeError(f'Official artifact differs from Falix: {filename}')
    url = matches[0]['url']
    if urlsplit(url).scheme != 'https' or urlsplit(url).netloc != 'cdn.modrinth.com':
        raise RuntimeError(f'Unexpected Modrinth download URL for {filename}')
    return version, url


def mod_entries():
    return {path: tomllib.loads(path.read_text(encoding='utf-8'))
            for path in sorted(Path('mods').glob('*.pw.toml'))}


def plan_changes(installed):
    pack = mod_entries()
    by_name, by_project = {}, {}
    for path, entry in pack.items():
        filename = mod_filename(entry['filename'])
        project = entry.get('update', {}).get('modrinth', {}).get('mod-id')
        if filename in by_name or project and project in by_project:
            raise RuntimeError('Duplicate mod metadata in Packwiz')
        by_name[filename] = path
        if project:
            by_project[project] = path

    seen, changes, active_versions = set(), {}, {}
    for mod in installed:
        filename, project = mod_filename(mod['filename']), mod.get('project_id')
        if not re.fullmatch(r'[a-f0-9]{128}', mod.get('hash') or ''):
            raise RuntimeError(f'No SHA-512 from Falix for {filename}')
        if project:
            if project in active_versions:
                raise RuntimeError(f'Multiple active files for Modrinth project {project}')
            active_versions[project] = mod.get('version_id')
        path = by_name.get(filename)
        project_path = by_project.get(project)
        if path and project_path and path != project_path:
            raise RuntimeError(f'Conflicting Packwiz identity for {filename}')
        if path and file_matches(pack[path], filename, mod['hash']):
            seen.add(path)
            continue
        path = path or project_path
        version, download_url = official_version(mod)
        if path:
            entry = pack[path]
            if entry.get('update', {}).get('modrinth', {}).get('mod-id') != project:
                raise RuntimeError(f'Review marketplace identity before replacing {filename}')
            side, name = entry['side'], entry['name']
        else:
            info = get_json(f'{MODRINTH}/project/{project}')
            if info['server_side'] not in {'required', 'optional'} or info['client_side'] not in {
                'required', 'optional', 'unsupported',
            }:
                raise RuntimeError(f'Review Packwiz side for {filename}')
            side = 'server' if info['client_side'] == 'unsupported' else 'both'
            name, path = info['title'], Path('mods') / f'modrinth-{project}.pw.toml'
        if path in seen or path in changes:
            raise RuntimeError(f'Duplicate target {path}')
        seen.add(path)
        changes[path] = (filename, version, download_url, side, name, mod['hash'])

    absent = [str(path) for path in pack.keys() - seen if pack[path]['side'] != 'client']
    if absent:
        raise RuntimeError('Review mods missing from oho: ' + ', '.join(sorted(absent)))
    for filename, version, *_ in changes.values():
        for dep in version['dependencies']:
            if dep['dependency_type'] != 'required':
                continue
            if dep.get('project_id') not in active_versions or (
                dep.get('version_id') and dep['version_id'] != active_versions[dep['project_id']]
            ):
                raise RuntimeError(f'Unverified required dependency for {filename}')
    return changes


def stage_release(changes):
    quote_toml = lambda value: json.dumps(value, ensure_ascii=False)
    for path, (filename, version, url, side, name, digest) in changes.items():
        path.write_text(
            f'name = {quote_toml(name)}\nfilename = {quote_toml(filename)}\nside = {quote_toml(side)}\n\n'
            f'[download]\nurl = {quote_toml(url)}\nhash-format = "sha512"\nhash = "{digest}"\n\n'
            f'[update.modrinth]\nmod-id = "{version["project_id"]}"\nversion = "{version["id"]}"\n',
            encoding='utf-8',
        )
    manifest = Path('pack.toml')
    old = manifest.read_text(encoding='utf-8')
    major, minor, patch = re.fullmatch(r'(\d+)\.(\d+)\.(\d+)', tomllib.loads(old)['version']).groups()
    next_version = f'{major}.{minor}.{int(patch) + 1}'
    manifest.write_text(re.sub(r'^version\s*=.*$', f'version = "{next_version}"', old, count=1, flags=re.M),
                        encoding='utf-8')
    original_index = tomllib.loads(Path('index.toml').read_text(encoding='utf-8'))
    subprocess.run(['packwiz', 'refresh'], check=True)
    pack = tomllib.loads(manifest.read_text(encoding='utf-8'))
    raw_index = Path('index.toml').read_bytes()
    index = tomllib.loads(raw_index.decode('utf-8'))
    expected_files = {entry['file']: entry for entry in original_index['files']}
    for path in changes:
        expected_files.setdefault(path.as_posix(), {'metafile': True})
    refreshed_files = {entry['file']: entry for entry in index['files']}
    if (len(refreshed_files) != len(index['files']) or refreshed_files.keys() != expected_files.keys()
            or pack['version'] != next_version or pack['index']['file'] != 'index.toml'
            or pack['index']['hash-format'] != 'sha256' or index['hash-format'] != 'sha256'
            or pack['index']['hash'] != hashlib.sha256(raw_index).hexdigest()):
        raise RuntimeError('Packwiz index scope or hash changed unexpectedly')
    for filename, entry in refreshed_files.items():
        if (entry.get('metafile') != expected_files[filename].get('metafile')
                or hashlib.sha256(Path(filename).read_bytes()).hexdigest() != entry['hash']
                or Path(filename) not in changes and entry != expected_files[filename]):
            raise RuntimeError(f'Invalid index entry: {filename}')
    subprocess.run(['git', 'diff', '--check'], check=True)
    subprocess.run(['git', 'add', '--', 'pack.toml', 'index.toml', *map(str, changes)], check=True)
    with open(os.environ['GITHUB_OUTPUT'], 'a', encoding='utf-8') as output:
        print(f'version={next_version}', file=output)


def main():
    publish = os.environ['PUBLISH'] == 'true'
    day = date.fromisoformat(os.environ['SUNDAY'])
    now = datetime.now(KST)
    if day.weekday() != 6 or day > now.date() or (publish and day != now.date()):
        raise RuntimeError('Only a current Korean Sunday can publish; validation may use a past Sunday')
    if not os.environ.get('FALIX_API_KEY'):
        raise RuntimeError('Configure the FALIX_API_KEY Actions secret')
    verify_schedule(35986, day, wall_time(4), 'addon_update')
    verify_schedule(35942, day, wall_time(4, 50), 'power')
    verify_ready(day, publish)
    installed = [mod for mod in falix('/addons?detailed=true') if mod['type'] == 'mods' and mod['enabled']]
    if not installed:
        raise RuntimeError('Falix returned no enabled mods')
    changes = plan_changes(installed)
    if not changes:
        print(f'{len(installed)} enabled mods match Packwiz; no release required')
        return
    print('Verified changes: ' + ', '.join(change[0] for change in changes.values()))
    stage_release(changes)
    if publish:
        verify_ready(day, publish, attempts=1)
        current = [mod for mod in falix('/addons?detailed=true') if mod['type'] == 'mods' and mod['enabled']]
        fingerprint = lambda mods: sorted((mod['filename'], mod.get('hash') or '') for mod in mods)
        if fingerprint(current) != fingerprint(installed):
            raise RuntimeError('oho mod files changed during validation')


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        sys.exit(f'Packwiz sync stopped: {error}')
