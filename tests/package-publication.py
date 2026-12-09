#!/usr/bin/env python3
import contextlib
import io
import json
import os
from pathlib import Path
import re
import runpy
import zipfile
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / '.github/actions/shared-libraries'))
import publication


class Publication(unittest.TestCase):
    def test_plan_download_retries_transport_errors_without_partial_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            destination = Path(temporary) / 'plans'
            calls = []
            def download(command, **kwargs):
                staging = Path(command[-1])
                self.assertEqual(list(staging.iterdir()), [])
                calls.append(command)
                if len(calls) == 1:
                    (staging / 'partial.json').write_text('partial')
                    return subprocess.CompletedProcess(command, 1, '', 'HTTP 502: Server Error')
                (staging / 'complete.json').write_text('verified plan')
                return subprocess.CompletedProcess(command, 0, '', '')
            with patch.object(publication.subprocess, 'run', download), patch.object(publication.time, 'sleep'):
                publication.download_plans('static-php/packages', 123, destination)
            self.assertEqual(len(calls), 2)
            self.assertEqual([p.name for p in destination.iterdir()], ['complete.json'])
            for error, attempts in [('HTTP 503: unavailable', 3), ('HTTP 404: expired', 1)]:
                with patch.object(publication.subprocess, 'run', return_value=subprocess.CompletedProcess([], 1, '', error)) as run, patch.object(publication.time, 'sleep'):
                    with self.assertRaisesRegex(RuntimeError, error):
                        publication.download_plans('static-php/packages', 123, Path(temporary) / 'failed')
                    self.assertEqual(run.call_count, attempts)

    def test_api_retries_only_transient_http_errors(self):
        for code, attempts in [(502, 3), (429, 3), (403, 1), (404, 1)]:
            failure = HTTPError('https://api.github.com/test', code, 'fixture', {}, None)
            with patch.object(publication, 'urlopen', side_effect=failure) as fetch, patch.object(publication.time, 'sleep'):
                with self.assertRaises(HTTPError):
                    publication.api('test')
                self.assertEqual(fetch.call_count, attempts)

    def test_successful_jobs_retries_a_failed_page_and_keeps_only_successes(self):
        endpoint = 'https://api.github.com/repos/static-php/packages/actions/runs/123/jobs'
        first_page = endpoint + '?per_page=100&filter=all'
        next_page = first_page + '&page=2'
        first = io.BytesIO(json.dumps({'jobs': [
            {'name': 'Build libs shared (arm64)', 'conclusion': 'success', 'run_attempt': 1},
            {'name': 'Build libs shared (x86_64)', 'conclusion': 'success', 'run_attempt': 1},
        ]}).encode())
        first.headers = {'Link': f'<{next_page}>; rel="next"'}
        second = io.BytesIO(json.dumps({'jobs': [
            {'name': 'DEB caller / Nested caller / Package libraries (deb alma8-arm64)', 'conclusion': 'success', 'run_attempt': 2},
            {'name': 'Build libs shared (x86_64)', 'conclusion': 'failure', 'run_attempt': 2},
            {'name': 'Skipped target', 'conclusion': 'skipped', 'run_attempt': 2},
        ]}).encode())
        second.headers = {}
        output = io.StringIO()
        with patch.object(publication, 'urlopen', side_effect=[first, HTTPError(next_page, 502, 'fixture', {}, None), second]) as fetch, \
                patch.object(publication.time, 'sleep'), patch.object(sys, 'argv', ['publication.py', 'successful-jobs']), \
                patch.dict(os.environ, GITHUB_API_URL='https://api.github.com', GITHUB_REPOSITORY='static-php/packages', GITHUB_RUN_ID='123'), \
                contextlib.redirect_stdout(output):
            publication.main()
        self.assertEqual(output.getvalue().splitlines(), ['Build libs shared (arm64)', 'Package libraries (deb alma8-arm64)'])
        self.assertEqual([call.args[0].full_url for call in fetch.call_args_list], [first_page, next_page, next_page])

    def test_published_upgrade_matrix_retries_only_selected_native_cells(self):
        workflow = yaml.safe_load((ROOT / '.github/workflows/verify-published-upgrades.yml').read_text())
        step = workflow['jobs']['prepare']['steps'][0]
        script = step['run'].split("python3 - <<'PY'\n", 1)[1].rsplit('\nPY', 1)[0]
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / 'output'
            for selection, count in [('', 30), ('rpm:arm64:8.2,apk:x86_64:8.4,rpm:arm64:8.2', 2)]:
                environment = dict(os.environ, SELECTED_TARGETS=selection, GITHUB_OUTPUT=str(output))
                subprocess.run([sys.executable, '-c', script], env=environment, check=True)
                fields = dict(line.split('=', 1) for line in output.read_text().splitlines())
                self.assertEqual(len(json.loads(fields['matrix'])['include']), count)
                self.assertEqual(fields['any'], 'true')
                output.unlink()
            rejected = subprocess.run([sys.executable, '-c', script], env=dict(os.environ,
                SELECTED_TARGETS='rpm:wrong:8.4', GITHUB_OUTPUT=str(output)), stderr=subprocess.PIPE)
            self.assertNotEqual(rejected.returncode, 0)
            self.assertFalse(output.exists())

    def test_retained_metadata_uses_bounded_verified_ranges(self):
        reader = runpy.run_path(str(ROOT / '.github/actions/shared-libraries/artifact-json.py'))
        data = io.BytesIO()
        with zipfile.ZipFile(data, 'w') as archive:
            archive.writestr('metadata.json', '{"schema": 1}')
            archive.writestr('unused-sdk.tar.zst', bytes(2 * 1024 * 1024))
        raw = data.getvalue()
        ranges = []
        def request(session, method, url, **kwargs):
            if method == 'HEAD':
                return Mock(status_code=200, headers={'Content-Length': str(len(raw))})
            match = re.fullmatch(r'bytes=(\d+)-(\d+)', kwargs['headers']['Range'])
            start, end = map(int, match.groups())
            ranges.append((start, end))
            return Mock(status_code=206, headers={'Content-Range': f'bytes {start}-{end}/{len(raw)}'},
                content=raw[start:end + 1])
        with patch.dict(reader['RemoteZip'].__init__.__globals__, request=request):
            with zipfile.ZipFile(reader['RemoteZip']('https://artifact.test/file')) as archive:
                self.assertEqual(json.loads(archive.read('metadata.json')), {'schema': 1})
        self.assertLess(sum(end - start + 1 for start, end in ranges), len(raw) // 2)

    def test_retained_metadata_transport_retries_transient_errors(self):
        reader = runpy.run_path(str(ROOT / '.github/actions/shared-libraries/artifact-json.py'))
        response = Mock(status_code=200)
        session = Mock()
        session.request.side_effect = [Mock(status_code=502), reader['requests'].ConnectionError('reset'), response]
        with patch.dict(reader['request'].__globals__, time=Mock()):
            self.assertIs(reader['request'](session, 'GET', 'https://artifact.test'), response)
        self.assertEqual(session.request.call_count, 3)

    def test_publication_and_builds_queue_without_replacing_waiting_runs(self):
        for name in ('publish-package-cohort.yml', 'build-rpm-modular-packages.yml', 'build-apk-forgejo.yml'):
            workflow = yaml.safe_load((ROOT / '.github/workflows' / name).read_text())
            self.assertEqual(workflow['concurrency']['queue'], 'max')
            self.assertFalse(workflow['concurrency']['cancel-in-progress'])

    def test_artifact_api_paginates_without_the_gh_executable(self):
        requests = []
        def response(request, timeout):
            requests.append(request)
            page = io.BytesIO(json.dumps({'artifacts': [{'id': len(requests)}]}).encode())
            page.headers = {'Link': '<https://api.github.com/repos/test/packages/artifacts?page=2>; rel="next"'} if len(requests) == 1 else {}
            return page
        with patch.object(publication, 'urlopen', side_effect=response), patch.dict(os.environ, {'GH_TOKEN': 'test-token', 'GITHUB_API_URL': 'https://api.github.com'}):
            self.assertEqual(publication.api('repos/test/packages/artifacts', paginate=True), [{'artifacts': [{'id': 1}]}, {'artifacts': [{'id': 2}]}])
        self.assertEqual(requests[1].full_url, 'https://api.github.com/repos/test/packages/artifacts?page=2')
        self.assertEqual(requests[0].get_header('Authorization'), 'Bearer test-token')

    def test_publication_output_is_live_and_saved_before_process_exits(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            signal = root / 'continue'
            log = root / 'publication.log'
            class LiveOutput(io.StringIO):
                def write(self, value):
                    if 'Uploading 1/2' in value:
                        self.saved_before_exit = 'Uploading 1/2' in log.read_text()
                        signal.touch()
                    return super().write(value)
            output = LiveOutput()
            script = ('import pathlib,sys,time\nprint("Uploading 1/2: first.apk", flush=True)\n'
                      'deadline = time.monotonic() + 5\n'
                      'while not pathlib.Path(sys.argv[1]).exists():\n'
                      ' if time.monotonic() > deadline: sys.exit(2)\n'
                      ' time.sleep(0.01)\n'
                      'print("Uploading 2/2: second.apk", file=sys.stderr, flush=True)\nsys.exit(3)\n')
            with contextlib.redirect_stdout(output), self.assertRaises(subprocess.CalledProcessError) as error:
                publication.run_logged([sys.executable, '-c', script, str(signal)], os.environ.copy(), log)
            self.assertEqual(error.exception.returncode, 3)
            self.assertTrue(output.saved_before_exit)
            self.assertEqual(output.getvalue(), log.read_text())
            self.assertIn('Uploading 2/2: second.apk', output.getvalue())

    def test_rpm_upload_targets_only_real_el8_and_refreshes_metadata(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            log = root / 'commands.jsonl'
            stub = '#!/usr/bin/env python3\nimport json,os,sys\nwith open(os.environ["COMMAND_LOG"], "a") as log:\n log.write(json.dumps(sys.argv) + "\\n")\n'
            for name in ('ssh', 'rsync'):
                path = root / name
                path.write_text(stub)
                path.chmod(0o755)
            environment = dict(os.environ, TYPE='rpm', MODE='full', LIBRARIES='', RPM_HOST='test-host',
                RPM_DIRECTORY='/mnt/data/rpm/aarch64/el8', COMMAND_LOG=str(log), PATH=str(root) + os.pathsep + os.environ['PATH'])
            (root / 'rpm-upload-files').write_bytes(b'new.rpm\0')
            (root / 'bin').symlink_to(ROOT / 'bin', target_is_directory=True)
            subprocess.run(['bash', str(ROOT / '.github/actions/shared-libraries/run.sh'), 'publish-rpm'],
                           cwd=root, env=environment, check=True, input='', text=True, capture_output=True)
            commands = [json.loads(line) for line in log.read_text().splitlines()]
            self.assertEqual(len(commands), 3)
            self.assertIn("test ! -L '/mnt/data/rpm/aarch64/el8'", commands[0][-1])
            self.assertEqual(commands[1][-1], 'test-host:/mnt/data/rpm/aarch64/el8/')
            self.assertNotIn('--delete', commands[1])
            update = commands[2][-1]
            self.assertIn('"$python" - --platform el8 --arch', update)
            self.assertIn('createrepo_c --update --retain-old-md-by-age 2h .; modifyrepo_c --mdtype=modules modules.yaml repodata', update)
            for forbidden in ('.php-zts', '/el9', '/el10', ' ln ', ' mv ', ' rm '):
                self.assertNotIn(forbidden, json.dumps(commands))
            (root / 'rpm-upload-files').write_bytes(b'')
            subprocess.run(['bash', str(ROOT / '.github/actions/shared-libraries/run.sh'), 'publish-rpm'],
                           cwd=root, env=environment, check=True, capture_output=True)
            repeated = [json.loads(line) for line in log.read_text().splitlines()][3:]
            self.assertTrue(all(Path(command[0]).name == 'ssh' for command in repeated))
            environment['RPM_DIRECTORY'] = '/mnt/data/rpm/aarch64/el9'
            result = subprocess.run(['bash', str(ROOT / '.github/actions/shared-libraries/run.sh'), 'publish-rpm'],
                                    cwd=ROOT, env=environment, capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(len(log.read_text().splitlines()), 3 + len(repeated))

    def test_failed_validation_preflight_and_upload_do_not_stop_other_streams(self):
        for kind in ('rpm', 'deb', 'apk'):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                library = root / 'cohort' / f'shared-libs-{kind}-target'
                library.mkdir(parents=True)
                (library / 'shared-library-plan.json').write_text(json.dumps({'abi_break': True,
                    'php_requests': {f'8.{n}': {'full': True} for n in range(2, 7)}}))
                events = []
                def verify(source, library, kind, scope):
                    events.append((scope[0], 'verify'))
                    if scope == ['8.2']:
                        raise RuntimeError('missing native receipt')
                def run(command, environment, log):
                    stream = environment['PUBLICATION_PHP_STREAMS']
                    phase = command[-1]
                    events.append((stream, phase))
                    if stream == '8.4' and phase in ('upload', 'publish-rpm'):
                        with log.open('a') as output:
                            output.write('::warning::Skipping upload of example.apk: Cannot verify example: connection reset\n'
                                         'Traceback:\n  caller\n  publisher\n  raise RuntimeError\nRuntimeError: cohort rejected\n')
                    if stream == '8.3' and phase == 'publish' or stream == '8.4' and phase in ('upload', 'publish-rpm'):
                        raise subprocess.CalledProcessError(1, command)
                    if phase in ('upload', 'publish-rpm'):
                        dist = root / 'dist' / kind
                        dist.mkdir(parents=True, exist_ok=True)
                        (dist / 'upload-count').write_text('1' if stream == '8.5' else '0')
                        (root / 'rpm-upload-files').write_bytes(b'new.rpm\0' if stream == '8.5' else b'')
                previous = Path.cwd()
                try:
                    os.chdir(root)
                    output = io.StringIO()
                    with patch.object(publication, 'prune_consumers'), patch.object(publication, 'verify_upgrades', side_effect=verify), \
                            patch.object(publication, 'assemble'), patch.object(publication, 'run_logged', side_effect=run), \
                            patch.dict(os.environ, {'GITHUB_STEP_SUMMARY': str(root / 'summary')}), contextlib.redirect_stdout(output):
                        self.assertFalse(publication.publish_available(root / 'cohort', kind, 'target'))
                        self.assertIn('::error::', output.getvalue())
                        primary_summary = (root / 'summary').read_text()
                        self.assertIn('publication-' + kind + '-target-php8.4.log', primary_summary)
                        self.assertEqual([stream for stream, phase in events if phase == 'record-repository'], ['8.5', '8.6'])
                        self.assertEqual([stream for stream, phase in events if phase == 'invalidate-repository'], ['8.4'])
                finally:
                    os.chdir(previous)
                upload = 'publish-rpm' if kind == 'rpm' else 'upload'
                self.assertNotIn(('8.2', 'publish'), events)
                self.assertNotIn(('8.3', upload), events)
                for stream in ('8.5', '8.6'):
                    self.assertLess(events.index((stream, 'verify')), events.index((stream, 'publish')))
                    self.assertLess(events.index((stream, 'publish')), events.index((stream, upload)))
                self.assertIn('PHP 8.5: published', primary_summary)
                self.assertIn('PHP 8.6: skipped (already published)', primary_summary)

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='spp-publication-')
        self.addCleanup(self.temporary.cleanup)
        self.plans = Path(self.temporary.name)
        self.run = {'id': 42, 'repository': {'full_name': 'static-php/packages'},
                    'head_repository': {'full_name': 'static-php/packages'}, 'head_branch': 'master',
                    'path': '.github/workflows/build-rpm-modular-packages.yml',
                    'head_sha': 'a' * 40, 'status': 'completed', 'conclusion': 'success', 'event': 'workflow_dispatch'}
        self.artifacts = []

    def artifact(self, name, expired=False):
        artifact = {'name': name, 'id': len(self.artifacts) + 1, 'expired': expired}
        self.artifacts.append(artifact)
        return artifact

    def plan(self, arch='x86_64', family='glibc', selection=None):
        target = ('alma8-' if family == 'glibc' else '') + arch
        name = 'shared-plans-' + family + '-' + target
        directory = self.plans / name
        directory.mkdir()
        image = 'ghcr.io/static-php/packages-builder-' + ('rhel-8' if family == 'glibc' else 'alpine') + '@sha256:' + 'b' * 64
        metadata = {'arch': arch, 'target': target, 'image': image, 'source_run_id': '123',
                    'package_images': {'rpm': image, 'deb': 'ghcr.io/static-php/packages-packager-debian@sha256:' + 'c' * 64}}
        (directory / 'target.json').write_text(json.dumps(metadata))
        selection = selection or {'libraries': ['zlib'], 'php_requests': {'8.4': {'full': True}, '8.6': {'packages': ['imagick']}}}
        plan = {'format_selection': {'rpm': selection, 'deb': selection}} if family == 'glibc' else selection
        (directory / 'shared-library-plan.json').write_text(json.dumps(plan))
        self.artifact(name)
        for kind in (['rpm', 'deb'] if family == 'glibc' else ['apk']):
            self.artifact('shared-libs-' + kind + '-' + target)
            requests = selection.get('php_requests', {})
            for stream in requests:
                self.artifact('shared-consumers-' + kind + '-' + target + '-php' + stream)
            if not requests and selection.get('libraries'):
                self.artifact('shared-validation-' + kind + '-' + target + '-php8.4')
        return directory

    def state(self, kind='rpm'):
        return publication.inspect_run(self.run, self.artifacts, 'static-php/packages', 'master', kind)

    def test_format_matrix_pins_multiple_builds_and_rejects_overlapping_cohorts(self):
        self.plan()
        first = (self.state(), self.plans)
        self.run['id'], self.artifacts = 43, []
        self.plan(arch='arm64')
        second = (self.state(), self.plans)
        values = publication.batch_matrix([first, second])
        self.assertEqual({(row['arch'], row['build-run-id']) for row in values}, {('x86_64', '42'), ('arm64', '43')})
        selected, = publication.batch_matrix([first, second], selected_arch='arm64')
        self.assertEqual(selected['publication-id'], 'build43')
        with self.assertRaisesRegex(RuntimeError, 'Multiple build cohorts'):
            publication.batch_matrix([first, first])

    def test_run_id_lists_reject_invalid_or_repeated_builds(self):
        for value in ('', '0', '42,no', '42,42', '42;command'):
            with self.subTest(value=value), self.assertRaises(RuntimeError):
                publication.run_ids(value)
        self.assertEqual(publication.run_ids('42, 43'), ['42', '43'])

    def test_rpm_and_deb_publish_independently_from_one_build(self):
        self.plan()
        self.plan(arch='arm64')
        rpm, deb = [publication.publication_matrix(self.state(kind), self.plans) for kind in ['rpm', 'deb']]
        self.assertEqual(len(rpm), 2)
        self.assertEqual(len(deb), 2)
        for first, second in zip(rpm, deb):
            self.assertEqual(first['target'], second['target'])
            self.assertEqual(first['image'], second['image'])
            self.assertEqual(first['source-run-id'], '123')
            self.assertNotEqual(first['package-image'], second['package-image'])
            self.assertEqual(first['package-image-digest'], 'b' * 64)
            self.assertEqual(second['package-image-digest'], 'c' * 64)
            self.assertFalse(set(first['artifact-ids'].split(',')) & set(second['artifact-ids'].split(',')))
        self.assertEqual({value['type'] for value in rpm}, {'rpm'})
        self.assertEqual({value['type'] for value in deb}, {'deb'})

    def test_apk_uses_its_native_build_and_pinned_image(self):
        self.run['path'] = '.github/workflows/build-apk-forgejo.yml'
        self.plan(family='apk')
        value, = publication.publication_matrix(self.state('apk'), self.plans)
        self.assertEqual(value['type'], 'apk')
        self.assertEqual(value['target'], 'x86_64')
        self.assertEqual(value['package-image'], value['image'])
        self.assertIn('packages-builder-alpine@sha256:', value['image'])
        with self.assertRaisesRegex(RuntimeError, 'supported glibc'):
            self.state('deb')

    def test_retry_selects_only_requested_architecture_and_stream_artifacts(self):
        self.plan()
        self.plan(arch='arm64')
        selected, = publication.publication_matrix(self.state('deb'), self.plans, 'arm64', '8.6')
        self.assertEqual(selected['arch'], 'arm64')
        ids = set(selected['artifact-ids'].split(','))
        names = {a['name'] for a in self.artifacts if str(a['id']) in ids}
        self.assertEqual(names, {'shared-libs-deb-alma8-arm64', 'shared-consumers-deb-alma8-arm64-php8.6'})

    def test_owner_library_only_publication_requires_each_owners_validation_artifact(self):
        self.plan(selection={'libraries': ['zlib'], 'library_streams': ['8.3', '8.6'],
                             'php_requests': {'8.6': {'packages': ['curl']}}})
        self.artifact('shared-validation-deb-alma8-x86_64-php8.3')
        selected, = publication.publication_matrix(self.state('deb'), self.plans)
        ids = set(selected['artifact-ids'].split(','))
        self.assertEqual({a['name'] for a in self.artifacts if str(a['id']) in ids}, {
            'shared-libs-deb-alma8-x86_64', 'shared-validation-deb-alma8-x86_64-php8.3',
            'shared-consumers-deb-alma8-x86_64-php8.6'})
        selected, = publication.publication_matrix(self.state('deb'), self.plans, selected_php='8.3')
        ids = set(selected['artifact-ids'].split(','))
        self.assertEqual({a['name'] for a in self.artifacts if str(a['id']) in ids}, {
            'shared-libs-deb-alma8-x86_64', 'shared-validation-deb-alma8-x86_64-php8.3'})
        self.artifacts = [a for a in self.artifacts if 'shared-validation-deb-' not in a['name']]
        with self.assertRaisesRegex(RuntimeError, 'No complete retained'):
            publication.publication_matrix(self.state('deb'), self.plans, selected_php='8.3')

    def test_selected_stream_retry_never_publishes_other_streams(self):
        source = self.plans / 'cohort'
        library = source / 'shared-libs-apk-arm64'
        library.mkdir(parents=True)
        (library / 'shared-library-plan.json').write_text(json.dumps({'php_requests': {'8.2': {'full': True}, '8.3': {'full': True}}}))
        previous = Path.cwd()
        try:
            os.chdir(self.plans)
            def assemble(_source, destination, kind, scope):
                destination.mkdir(parents=True)
                (destination / 'upload-count').write_text('1')
            with patch.object(publication, 'prune_consumers'), patch.object(publication, 'assemble', side_effect=assemble), \
                    patch.object(publication, 'verify_upgrades') as verify, patch.object(publication, 'run_logged') as run, \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertTrue(publication.publish_available(source, 'apk', 'arm64', selected_php='8.2'))
            verify.assert_called_once_with(source, library, 'apk', ['8.2'])
            self.assertEqual([call.args[1]['PUBLICATION_PHP_STREAMS'] for call in run.call_args_list], ['8.2', '8.2', '8.2'])
            self.assertEqual(run.call_args_list[-1].args[0][-1], 'record-repository')
            self.assertEqual(json.loads((self.plans / 'log/publication-apk-arm64.json').read_text()), ['8.2'])
        finally:
            os.chdir(previous)

    def test_publication_digest_rejects_tags_and_malformed_hashes(self):
        image = 'ghcr.io/static-php/packages-packager-debian'
        self.assertEqual(publication.image_digest(image + '@sha256:' + 'a' * 64), 'a' * 64)
        for suffix in ['', ':latest', '@sha256:short', '@sha256:' + 'z' * 64, '@sha256:' + 'a' * 64 + '@extra']:
            with self.subTest(suffix=suffix), self.assertRaisesRegex(RuntimeError, 'pinned by SHA256'):
                publication.image_digest(image + suffix)

    def test_debian_wrapper_run_is_supported(self):
        self.run['path'] = '.github/workflows/build-deb-forgejo.yml'
        self.plan()
        self.assertEqual(self.state('deb')['family'], 'glibc')

    def test_one_failed_architecture_does_not_block_a_complete_cohort(self):
        self.run['conclusion'] = 'failure'
        self.plan()
        self.plan(arch='arm64')
        self.artifacts = [item for item in self.artifacts if item['name'] != 'shared-consumers-rpm-alma8-arm64-php8.6']
        with contextlib.redirect_stderr(io.StringIO()) as warnings:
            values = publication.publication_matrix(self.state(), self.plans)
        self.assertEqual({value['target'] for value in values}, {'alma8-x86_64', 'alma8-arm64'})
        self.assertIn('Skipping unavailable stream: shared-consumers-rpm-alma8-arm64-php8.6', warnings.getvalue())
        self.assertEqual(len(publication.publication_matrix(self.state('deb'), self.plans)), 2)

    def test_expired_consumer_does_not_block_other_streams(self):
        self.plan()
        for item in self.artifacts:
            if item['name'] == 'shared-consumers-rpm-alma8-x86_64-php8.4':
                item['expired'] = True
        with contextlib.redirect_stderr(io.StringIO()):
            value, = publication.publication_matrix(self.state(), self.plans)
        self.assertEqual(len(value['artifact-ids'].split(',')), 2)
        self.assertEqual(value['php-versions'], '8.6')

    def test_expired_plans_and_builds_without_packages_fail_clearly(self):
        with self.assertRaisesRegex(RuntimeError, 'No retained build plans'):
            self.state()
        self.plan()
        for item in self.artifacts:
            item['expired'] = True
        with self.assertRaisesRegex(RuntimeError, 'expired'):
            self.state()

    def test_library_only_publication_requires_native_validation(self):
        self.plan(selection={'libraries': ['zlib'], 'php_requests': {}})
        value, = publication.publication_matrix(self.state(), self.plans)
        self.assertEqual(len(value['artifact-ids'].split(',')), 2)
        self.artifacts = [item for item in self.artifacts if not item['name'].startswith('shared-validation-rpm-')]
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaisesRegex(RuntimeError, 'No complete'):
            publication.publication_matrix(self.state(), self.plans)

    def test_format_without_planned_changes_is_not_published(self):
        directory = self.plan()
        plan = json.loads((directory / 'shared-library-plan.json').read_text())
        plan['format_selection']['rpm'] = {'libraries': [], 'php_requests': {}}
        (directory / 'shared-library-plan.json').write_text(json.dumps(plan))
        with self.assertRaisesRegex(RuntimeError, 'No complete retained rpm'):
            publication.publication_matrix(self.state(), self.plans)
        self.assertEqual(len(publication.publication_matrix(self.state('deb'), self.plans)), 1)

    def test_untrusted_invalid_and_wrong_workflow_runs_are_rejected(self):
        self.plan()
        for key, value in [('head_repository', {'full_name': 'other/packages'}), ('head_branch', 'feature'),
                           ('event', 'pull_request'), ('path', '.github/workflows/build-images.yml'),
                           ('status', 'in_progress'), ('conclusion', 'skipped'), ('head_sha', 'bad')]:
            with self.subTest(key=key), self.assertRaises(RuntimeError):
                publication.inspect_run(dict(self.run, **{key: value}), self.artifacts, 'static-php/packages', 'master', 'rpm')

    def test_running_build_can_publish_already_staged_cohorts(self):
        self.plan()
        self.artifacts = [item for item in self.artifacts
                          if item['name'] != 'shared-consumers-rpm-alma8-x86_64-php8.6']
        for status in ('queued', 'pending', 'waiting', 'in_progress'):
            with self.subTest(status=status):
                self.run.update(status=status, conclusion=None)
                state = self.state()
                selected = publication.publication_matrix(state, self.plans, selected_php='8.4')
                self.assertEqual(len(selected), 1)
                with self.assertRaisesRegex(RuntimeError, 'No complete retained'):
                    publication.publication_matrix(state, self.plans, selected_php='8.6')

    def test_cancelled_run_retains_its_completed_package_cohorts(self):
        self.plan()
        expected = publication.publication_matrix(self.state(), self.plans)
        self.run['conclusion'] = 'cancelled'
        self.assertEqual(publication.publication_matrix(self.state(), self.plans), expected)

    def test_duplicate_artifact_names_are_rejected(self):
        self.plan()
        self.artifact(self.artifacts[0]['name'])
        with self.assertRaisesRegex(RuntimeError, 'Ambiguous'):
            self.state()

    def test_target_and_image_must_match_supported_builds(self):
        directory = self.plan()
        path = directory / 'target.json'
        original = json.loads(path.read_text())
        for key, value in [('target', 'alma10-x86_64'), ('arch', 'unknown'), ('source_run_id', ''),
                           ('image', 'untrusted/image@sha256:' + 'a' * 64),
                           ('package_images', {'rpm': 'ghcr.io/static-php/packages-builder-rhel-8:latest'})]:
            with self.subTest(key=key), self.assertRaises(RuntimeError):
                path.write_text(json.dumps(dict(original, **{key: value})))
                publication.publication_matrix(self.state(), self.plans)

    def test_downloaded_cohort_cannot_mix_targets_or_source_snapshots(self):
        directory = self.plan()
        (directory / 'shared-library-plan.json').write_text(json.dumps({'type': 'rpm'}))
        target = json.loads((directory / 'target.json').read_text())
        args = [directory, 'rpm', target['target'], target['arch'], target['image'], target['source_run_id']]
        publication.verify_target(*args)
        for index, wrong in [(1, 'deb'), (2, 'alma8-arm64'), (3, 'arm64'), (4, 'another-image'), (5, '124')]:
            changed = args.copy()
            changed[index] = wrong
            with self.subTest(index=index), self.assertRaises(RuntimeError):
                publication.verify_target(*changed)

    def test_preparation_paginates_and_pins_artifact_ids(self):
        plan = self.plan()
        data = io.BytesIO()
        with zipfile.ZipFile(data, 'w') as archive:
            for filename in ('target.json', 'shared-library-plan.json'):
                archive.writestr(filename, (plan / filename).read_bytes())
        with patch.object(publication, 'api', side_effect=[self.run, [{'artifacts': self.artifacts[:2]}, {'artifacts': self.artifacts[2:]}]]) as api, \
                patch.object(publication, 'read_plan_archive', return_value=data.getvalue()):
            with patch.object(sys, 'argv', ['publication.py', 'prepare', '--run-ids', '42', '--type', 'rpm',
                                          '--repository', 'static-php/packages', '--branch', 'master']), \
                    contextlib.redirect_stdout(io.StringIO()) as printed:
                publication.main()
        self.assertTrue(api.call_args_list[1].args[1])
        fields = dict(line.split('=', 1) for line in printed.getvalue().splitlines())
        entry, = json.loads(fields['matrix'])['include']
        wanted = {str(item['id']) for item in self.artifacts if item['name'].startswith(('shared-libs-rpm-', 'shared-consumers-rpm-'))}
        self.assertEqual(set(entry['artifact-ids'].split(',')), wanted)
        self.assertEqual(entry['build-run-id'], '42')


class WorkflowContracts(unittest.TestCase):
    def setUp(self):
        self.workflow = yaml.safe_load((ROOT / '.github/workflows/publish-packages.yml').read_text())
        self.publisher = yaml.safe_load((ROOT / '.github/workflows/publish-package-cohort.yml').read_text())

    def test_publication_failures_block_their_jobs(self):
        self.assertNotIn('continue-on-error', self.workflow['jobs']['prepare'])
        for name in ['publish-glibc', 'publish-apk']:
            job = self.publisher['jobs'][name]
            self.assertNotIn('continue-on-error', job)
            publish = next(step for step in job['steps'] if step['name'] == 'Publish each validated PHP stream independently')
            self.assertFalse(publish.get('continue-on-error', False))
            diagnostics = next(step for step in job['steps'] if step['name'] == 'Upload publication diagnostics')
            self.assertEqual(diagnostics['if'], '${{ !cancelled() }}')

    def test_format_dispatch_and_existing_builds_use_the_same_publisher(self):
        inputs = self.workflow[True]['workflow_dispatch']['inputs']
        self.assertEqual(inputs['format']['options'], ['rpm', 'deb', 'apk'])
        self.assertEqual(set(inputs), {'format', 'build_run_id', 'arch', 'php_version'})
        self.assertEqual(inputs['arch']['default'], 'all')
        self.assertEqual(inputs['php_version']['default'], 'all')
        self.assertEqual(set(self.workflow['jobs']), {'prepare', 'publish'})
        declared = self.publisher[True]['workflow_call']['inputs']
        required = {name for name, value in declared.items() if value.get('required')}
        for name in ['package-glibc.yml', 'build-apk-forgejo.yml', 'publish-packages.yml']:
            jobs = yaml.safe_load((ROOT / '.github/workflows' / name).read_text())['jobs']
            job = jobs['publish']
            self.assertEqual(job['uses'], './.github/workflows/publish-package-cohort.yml')
            self.assertEqual(job['secrets'], 'inherit')
            self.assertTrue(required <= set(job['with']) <= set(declared))
            self.assertFalse(set(job) & {'steps', 'runs-on', 'container', 'env', 'concurrency'})
            self.assertIn('!cancelled()', job['if'])
            self.assertFalse(job['strategy']['fail-fast'])
            if name == 'publish-packages.yml':
                self.assertEqual(job['with']['build-run-id'], '${{ matrix.build-run-id }}')
                self.assertEqual(job['with']['php-versions'], '${{ matrix.php-versions }}')
                self.assertEqual(job['with']['publication-id'], '${{ matrix.publication-id }}')
                self.assertEqual(job['with']['artifact-ids'], '${{ matrix.artifact-ids }}')
                self.assertEqual(job['with']['source-run-id'], '${{ matrix.source-run-id }}')
            elif name == 'package-glibc.yml':
                self.assertEqual(job['with']['source-run-id'], '${{ matrix.source_run_id }}')
            else:
                self.assertEqual(job['with']['source-run-id'], '${{ needs.setup-matrix.outputs.downloads-run-id }}')
            if name != 'build-apk-forgejo.yml':
                self.assertEqual(job['with']['package-image-digest'], '${{ matrix.package-image-digest }}')
        self.assertEqual(self.publisher['concurrency'], {
            'group': "${{ format('shared-publish-{0}-{1}', inputs.format, inputs.target) }}", 'cancel-in-progress': False, 'queue': 'max'})
        self.assertNotIn('container', self.publisher['jobs']['publish-apk'])
        self.assertEqual(self.publisher['jobs']['publish-glibc']['container']['image'],
                         "ghcr.io/static-php/${{ inputs.format == 'rpm' && 'packages-builder-rhel-8' || 'packages-packager-debian' }}@sha256:${{ inputs.package-image-digest }}")
        self.assertEqual(self.publisher['jobs']['publish-glibc']['steps'], self.publisher['jobs']['publish-apk']['steps'])

    def test_publisher_reads_inherited_secrets_directly(self):
        inputs = self.publisher[True]['workflow_call']['inputs']
        self.assertFalse(set(inputs) & {'rpm-ssh-key', 'rpm-signing-key', 'rpm-signing-password'})
        self.assertFalse((ROOT / '.github/actions/publish-packages/action.yml').exists())
        steps = self.publisher['jobs']['publish-glibc']['steps']
        ssh = next(step for step in steps if step['name'] == 'Set up SSH key')
        signing = next(step for step in steps if step['name'] == 'Publish each validated PHP stream independently')
        self.assertEqual(ssh['with']['ssh-private-key'], '${{ secrets.GITHUBRPMHENDERKESPRIVATEKEY }}')
        self.assertEqual(signing['env']['RPM_SIGNING_KEY'], '${{ secrets.DEB_GPG_PRIVATE_KEY }}')
        self.assertEqual(signing['env']['RPM_SIGNING_PASSWORD'], '${{ secrets.DEB_GPG_PASSWORD }}')

    def test_publication_never_compiles_and_checks_receipts_before_signing(self):
        steps = self.publisher['jobs']['publish-glibc']['steps']
        names = [step['name'] for step in steps]
        self.assertLess(names.index('Verify selected build target'), names.index('Publish each validated PHP stream independently'))
        self.assertNotIn('bin/spp', json.dumps(self.workflow))
        download = next(step for step in steps if step['name'] == 'Download staged native packages')['with']
        self.assertEqual(download['artifact-ids'], '${{ inputs.artifact-ids || steps.selected-artifacts.outputs.ids }}')
        self.assertNotIn('pattern', download)
        self.assertEqual(download['github-token'], '${{ github.token }}')

    def test_artifacts_needed_for_later_publication_last_seven_days(self):
        retained = {'Stage target plan', 'Stage RPM library packages', 'Stage DEB library packages',
                    'Stage validated consumer packages', 'Stage library packages', 'Stage consumer packages'}
        for name in ['build-rpm-modular-packages.yml', 'build-apk-forgejo.yml']:
            data = yaml.safe_load((ROOT / '.github/workflows' / name).read_text())
            for job in data['jobs'].values():
                for step in job.get('steps', []):
                    if step.get('name') in retained:
                        self.assertEqual(step['with']['retention-days'], 7)

    def test_yaml_actions_expressions_and_shell_contracts(self):
        groups = [job.get('steps', []) for data in [self.workflow, self.publisher] for job in data['jobs'].values()]
        for steps in groups:
            for step in steps:
                if 'uses' in step and not step['uses'].startswith('./'):
                    self.assertRegex(step['uses'], r'@[a-f0-9]{40}$')
                if 'run' in step:
                    script = re.sub(r'\$\{\{.*?\}\}', 'VALUE', step['run'])
                    result = subprocess.run(['bash', '-n'], input=script, text=True, capture_output=True)
                    self.assertEqual(result.returncode, 0, result.stderr)
        for job in self.workflow['jobs'].values():
            needs = job.get('needs', [])
            needs = [needs] if isinstance(needs, str) else needs
            self.assertTrue(set(re.findall(r'needs\.([a-z-]+)', json.dumps(job))) <= set(needs))
        self.assertEqual(self.publisher['defaults']['run']['shell'], 'bash')


if __name__ == '__main__':
    unittest.main()
