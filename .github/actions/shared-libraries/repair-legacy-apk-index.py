#!/usr/bin/env python3
"""Move the pinned APKs with malformed constraints out of the active indexes."""

import argparse
import hashlib
import io
import json
import os
from email.message import Message
from pathlib import Path
import re
import runpy
import tempfile
from types import SimpleNamespace
from urllib.parse import quote


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
HOST = 'https://git.henderkes.com'
OWNERS = ('82', '83', '84', '85', '86')
ARCHITECTURES = {'arm64': 'aarch64', 'x86_64': 'x86_64'}
PLAN = HERE / 'legacy-apk-index-plan.json'


def archive_url(owner, branch, identity):
    name, version, architecture = identity
    filename = quote(f'{name}-{version}.apk', safe='')
    return f'{HOST}/api/packages/{owner}/alpine/{branch}/php-zts/{architecture}/{filename}'


def read_archive(request, url):
    with request('get', url) as response:
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.content


def snapshot(freeze, owner, architecture):
    args = SimpleNamespace(type='apk', arch=architecture, php=f'8.{owner[1]}', el=None, base_url=None)
    return freeze['snapshot_inventory'](args, refresh=True)


def checksums(snapshot):
    return {(row['name'], row['version'], row['architecture']): row['published_checksum']['value']
            for row in snapshot['inventory']}


def validate_archive(data, identity, control, digest, freeze, helper):
    if data is None or hashlib.sha256(data).hexdigest() != digest:
        raise RuntimeError(f'Archive bytes differ from the pinned SHA-256: {identity}')
    if freeze['apk_control_checksum'](data) != control:
        raise RuntimeError(f'Archive control checksum differs from the native index: {identity}')
    with tempfile.NamedTemporaryFile(suffix='.apk') as archive:
        archive.write(data)
        archive.flush()
        if helper['package_metadata'](archive.name, 'alpine') != identity:
            raise RuntimeError(f'Unexpected package identity: {identity}')


def preserve(request, owner, entries, before, freeze, helper, apply):
    for identity, control, digest in entries:
        if identity in before and before[identity] != control:
            raise RuntimeError(f'Active index checksum changed: {owner}/{identity}')
        archived_url = archive_url(owner, 'legacy', identity)
        archived = read_archive(request, archived_url)
        if archived is None:
            archive = read_archive(request, archive_url(owner, 'main', identity))
            validate_archive(archive, identity, control, digest, freeze, helper)
            if apply:
                url = f'{HOST}/api/packages/{owner}/alpine/legacy/php-zts'
                with io.BytesIO(archive) as upload, request('put', url, files={'file': upload}) as response:
                    if response.status_code not in (201, 409):
                        raise RuntimeError(f'Cannot preserve {owner}/{identity}: HTTP {response.status_code}')
                archived = read_archive(request, archived_url)
                if archived is None:
                    raise RuntimeError(f'Preserved archive is unavailable: {owner}/{identity}')
        if archived is not None:
            validate_archive(archived, identity, control, digest, freeze, helper)
        print(f'{owner}/{identity[2]} {identity[0]} {identity[1]}: {"archive verified" if apply else "source verified"}', flush=True)


def remove_from_active(request, owner, entries, before, freeze, architecture):
    expected = before.copy()
    for identity, _, _ in entries:
        if identity not in before:
            continue
        with request('delete', archive_url(owner, 'main', identity)) as response:
            if response.status_code not in (204, 404):
                raise RuntimeError(f'Cannot remove active entry {owner}/{identity}: HTTP {response.status_code}')
        expected.pop(identity)
    updated = snapshot(freeze, owner, architecture)
    if checksums(updated) != expected:
        raise RuntimeError(f'Active index changed outside the planned removals: {owner}/{architecture}')
    print(f'{owner}/{architecture}: verified active index with {len(expected)} retained entries', flush=True)
    return updated


def download_keys(request, destination):
    destination.mkdir(parents=True, exist_ok=True)
    for owner in OWNERS:
        with request('get', f'{HOST}/api/packages/{owner}/alpine/key') as response:
            response.raise_for_status()
            headers = Message()
            headers['Content-Disposition'] = response.headers['Content-Disposition']
            name = headers.get_filename()
            if not name or not re.fullmatch(r'[A-Za-z0-9@._-]+\.rsa\.pub', name):
                raise RuntimeError('Unexpected public signing key filename')
            (destination / name).write_bytes(response.content)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--arch', choices=ARCHITECTURES, required=True)
    parser.add_argument('--keys', type=Path)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    password = os.environ.get('FORGEJO_PASSWORD')
    if args.apply and (not password or os.environ.get('GITHUB_ACTIONS') != 'true'):
        raise RuntimeError('Apply requires the authenticated publication runner')
    helper = runpy.run_path(str(ROOT / 'bin/forgejo-helper'))
    freeze = runpy.run_path(str(ROOT / 'bin/freeze-migration-baseline.py'))
    state = runpy.run_path(str(HERE / 'repository-state.py'))
    plan = json.loads(PLAN.read_text())
    pending = {}
    for owner in OWNERS:
        entries = [((name, version, architecture), control, digest)
                   for target, architecture, name, version, control, digest in plan
                   if target == owner and architecture == ARCHITECTURES[args.arch]]
        if not entries:
            continue
        stream = f'8.{owner[1]}'
        retained = state['load']('apk', args.arch, stream)
        if retained:
            current = retained['baseline']['consumer_versions'][stream]
            if any(current.get(name) == version for (name, version, _), _, _ in entries):
                raise RuntimeError(f'Repair would remove a current package: {owner}/{args.arch}')
        before = checksums(snapshot(freeze, owner, args.arch))
        auth = (owner, password) if args.apply else None
        request = lambda method, url, **kwargs: helper['registry_request'](method, url, auth=auth, **kwargs)
        preserve(request, owner, entries, before, freeze, helper, args.apply)
        pending[owner] = (entries, before, retained, stream)
    if args.apply:
        for owner, (entries, before, retained, stream) in pending.items():
            request = lambda method, url, **kwargs: helper['registry_request'](method, url, auth=(owner, password), **kwargs)
            updated = remove_from_active(request, owner, entries, before, freeze, args.arch)
            if retained:
                retained['snapshots'][stream] = updated
                state['save'](retained)
    if args.keys:
        download_keys(helper['registry_request'], args.keys)


if __name__ == '__main__':
    main()
