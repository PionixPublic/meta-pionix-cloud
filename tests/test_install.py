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
                default = dict(self.plugin, id='other', config={'runtime_dir': '/run/other'})
                if enabled is not None:
                    default['enabled'] = enabled
                self.configure([custom, default])
                run_task('do_install', self.data)
                unit = (self.dest / self.unit).read_text()
                self.assertEqual('SupplementaryGroups=agent' in unit, enabled is not False)

    def test_two_rig_instances_share_cli_link(self):
        for source in ('cc-plugin-rig', 'other.example/cc-plugin-rig'):
            with self.subTest(source=source):
                second = dict(self.plugin, id='other-rig', source={
                    'type': 'oci', 'name': source,
                }, config={'runtime_dir': '/run/other-rig'})
                self.configure([self.plugin, second])
                run_task('do_install', self.data)
                cli = self.dest / 'usr/bin/rig'
                self.assertEqual(str(cli.readlink()), '/opt/pionix/registry.example/cc-plugin-rig/rig')
                for plugin in json.loads(self.data['OCI_PLUGINS_JSON']):
                    binary = self.dest / 'opt/pionix' / plugin['source']['_qualified_name'] / 'rig'
                    self.assertEqual(binary.stat().st_mode & 0o777, 0o755)

    def test_duplicate_rig_runtime_directories_are_rejected_before_tmpfiles(self):
        for config in ({}, {'runtime_dir': '/run/cloud-connector-rig'}):
            with self.subTest(config=config):
                second = dict(self.plugin, id='other-rig', config=config)
                self.configure([self.plugin, second])
                with self.assertRaisesRegex(ValueError, 'distinct runtime_dir'):
                    run_task('do_install', self.data)
                self.assertFalse(self.tmpfiles.exists())
        self.configure([self.plugin, dict(second, enabled=False)])
        run_task('do_install', self.data)
        self.assertEqual(self.tmpfiles.read_text(),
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
                self.configure([self.plugin, plugin])
                with self.assertRaisesRegex(ValueError, 'strict child of /run'):
                    run_task('do_install', self.data)
                self.assertFalse(self.tmpfiles.exists())
        plugin = dict(self.plugin, config={'runtime_dir': '/run/rig-1/status.v2'})
        self.configure([plugin])
        run_task('do_install', self.data)
        self.assertEqual(self.tmpfiles.read_text(),
                         'd /run/rig-1/status.v2 2750 cloud-connector agent -\n')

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
                })
                self.configure([self.plugin, plugin])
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
                                 'd /run/cloud-connector-rig 2750 cloud-connector %s -\n' % group)
                self.assertEqual((self.dest / self.unit).read_text(),
                                 '[Service]\n\n')


if __name__ == '__main__':
    unittest.main()
