"""Run with: python3 -m unittest discover -s yocto/meta-pionix-cloud/tests -v."""

import copy
import json
from pathlib import Path
import tempfile
import textwrap
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import yaml


LAYER = Path(__file__).resolve().parents[1]
CLASS = (LAYER / 'classes/cloudconnector-install.bbclass').read_text()


def run_task(name, data):
    body = CLASS.split('python %s() {\n' % name, 1)[1].split('\n}', 1)[0]

    def fatal(message):
        raise ValueError(message)

    namespace = {
        'd': data,
        'bb': SimpleNamespace(
            fatal=fatal, warn=lambda _: None,
            parse=SimpleNamespace(mark_dependency=lambda *_: None),
        ),
    }
    exec('def task():\n' + textwrap.indent(textwrap.dedent(body), '    '), namespace)
    namespace['task']()


class Data(dict):
    def getVar(self, name):
        return self.get(name)

    def setVar(self, name, value):
        self[name] = value


class InstallTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.work = self.root / 'work'
        self.dest = self.root / 'dest'
        self.work.mkdir()
        self.config = self.root / 'config.yaml'
        self.data = Data(
            WORKDIR=str(self.work), D=str(self.dest),
            CLOUDCONNECTOR_CONFIG_FILE=str(self.config),
            bindir='/usr/bin', sysconfdir='/etc',
        )
        self.plugin = {
            'id': 'rig',
            'source': {'type': 'oci', 'name': 'cc-plugin-rig'},
        }
        self.unit = 'lib/systemd/system/cloud-connector.service'
        self.tmpfiles = self.dest / 'etc/tmpfiles.d/cloud-connector-rig.conf'
        (self.work / 'cloud-connector.service').write_text(
            '[Service]\n@SUPPLEMENTARY_GROUPS_BLOCK@\n'
        )
        self.chown = patch('subprocess.check_call')
        self.chown.start()
        self.addCleanup(self.chown.stop)

    def configure(self, plugins):
        self.config.write_text(yaml.safe_dump({
            'device': {'installation': {
                'registry': 'registry.example',
                'cloud_connector': {'name': 'cloud-connector'},
            }},
            'cloud_connector': {'plugins': {'libraries': plugins}},
        }))
        run_task('__anonymous', self.data)
        artifacts = [(self.work / 'cc', 'cloud-connector')]
        for plugin in json.loads(self.data['OCI_PLUGINS_JSON']):
            artifacts.append((self.work / 'plugins' / plugin['source']['_qualified_name'],
                              'cc-plugin-rig'))
        for directory, entrypoint in artifacts:
            directory.mkdir(parents=True, exist_ok=True)
            (directory / 'oci.json').write_text(json.dumps({'entrypoint': entrypoint}))
            (directory / entrypoint).write_text('binary')
            if entrypoint == 'cc-plugin-rig':
                (directory / 'rig').write_text('cli')

    def test_enabled_defaults_match_runtime_and_explicit_false_disables_grants(self):
        for enabled in (None, True, False):
            with self.subTest(enabled=enabled):
                plugin = copy.deepcopy(self.plugin)
                if enabled is not None:
                    plugin['enabled'] = enabled
                plugin['config'] = {'tpm_tcti': 'device:/dev/tpmrm0'}
                self.configure([plugin])
                active = '' if enabled is False else '1'
                self.assertEqual(self.data['CLOUDCONNECTOR_RIG_ENABLED'], active)
                self.assertEqual(self.data['CLOUDCONNECTOR_TPM_DEVICE_USED'], active)
                if self.tmpfiles.exists():
                    self.tmpfiles.unlink()
                run_task('do_install', self.data)
                self.assertEqual(self.tmpfiles.exists(), enabled is not False)
                unit = (self.dest / self.unit).read_text()
                self.assertEqual('SupplementaryGroups=agent' in unit, enabled is not False)
                if enabled is not False:
                    self.assertEqual(self.tmpfiles.read_text(),
                                     'd /run/cloud-connector-rig-private 0700 cloud-connector cloud-connector -\n'
                                     'd /data/cloud-connector-rig 0700 cloud-connector cloud-connector -\n'
                                     'd /run/cloud-connector-rig 2750 cloud-connector agent -\n')

    def test_custom_pause_file_does_not_change_parent_ownership(self):
        for pause_file in ('/data/scheduling_paused', '/data/shared/pause',
                           '/var/lib/shared/pause', '/data/rig/pause',
                           '/data/rig\nd /etc 0777 root root -/pause'):
            with self.subTest(pause_file=pause_file):
                plugin = dict(self.plugin, config={'pause_file': pause_file})
                self.configure([plugin])
                run_task('do_install', self.data)
                self.assertEqual(self.tmpfiles.read_text(),
                                 'd /run/cloud-connector-rig-private 0700 cloud-connector cloud-connector -\n'
                                 'd /run/cloud-connector-rig 2750 cloud-connector agent -\n')

    def test_non_rig_plugins_keep_opt_in_grants(self):
        for name in ('systemd', 'rauc-updater', 'enrollment'):
            for enabled in (None, False, True):
                with self.subTest(plugin=name, enabled=enabled):
                    plugin = {
                        'id': name,
                        'source': {'type': 'oci', 'name': 'cc-plugin-' + name},
                        'config': {'tpm_tcti': 'device:/dev/tpmrm0'},
                    }
                    if enabled is not None:
                        plugin['enabled'] = enabled
                    self.configure([plugin])
                    for flag, active in (
                        ('SYSTEMD_JOURNAL_ACCESS', name == 'systemd'),
                        ('CLOUDCONNECTOR_SYSTEMD_PLUGIN_ENABLED', name == 'systemd'),
                        ('CLOUDCONNECTOR_RAUC_UPDATER_ENABLED', name == 'rauc-updater'),
                        ('CLOUDCONNECTOR_TPM_DEVICE_USED', True),
                    ):
                        self.assertEqual(self.data[flag], '1' if enabled is True and active else '')
                    run_task('do_install', self.data)
                    unit = (self.dest / self.unit).read_text()
                    self.assertEqual('systemd-journal' in unit, enabled is True and name == 'systemd')
                    self.assertNotIn('agent', unit)

    def test_agent_group_requires_an_enabled_rig_using_it(self):
        custom = dict(self.plugin, config={'socket_group': 'custom'})
        for enabled in (None, True, False):
            with self.subTest(enabled=enabled):
                default = dict(self.plugin, id='other', config={'runtime_dir': '/run/other', 'pause_file': '/data/other/pause'})
                if enabled is not None:
                    default['enabled'] = enabled
                custom['enabled'] = enabled is False
                self.configure([custom, default])
                run_task('do_install', self.data)
                unit = (self.dest / self.unit).read_text()
                self.assertEqual('SupplementaryGroups=agent' in unit, enabled is not False)

    def test_disabled_rig_instances_share_cli_link(self):
        for source in ('cc-plugin-rig', 'other.example/cc-plugin-rig'):
            with self.subTest(source=source):
                second = dict(self.plugin, id='other-rig', enabled=False, source={
                    'type': 'oci', 'name': source,
                }, config={'runtime_dir': '/run/other-rig', 'pause_file': '/data/other/pause'})
                self.configure([self.plugin, second])
                run_task('do_install', self.data)
                cli = self.dest / 'usr/bin/rig'
                self.assertEqual(str(cli.readlink()), '/opt/pionix/registry.example/cc-plugin-rig/rig')
                for plugin in json.loads(self.data['OCI_PLUGINS_JSON']):
                    binary = self.dest / 'opt/pionix' / plugin['source']['_qualified_name'] / 'rig'
                    self.assertEqual(binary.stat().st_mode & 0o777, 0o755)

    def test_multiple_enabled_rigs_are_rejected_at_parse_time(self):
        for source in ('cc-plugin-rig', 'other.example/cc-plugin-rig:stable'):
            for config in ({}, {'runtime_dir': '/run/other-rig'},
                           {'runtime_dir': '/run/other-rig',
                            'pause_file': '/data/cloud-connector-rig/scheduling_paused.tmp'},
                           {'runtime_dir': '/run/other-rig', 'pause_file': '/data/other/pause'}):
                for enabled in (None, True):
                    with self.subTest(source=source, config=config, enabled=enabled):
                        second = dict(self.plugin, id='other-rig', config=config,
                                      source={'type': 'oci', 'name': source})
                        if enabled is not None:
                            second['enabled'] = enabled
                        with self.assertRaisesRegex(ValueError, 'only one enabled rig plugin.*charger'):
                            self.configure([self.plugin, second])
                        self.assertFalse(self.dest.exists())

    def test_disabled_rig_does_not_reserve_runtime_or_pause_paths(self):
        for config in ({}, {'runtime_dir': '/run/other-rig', 'pause_file': '/data/other/pause'}):
            with self.subTest(config=config):
                self.configure([self.plugin, dict(self.plugin, id='other-rig',
                                                  enabled=False, config=config)])
                run_task('do_install', self.data)
                self.assertEqual(self.tmpfiles.read_text(),
                                 'd /run/cloud-connector-rig-private 0700 cloud-connector cloud-connector -\n'
                                 'd /data/cloud-connector-rig 0700 cloud-connector cloud-connector -\n'
                                 'd /run/cloud-connector-rig 2750 cloud-connector agent -\n')

    def test_runtime_directory_is_validated_before_any_tmpfiles_rule_is_written(self):
        invalid = (
            '/run', '/run/', '/run/..', '/run/../etc', '/run/rig/../../etc',
            '/run/rig/..', '/run/./rig', '/run//rig', '/etc/rig', '/runner/rig',
            'run/rig', '/run/rig\nd /etc 0777 root root -', '/run/rig name',
            '/run/%H', '/run/rig\\x2f..', '', None,
        )
        for runtime_dir in invalid:
            with self.subTest(runtime_dir=runtime_dir):
                plugin = dict(self.plugin, id='invalid', config={'runtime_dir': runtime_dir})
                self.configure([plugin])
                with self.assertRaisesRegex(ValueError, 'strict child of /run'):
                    run_task('do_install', self.data)
                self.assertFalse(self.tmpfiles.exists())
        plugin = dict(self.plugin, config={'runtime_dir': '/run/rig-1/status.v2'})
        self.configure([plugin])
        run_task('do_install', self.data)
        self.assertEqual(self.tmpfiles.read_text(),
                         'd /run/cloud-connector-rig-private 0700 cloud-connector cloud-connector -\n'
                         'd /data/cloud-connector-rig 0700 cloud-connector cloud-connector -\n'
                         'd /run/rig-1/status.v2 2750 cloud-connector agent -\n')

    def test_pause_file_cannot_replace_runtime_endpoints_or_sidecars(self):
        for runtime in ('/run/cloud-connector-rig', '/run/custom-rig'):
            endpoints = (runtime, runtime + '/status.sock', runtime + '/status.pb',
                         runtime + '/status.tmp', '/run/cloud-connector-rig-private',
                         '/run/cloud-connector-rig-private/instance.lock')
            for endpoint in endpoints:
                for suffix in ('', '.tmp', '.corrupt', '/state', '/./state', '//state'):
                    with self.subTest(runtime=runtime, pause_file=endpoint + suffix):
                        self.configure([dict(self.plugin, config={
                            'runtime_dir': runtime, 'pause_file': endpoint + suffix,
                        })])
                        with self.assertRaisesRegex(ValueError, 'overlaps a rig runtime endpoint'):
                            run_task('do_install', self.data)
                        self.assertFalse(self.tmpfiles.exists())
        for pause_file in ('/run/cloud-connector-rig/status',
                           '/run/./cloud-connector-rig/status.sock/state',
                           '//run/cloud-connector-rig-private/instance.lock/state',
                           '/run/cloud-connector-rig/status/.',
                           '/run/cloud-connector-rig/pause'):
            self.configure([dict(self.plugin, config={'pause_file': pause_file})])
            with self.assertRaisesRegex(ValueError, 'overlaps a rig runtime endpoint'):
                run_task('do_install', self.data)
        for pause_file in ('relative/pause', '/run/rig/../cloud-connector-rig/status.sock'):
            self.configure([dict(self.plugin, config={'pause_file': pause_file})])
            with self.assertRaisesRegex(ValueError, 'absolute without parent components'):
                run_task('do_install', self.data)

    def test_runtime_directory_cannot_be_under_pause_file_or_sidecars(self):
        for suffix in ('', '.tmp', '.corrupt'):
            with self.subTest(suffix=suffix):
                self.configure([dict(self.plugin, config={
                    'runtime_dir': '/run/rig/pause' + suffix + '/nested',
                    'pause_file': '/run/rig/pause/.',
                })])
                with self.assertRaisesRegex(ValueError, 'overlaps a rig runtime endpoint'):
                    run_task('do_install', self.data)
                self.assertFalse(self.tmpfiles.exists())

    def test_pause_file_can_use_similarly_named_runtime_siblings(self):
        for pause_file in ('/run/cloud-connector-rig-other/pause',
                           '/run/cloud-connector-rig-private-other/pause'):
            with self.subTest(pause_file=pause_file):
                self.configure([dict(self.plugin, config={'pause_file': pause_file})])
                run_task('do_install', self.data)
                self.assertTrue(self.tmpfiles.exists())

    def test_socket_group_is_validated_before_any_generated_grant_is_written(self):
        invalid = (
            'agent root', 'agent\troot', ' agent', 'agent ', 'agent\n',
            'agent -\nd /etc 0777 root root', 'agent\nUser=root',
            'agent\rUser=root', '', None, 123, 'Agent', '1agent', '-agent',
            'agent.name', 'a' * 33,
        )
        for group in invalid:
            with self.subTest(socket_group=group):
                plugin = dict(self.plugin, id='invalid', config={
                    'socket_group': group, 'runtime_dir': '/run/invalid-rig',
                    'pause_file': '/data/invalid-rig/pause',
                })
                self.configure([plugin])
                with self.assertRaisesRegex(ValueError, 'socket_group must be one Linux group name'):
                    run_task('do_install', self.data)
                self.assertFalse(self.tmpfiles.exists())
                self.assertEqual((self.dest / self.unit).read_text(),
                                 '[Service]\n@SUPPLEMENTARY_GROUPS_BLOCK@\n')

    def test_custom_socket_groups_do_not_grant_service_credentials(self):
        for group in ('a', '_', '_rig-1', 'a' * 32, 'docker', 'disk', 'shadow'):
            with self.subTest(socket_group=group):
                self.configure([dict(self.plugin, config={'socket_group': group})])
                run_task('do_install', self.data)
                self.assertEqual(self.tmpfiles.read_text(),
                                 'd /run/cloud-connector-rig-private 0700 cloud-connector cloud-connector -\n'
                                 'd /data/cloud-connector-rig 0700 cloud-connector cloud-connector -\n'
                                 'd /run/cloud-connector-rig 2750 cloud-connector %s -\n' % group)
                self.assertEqual((self.dest / self.unit).read_text(),
                                 '[Service]\n\n')


if __name__ == '__main__':
    unittest.main()
