#!/usr/bin/env python3

from pathlib import Path
import json
import os
import re
import subprocess
import tempfile
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[1]


def workflow(name):
    data = yaml.safe_load((ROOT / '.github/workflows' / name).read_text())
    return data, data.get('on', data.get(True))


class SharedGlibcEntrypoints(unittest.TestCase):
    def test_release_probe_prefers_ga_from_either_upstream(self):
        data, _ = workflow('spc-download.yml')
        probe = next(step['run'] for step in data['jobs']['download']['steps'] if step.get('id') == 'probe-upstream')
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            curl = root / 'curl'
            curl.write_text("""#!/bin/bash
case "${!#}" in
    *php.net*) value=$OFFICIAL ;;
    */pie/releases/latest) value='{"tag_name":"1.5.5"}' ;;
    *) value=$TAGS ;;
esac
[[ $value != offline ]] || exit 22
echo "$value"
""")
            curl.chmod(0o755)
            cases = [
                ({'error': 'Unknown version'}, ['8.6.0RC7', '8.6.0', '8.6.1RC1'], '8.6.0'),
                ('offline', ['8.6.0RC7', '8.6.0', '8.6.1RC1'], '8.6.0'),
                ({'8.6.0': {}}, 'offline', '8.6.0'),
                ({'error': 'Unknown version'}, ['8.6.0beta3', '8.6.0RC1', '8.5.13'], '8.6.0beta3'),
                ('offline', 'offline', None),
            ]
            for official, tags, expected in cases:
                with self.subTest(official=official, tags=tags):
                    environment = dict(os.environ, PATH=temporary + os.pathsep + os.environ['PATH'], PHP_MINORS='8.6',
                        GITHUB_RUN_ID='123', GITHUB_TOKEN='fixture',
                        OFFICIAL=official if official == 'offline' else json.dumps(official),
                        TAGS=tags if tags == 'offline' else json.dumps([{'ref': 'refs/tags/php-' + tag} for tag in tags]))
                    result = subprocess.run(['bash', '-c', probe], cwd=root, env=environment, capture_output=True, text=True)
                    if expected is None:
                        self.assertNotEqual(result.returncode, 0)
                    else:
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertEqual(json.loads((root / 'downloads/.spc-meta.json').read_text())['php_versions'], {'8.6': expected})

    def test_reuse_only_glibc_requests_reach_both_compilation_guards(self):
        data, events = workflow('build-rpm-modular-packages.yml')
        for event in ('workflow_dispatch', 'workflow_call'):
            self.assertFalse(events[event]['inputs']['reuse_only']['default'])
        jobs = [job for job in data['jobs'].values() if 'MODE' in job.get('env', {})]
        self.assertEqual(len(jobs), 2)
        for job in jobs:
            self.assertEqual(job['env']['NO_COMPILE'], '${{ inputs.reuse_only || false }}')
        action = yaml.safe_load((ROOT / '.github/actions/php-payload/action.yml').read_text())
        restore = next(step for step in action['runs']['steps'] if step.get('id') == 'payload-cache')
        self.assertEqual(restore['with']['fail-on-cache-miss'], "${{ env.NO_COMPILE == 'true' }}")

    def test_debian_forwards_to_the_single_glibc_workflow(self):
        data, events = workflow('build-deb-forgejo.yml')
        self.assertNotIn('repository_dispatch', events)
        self.assertEqual(set(data['jobs']), {'build'})
        job = data['jobs']['build']
        self.assertEqual(job['uses'], './.github/workflows/build-rpm-modular-packages.yml')
        self.assertEqual(job['secrets'], 'inherit')
        self.assertNotIn('steps', job)
        inputs = events['workflow_dispatch']['inputs']
        self.assertEqual(set(job['with']), set(inputs) | {'formats'})
        self.assertEqual(job['with']['formats'], 'deb')
        for name in inputs:
            self.assertEqual(job['with'][name], '${{ inputs.' + name + ' }}')
        self.assertFalse(inputs['bump']['default'])
        self.assertFalse(events['workflow_call']['inputs']['bump']['default'])
        self.assertFalse(inputs['publish']['default'])
        self.assertFalse(events['workflow_call']['inputs']['publish']['default'])

    def test_automatic_source_updates_dispatch_glibc_once(self):
        data, events = workflow('spc-download.yml')
        steps = [step for job in data['jobs'].values() for step in job.get('steps', [])]
        trigger = next(step for step in steps if step.get('name') == 'Trigger downstream workflows')
        dispatch = trigger['run']
        self.assertTrue(events['workflow_dispatch']['inputs']['publish']['default'])
        self.assertFalse(events['workflow_dispatch']['inputs']['bump']['default'])
        self.assertEqual(trigger['env']['PUBLISH'], "${{ github.event_name == 'schedule' || inputs.publish }}")
        self.assertEqual(trigger['env']['BUMP'], "${{ inputs.bump || false }}")
        self.assertIn('build-rpm-modular-packages.yml build-apk-forgejo.yml', dispatch)
        self.assertNotIn('build-deb-forgejo.yml', dispatch)
        self.assertIn('downloads_run_id="$GITHUB_RUN_ID"', dispatch)
        with tempfile.TemporaryDirectory(prefix='spp-dispatch-test-') as directory:
            root = Path(directory)
            capture = root / 'calls.jsonl'
            gh = root / 'gh'
            gh.write_text('#!/usr/bin/python3\nimport json,os,sys\n'
                          'with open(os.environ["CAPTURE"], "a") as output:\n'
                          ' output.write(json.dumps(sys.argv[1:]) + "\\n")\n')
            gh.chmod(0o755)
            cases = [('review/single-el8', 'false', 'false'), ('review/single-el8', 'true', 'false'),
                     ('review/single-el8', 'true', 'true'), ('master', 'true', 'false')]
            for branch, publish, bump in cases:
                with self.subTest(branch=branch, publish=publish, bump=bump):
                    capture.write_text('')
                    environment = dict(os.environ, PATH=directory + os.pathsep + os.environ['PATH'],
                                       CAPTURE=str(capture), GITHUB_RUN_ID='12345',
                                       GITHUB_REF_NAME=branch, PUBLISH=publish, BUMP=bump)
                    subprocess.run(['/bin/bash', '-c', dispatch], check=True, env=environment)
                    calls = [json.loads(line) for line in capture.read_text().splitlines()]
                    fields = ['-f', 'mode=incremental', '-f', 'downloads_run_id=12345',
                              '-f', 'publish=' + publish, '-f', 'bump=' + bump]
                    self.assertEqual(calls, [['workflow', 'run', target, '--ref', branch, *fields] for target in
                                            ['build-rpm-modular-packages.yml', 'build-apk-forgejo.yml']])

    def test_producer_filters_select_only_relevant_successful_job_names(self):
        cases = [
            ('build-rpm-modular-packages.yml', ['Build libs shared (alma8-x86_64)', 'Repackage libraries (alma8-arm64)'], ['alma8-x86_64', 'alma8-arm64']),
            ('build-apk-forgejo.yml', ['Build libs shared (x86_64)', 'Build libs shared (arm64)'], ['x86_64', 'arm64']),
        ]
        for filename, names, expected in cases:
            with self.subTest(workflow=filename):
                data, _ = workflow(filename)
                script = next(step['run'] for step in data['jobs']['compute-build-matrix']['steps'] if step.get('id') == 'filter')
                self.assertIn('publication.py successful-jobs', script)
                substitution = re.search(r"\| sed -nE '([^']+)'", script).group(1)
                selected = subprocess.run(['sed', '-nE', substitution], input='\n'.join([*names, 'Unrelated job']) + '\n',
                                          text=True, capture_output=True, check=True)
                self.assertEqual(selected.stdout.splitlines(), expected)
        native, _ = workflow('package-glibc.yml')
        ready = native['jobs']['ready']
        self.assertEqual(ready['permissions'], {'actions': 'read', 'contents': 'read'})
        self.assertIn('publication.py successful-jobs', next(step['run'] for step in ready['steps'] if step.get('id') == 'filter'))

    def test_optional_mirror_cannot_bypass_cohort_validation(self):
        data, _ = workflow('package-glibc.yml')
        publisher = data['jobs']['publish']['uses']
        steps = yaml.safe_load((ROOT / publisher).read_text())['jobs']['publish-glibc']['steps']
        publish = next(step for step in steps if step.get('name') == 'Publish each validated PHP stream independently')
        self.assertTrue(publish['run'].endswith('publication.py publish-available'))
        self.assertFalse(publish.get('continue-on-error', False))

    def test_apk_expressions_reference_declared_inputs_and_job_dependencies(self):
        data, events = workflow('build-apk-forgejo.yml')
        declared = events['workflow_dispatch']['inputs']
        for job in data['jobs'].values():
            text = json.dumps(job)
            self.assertTrue(set(re.findall(r'inputs\.([a-z_]+)', text)) <= set(declared))
            dependencies = job.get('needs', [])
            dependencies = [dependencies] if isinstance(dependencies, str) else dependencies
            self.assertTrue(set(re.findall(r'needs\.([a-z-]+)', text)) <= set(dependencies))


if __name__ == '__main__':
    unittest.main()
