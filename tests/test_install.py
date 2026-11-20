"""Run with: python3 -m unittest discover -s yocto/meta-pionix-cloud/tests -v."""

import copy
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import textwrap
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import yaml


LAYER = Path(__file__).resolve().parents[1]
CLASS = (LAYER / 'classes/cloudconnector-install.bbclass').read_text()
IMAGE_CLASS = (LAYER / 'classes/cloudconnector-image-policy.bbclass').read_text()
FILES = LAYER / 'recipes-cloudconnector/cloudconnector/files'


def rule_allows(rule, unit, verb):
    if shutil.which('node') is None:
        raise unittest.SkipTest('node not installed')
    script = '''
const vm = require('vm');
const fs = require('fs');
const checks = [];
const polkit = { Result: { YES: 'yes', NO: 'no' }, addRule: fn => { checks.push(fn); } };
for (const source of fs.readFileSync(0, 'utf8').split('\\n//RULE_BOUNDARY\\n')) {
    vm.runInNewContext(source, { polkit });
}
const action = { id: 'org.freedesktop.systemd1.manage-units',
                 lookup: key => ({ unit: process.argv[1], verb: process.argv[2] })[key] };
for (const check of checks) {
    const result = check(action, { user: 'cloud-connector' });
    if (result !== undefined) {
        process.stdout.write(result);
        process.exit(0);
    }
}
process.stdout.write('no');
'''
    sources = rule if isinstance(rule, list) else [rule]
    result = subprocess.run(['node', '-e', script, unit, verb], input='\n//RULE_BOUNDARY\n'.join(sources), text=True,
                            capture_output=True, check=True)
    return result.stdout == 'yes'


def run_task(name, data, source=CLASS, warnings=None):
    body = source.split('python %s() {\n' % name, 1)[1].split('\n}', 1)[0]

    def fatal(message):
        raise ValueError(message)

    namespace = {
        'd': data,
        'bb': SimpleNamespace(
            fatal=fatal, warn=lambda message: warnings.append(message) if warnings is not None else None,
            note=lambda _: None,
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
        self.addCleanup(os.umask, os.umask(0o022))
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.work = self.root / 'work'
        self.dest = self.root / 'dest'
        self.work.mkdir()
        self.config = self.root / 'config.yaml'
        self.data = Data(
            WORKDIR=str(self.work), D=str(self.dest),
            IMAGE_ROOTFS=str(self.dest),
            CLOUDCONNECTOR_CONFIG_FILE=str(self.config), datadir='/usr/share',
            bindir='/usr/bin', sysconfdir='/etc',
            libexecdir='/usr/libexec',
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

    def install_systemd_policy(self, actions, enabled=None, monitor_units=None, warnings=None):
        plugin = {
            'id': 'systemd', 'source': {'type': 'oci', 'name': 'cc-plugin-systemd'},
            'config': {'monitor_units': monitor_units} if monitor_units is not None else
                      ({} if actions is None else {'service_actions': actions}),
        }
        if enabled is not None:
            plugin['enabled'] = enabled
        self.configure([plugin])
        self.data['PACKAGECONFIG'] = 'polkit-manage-units'
        source = LAYER / 'recipes-cloudconnector/cloudconnector/files/20-cloud-connector-manage-units.rules'
        (self.work / source.name).write_text(source.read_text())
        for name in ('cc-systemd-unit-files', 'cc-systemd-protected-units'):
            (self.work / name).write_text((FILES / name).read_text())
        run_task('do_install', self.data, warnings=warnings)

    def finalize_systemd_policy(self, warnings=None, nonroot=None):
        original_stat = os.stat

        def root_owned(path, *args, **kwargs):
            info = original_stat(path, *args, **kwargs)
            values = list(info)
            values[4] = 1000 if nonroot and str(path).endswith(nonroot) else 0
            return os.stat_result(values)

        with patch('os.stat', root_owned):
            run_task('cloudconnector_finalize_systemd_policy', self.data,
                     IMAGE_CLASS, warnings)

    def assert_no_grant(self, message, nonroot=None):
        warnings = []
        self.finalize_systemd_policy(warnings, nonroot)
        self.assertTrue(any(message in item and 'no grant for' in item for item in warnings), warnings)
        rule = self.image_rule()
        self.assertIn('var UNITS = {};', rule)
        self.assertIn('var HELPERS = {};', rule)
        self.assertEqual(list((self.dest / 'lib/systemd/system').glob('cc-systemd-*-*.service')), [])

    def image_rule(self):
        rules = self.dest / 'etc/polkit-1/rules.d'
        image_rule = rules / '19-cloud-connector-manage-units.rules'
        package_rule = rules / '20-cloud-connector-manage-units.rules'
        return (image_rule if image_rule.exists() else package_rule).read_text()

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

    def test_systemd_rule_and_helpers_follow_configured_actions(self):
        self.install_systemd_policy({'display-app.service': ['start', 'enable']})
        (self.dest / 'lib/systemd/system/display-app.service').write_text(
            '[Install]\nWantedBy=multi-user.target\n')
        self.finalize_systemd_policy()

        rule = self.image_rule()
        self.assertIn('"display-app.service": {"start": true}', rule)
        self.assertNotIn('manage-unit-files', rule)
        digest = '3665e9ac3f45d41b355eec412be4f1ada9acf2b941d11d7b16453214ea98e414'
        helper = 'cc-systemd-enable-%s.service' % digest
        self.assertIn(helper, rule)
        content = (self.dest / 'lib/systemd/system' / helper).read_text()
        self.assertIn('ExecStart=/usr/libexec/cc-systemd-unit-files enable display-app.service\n', content)
        for directive in ('NoNewPrivileges=yes', 'ProtectHome=yes', 'PrivateTmp=yes'):
            self.assertIn(directive, content)
        self.assertNotIn('ProtectSystem', content)
        self.assertFalse((self.dest / 'lib/systemd/system' / ('cc-systemd-disable-%s.service' % digest)).exists())
        self.finalize_systemd_policy()
        self.assertEqual((self.dest / 'lib/systemd/system' / helper).read_text(), content)
        self.assertEqual(self.image_rule(), rule)

    def test_disabled_systemd_plugin_does_not_gain_forced_packageconfig_grants(self):
        self.install_systemd_policy({'display-app.service': ['start', 'enable']}, enabled=False)
        self.finalize_systemd_policy()
        rule = self.image_rule()
        self.assertIn('var UNITS = {};', rule)
        self.assertIn('var HELPERS = {};', rule)
        self.assertEqual(list((self.dest / 'lib/systemd/system').glob('cc-systemd-*-*.service')), [])

    def test_enable_cannot_replace_a_protected_alias(self):
        self.install_systemd_policy({'display-app.service': ['enable']})
        (self.dest / 'lib/systemd/system/display-app.service').write_text(
            '[Install]\nAlias=cloud-connector.service\n')
        self.assert_no_grant('unsafe Alias=cloud-connector.service')

    def test_protected_also_allows_enable_but_omits_disable(self):
        self.install_systemd_policy({'display-app.service': ['enable', 'disable']})
        units = self.dest / 'lib/systemd/system'
        (units / 'display-app.service').write_text('[Install]\nAlso=mosquitto.service\n')
        (units / 'mosquitto.service').write_text('[Install]\nWantedBy=multi-user.target\n')
        warnings = []
        self.finalize_systemd_policy(warnings)
        self.assertEqual(len(list(units.glob('cc-systemd-enable-*.service'))), 1)
        self.assertEqual(len(list(units.glob('cc-systemd-disable-*.service'))), 0)
        self.assertTrue(any('disable not permitted for display-app.service' in item for item in warnings))

    def test_dropin_install_effect_and_permissions_are_checked(self):
        self.install_systemd_policy({'display-app.service': ['enable']})
        unit = self.dest / 'lib/systemd/system/display-app.service'
        unit.write_text('[Install]\nWantedBy=multi-user.target\n')
        dropin = self.dest / 'etc/systemd/system/display-app.service.d'
        dropin.mkdir(parents=True)
        (dropin / 'install.conf').write_text('[Install]\nAlias=NetworkManager.service\n')
        self.assert_no_grant('unsafe Alias=NetworkManager.service')
        (dropin / 'install.conf').write_text('[Install]\nWantedBy=multi-user.target\n')
        dropin.chmod(0o775)
        self.assert_no_grant('not root-owned and non-writable')
        dropin.chmod(0o755)
        unit.chmod(0o664)
        self.assert_no_grant('not root-owned and non-writable')
        unit.chmod(0o644)
        self.assert_no_grant('not root-owned and non-writable', nonroot='display-app.service')
        self.finalize_systemd_policy()
        self.assertIn('"display-app.service": {}', self.image_rule())
        self.assertEqual(len(list(unit.parent.glob('cc-systemd-enable-*.service'))), 1)

    def test_dev_null_masked_dropin_keeps_grant(self):
        self.install_systemd_policy({'display-app.service': ['enable']})
        (self.dest / 'lib/systemd/system/display-app.service').write_text('[Install]\nWantedBy=multi-user.target\n')
        dropin = self.dest / 'etc/systemd/system/display-app.service.d'
        dropin.mkdir(parents=True)
        (dropin / 'mask.conf').symlink_to('/dev/null')
        self.finalize_systemd_policy()
        self.assertIn('"display-app.service": {}', self.image_rule())

    def test_dangling_dropin_symlink_gives_no_grant(self):
        self.install_systemd_policy({'display-app.service': ['enable']})
        (self.dest / 'lib/systemd/system/display-app.service').write_text('[Install]\nWantedBy=multi-user.target\n')
        dropin = self.dest / 'etc/systemd/system/display-app.service.d'
        dropin.mkdir(parents=True)
        (dropin / 'gone.conf').symlink_to('/nonexistent/gone.conf')
        self.assert_no_grant('resolves to a missing path')

    def test_runtime_only_grant_rejects_writable_dropin(self):
        self.install_systemd_policy({'display-app.service': ['start']})
        (self.dest / 'lib/systemd/system/display-app.service').write_text('[Service]\nType=oneshot\n')
        dropin = self.dest / 'etc/systemd/system/display-app.service.d'
        dropin.mkdir(parents=True)
        dropin.chmod(0o775)
        self.assert_no_grant('not root-owned and non-writable')

    def test_missing_unit_gets_checked_template_helper_and_warning(self):
        self.install_systemd_policy({'late-app.service': ['start', 'enable']})
        warnings = []
        self.finalize_systemd_policy(warnings)
        self.assertTrue(any('late-app.service is absent' in item for item in warnings))
        self.assertEqual(list((self.dest / 'lib/systemd/system').glob('cc-systemd-*-*.service')), [])
        rule = self.image_rule()
        self.assertIn('"late-app.service": {"start": true}', rule)
        self.assertTrue(rule_allows(rule, 'cc-systemd-enable@late\\x2dapp.service.service', 'start'))
        self.assertFalse(rule_allows(rule, 'cc-systemd-disable@late\\x2dapp.service.service', 'start'))
        self.assertFalse(rule_allows(rule, 'cc-systemd-enable@other.service.service', 'start'))

    def test_installed_alias_uses_canonical_name_and_missing_alias_is_rejected(self):
        self.install_systemd_policy({'app-alias.service': ['start', 'enable']})
        units = self.dest / 'lib/systemd/system'
        (units / 'display-app.service').write_text('[Install]\nAlias=app-alias.service\n')
        self.assert_no_grant('alias app-alias.service has no unit file')
        (units / 'app-alias.service').symlink_to('display-app.service')
        self.finalize_systemd_policy()
        rule = self.image_rule()
        self.assertIn('"display-app.service": {"start": true}', rule)
        self.assertNotIn('"app-alias.service": {"start": true}', rule)
        self.assertEqual(len(list(units.glob('cc-systemd-enable-*'))), 1)

    def test_protected_symlink_alias_blocks_helper(self):
        self.install_systemd_policy({'display-app.service': ['disable']})
        units = self.dest / 'lib/systemd/system'
        (units / 'display-app.service').write_text('[Install]\nWantedBy=multi-user.target\n')
        (units / 'NetworkManager.service').symlink_to('display-app.service')
        warnings = []
        self.finalize_systemd_policy(warnings)
        self.assertTrue(any('disable not permitted for display-app.service' in item for item in warnings))
        self.assertEqual(list(units.glob('cc-systemd-disable-*.service')), [])

    def test_linked_unit_parent_must_be_safe(self):
        self.install_systemd_policy({'display-app.service': ['start']})
        parent = self.dest / 'opt/writable'
        parent.mkdir(parents=True)
        (parent / 'display-app.service').write_text('[Service]\nType=oneshot\n')
        (self.dest / 'lib/systemd/system/display-app.service').symlink_to('/opt/writable/display-app.service')
        parent.chmod(0o775)
        self.assert_no_grant('not root-owned and non-writable')

    def test_other_alias_dropins_are_checked(self):
        self.install_systemd_policy({'display-app.service': ['start']})
        units = self.dest / 'lib/systemd/system'
        (units / 'display-app.service').write_text('[Service]\nType=oneshot\n')
        (units / 'other-name.service').symlink_to('display-app.service')
        dropin = self.dest / 'etc/systemd/system/other-name.service.d'
        dropin.mkdir(parents=True)
        dropin.chmod(0o775)
        self.assert_no_grant('not root-owned and non-writable')

    def test_template_instance_checks_template_and_gets_helper(self):
        self.install_systemd_policy({'display@one.service': ['start', 'enable']})
        template = self.dest / 'lib/systemd/system/display@.service'
        template.write_text('[Install]\nAlias=alias@%i.service\n')
        self.finalize_systemd_policy()
        rule = self.image_rule()
        self.assertIn('"display@one.service": {"start": true}', rule)
        self.assertEqual(len(list(template.parent.glob('cc-systemd-enable-*.service'))), 1)
        template.chmod(0o664)
        self.assert_no_grant('not root-owned and non-writable')

    def test_allow_isolate_removes_start_grant(self):
        for setting in ('AllowIsolate=yes', 'AllowIsolate = y', 'AllowIsolate=t', 'AllowIsolate=\\\ntrue'):
            with self.subTest(setting=setting):
                self.install_systemd_policy({'display-app.service': ['start', 'stop']})
                (self.dest / 'lib/systemd/system/display-app.service').write_text('[Unit]\n%s\n' % setting)
                self.finalize_systemd_policy()
                rule = self.image_rule()
                self.assertIn('"display-app.service": {"stop": true}', rule)
                self.assertNotIn('"display-app.service": {"start": true}', rule)

    def test_monitor_units_does_not_narrow_omitted_service_actions(self):
        warnings = []
        self.install_systemd_policy(None, monitor_units=['display-app.service'], warnings=warnings)
        self.finalize_systemd_policy()
        rule = self.image_rule()
        self.assertIn('var LEGACY = true;', rule)
        self.assertTrue(rule_allows(rule, 'cloud-connector.service', 'restart'))
        self.assertTrue(rule_allows(rule, 'cc-systemd-enable@other.service.service', 'start'))
        self.assertTrue(any('next major release' in item for item in warnings))

    def test_listed_self_unit_keeps_restart_grant(self):
        self.install_systemd_policy({'cloud-connector.service': ['restart']})
        self.finalize_systemd_policy()
        rule = self.image_rule()
        self.assertIn('"cloud-connector.service": {"restart": true}', rule)
        self.assertTrue(rule_allows(rule, 'cloud-connector.service', 'restart'))
        self.assertFalse(rule_allows(rule, 'mosquitto.service', 'restart'))

    def test_package_rule_is_valid_and_listless_mode_keeps_actions(self):
        self.install_systemd_policy(None)
        rule_path = self.dest / 'etc/polkit-1/rules.d/20-cloud-connector-manage-units.rules'
        packaged = rule_path.read_text()
        self.assertIn('var LEGACY = true;', packaged)
        self.assertNotIn('@UNIT_ALLOWLIST@', packaged)
        for verb in ('enable', 'disable'):
            self.assertTrue((self.dest / 'lib/systemd/system' / ('cc-systemd-%s@.service' % verb)).exists())
        self.finalize_systemd_policy()
        rule = rule_path.read_text()
        self.assertIn('var LEGACY = true;', rule)
        self.assertIn('runtimeVerb', rule)
        self.assertNotIn('manage-unit-files', rule)
        for unit in ('cloud-connector.service', 'mosquitto.service', 'NetworkManager.service'):
            self.assertTrue(rule_allows(rule, unit, 'restart'))
        helper = 'cc-systemd-enable@display\\x2dapp.service.service'
        self.assertTrue(rule_allows(rule, helper, 'start'))
        self.assertFalse(rule_allows(rule, helper, 'restart'))
        for verb, allowed in (('restart', True), ('reset-failed', True), ('enable', False), ('', False)):
            self.assertEqual(rule_allows(rule, '', verb), allowed, verb)

    def test_listed_image_overrides_restored_package_rule(self):
        self.install_systemd_policy({'display-app.service': ['start']})
        self.finalize_systemd_policy()
        rule = self.image_rule()
        self.assertIn('var LEGACY = false;', rule)
        self.assertIn('var AUTHORITATIVE = true;', rule)
        package_path = self.dest / 'etc/polkit-1/rules.d/20-cloud-connector-manage-units.rules'
        packaged = package_path.read_text()
        self.assertIn('var LEGACY = true;', packaged)
        self.assertTrue(rule_allows(packaged, 'unlisted.service', 'restart'))
        self.assertFalse(rule_allows([rule, packaged], 'unlisted.service', 'restart'))
        self.assertTrue(rule_allows([rule, packaged], 'display-app.service', 'start'))
        for verb, allowed in (('start', True), ('restart', False), ('constructor', False), ('', False)):
            self.assertEqual(rule_allows([rule, packaged], '', verb), allowed, verb)
        package_path.write_text((LAYER / 'recipes-cloudconnector/cloudconnector/files/20-cloud-connector-manage-units.rules').read_text())
        self.assertFalse(rule_allows([rule, package_path.read_text()], 'unlisted.service', 'restart'))

    def test_nested_template_instance_blocks_protected_disable(self):
        self.install_systemd_policy({'a@safe.service': ['disable']})
        units = self.dest / 'lib/systemd/system'
        (units / 'a@.service').write_text('[Install]\nAlso=b@cloud-connector.service\n')
        (units / 'b@.service').write_text('[Install]\nAlso=%i.service\n')
        warnings = []
        self.finalize_systemd_policy(warnings)
        self.assertEqual(list(units.glob('cc-systemd-disable-*.service')), [])
        self.assertTrue(any('disable not permitted for a@safe.service' in item for item in warnings))

    def test_image_rejects_unexpanded_install_specifier(self):
        self.install_systemd_policy({'a@safe.service': ['enable']})
        (self.dest / 'lib/systemd/system/a@.service').write_text('[Install]\nAlso=%n.service\n')
        self.assert_no_grant('unsafe Also=')

    def installed_helper(self, fake_systemctl):
        """The helper as do_install renders it, with a fake systemctl first on PATH."""
        self.install_systemd_policy(None)
        bin_dir = self.root / 'fake-bin'
        bin_dir.mkdir(exist_ok=True)
        fake = bin_dir / 'systemctl'
        fake.write_text(fake_systemctl)
        fake.chmod(0o755)
        script = (self.dest / 'usr/libexec/cc-systemd-unit-files').read_text()
        self.assertIn('\nPATH=/usr/sbin:/usr/bin:/sbin:/bin\n', script)
        helper = self.root / 'helper'
        helper.write_text(script.replace('\nPATH=/usr/sbin:/usr/bin:/sbin:/bin\n',
                                         '\nPATH=%s:%s\n' % (bin_dir, os.environ['PATH'])))
        helper.chmod(0o755)
        return helper

    def test_installed_helper_carries_the_shared_protected_list(self):
        self.install_systemd_policy(None)
        script = (self.dest / 'usr/libexec/cc-systemd-unit-files').read_text()
        self.assertNotIn('@PROTECTED_UNITS@', script)
        protected = (FILES / 'cc-systemd-protected-units').read_text().split()
        self.assertIn('cc-systemd-*|%s)' % '|'.join(protected), script)
        manifest = json.loads((self.dest / 'usr/share/cloudconnector/systemd-policy.json').read_text())
        self.assertEqual(manifest['protected'], protected)
        for verb in ('enable', 'disable'):
            unit = (self.dest / 'lib/systemd/system' / ('cc-systemd-%s@.service' % verb)).read_text()
            self.assertIn('ExecStart=/usr/libexec/cc-systemd-unit-files %s %%I\n' % verb, unit)
            self.assertIn('NoNewPrivileges=yes', unit)

    def test_generic_helper_rejects_only_unsafe_enable_and_disable(self):
        helper = self.installed_helper(
            '#!/bin/sh\ncase "$1" in\n'
            'show) case "$2" in --property=LoadState) echo "${CC_TEST_LOAD:-loaded}" ;;'
            ' *) echo "$CC_TEST_NAMES" ;; esac ;;\n'
            'cat) printf "[Install]\\n%s=%s\\n" "$CC_TEST_KEY" "$CC_TEST_EFFECT" ;;\n'
            'is-enabled) echo "${CC_TEST_STATE:-disabled}" ;;\n'
            'enable|disable) echo "$*" >> "$CC_TEST_LOG" ;;\n'
            'esac\n')
        log = self.root / 'calls'
        ok, refused, missing, static = 0, 77, 66, 69
        for operation, unit, key, effect, names, extra, status in (
            ('enable', 'display-app.service', 'Also', '', 'display-app.service', {}, ok),
            ('enable', 'display@one.service', 'Also', '', 'display@one.service', {}, ok),
            ('enable', 'display@dev\\x2ddisk.service', 'Also', '', 'display@dev\\x2ddisk.service', {}, ok),
            ('enable', 'cloud-connector.service', 'Also', '', 'cloud-connector.service', {}, ok),
            ('disable', 'cloud-connector.service', 'Also', '', 'cloud-connector.service', {}, refused),
            ('disable', 'ModemManager.service', 'Also', '', 'ModemManager.service', {}, refused),
            ('enable', '/tmp/display-app.service', 'Also', '', 'display-app.service', {}, refused),
            ('enable', '-x.service', 'Also', '', '-x.service', {}, refused),
            ('enable', 'a..b.service', 'Also', '', 'a..b.service', {}, refused),
            ('enable', 'foo@.service', 'Also', '', 'foo@.service', {}, refused),
            ('enable', 'x.socket', 'Also', '', 'x.socket', {}, refused),
            ('enable', 'a*.service', 'Also', '', 'a*.service', {}, refused),
            ('enable', 'display-app.service', 'Also', 'NetworkManager.service', 'display-app.service', {}, ok),
            ('enable', 'display-app.service', 'Also', 'display-app.path', 'display-app.service', {}, ok),
            ('disable', 'display-app.service', 'Also', 'display-app.timer', 'display-app.service', {}, ok),
            ('enable', 'display-app.service', 'Also', 'display-app.device', 'display-app.service', {}, refused),
            ('disable', 'display-app.service', 'Also', 'NetworkManager.service', 'display-app.service', {}, refused),
            ('enable', 'display-app.service', 'Alias', 'display-alias.service', 'display-app.service', {}, ok),
            ('enable', 'display-app.service', 'Alias', 'cloud-connector.service', 'display-app.service', {}, refused),
            ('enable', 'display-app.service', 'Also', '', 'display-app.service dbus.service', {}, ok),
            ('disable', 'display-app.service', 'Also', '', 'display-app.service dbus.service', {}, refused),
            ('enable', 'display-app.service', 'Also', '', 'display-app.service *', {}, refused),
            ('enable', 'gone.service', 'Also', '', 'gone.service', {'CC_TEST_LOAD': 'not-found'}, missing),
            ('disable', 'gone.service', 'Also', '', 'gone.service', {'CC_TEST_LOAD': 'not-found'}, missing),
            ('enable', 'static.service', 'Also', '', 'static.service', {'CC_TEST_STATE': 'static'}, static),
            ('disable', 'static.service', 'Also', '', 'static.service', {'CC_TEST_STATE': 'static'}, ok),
            ('enable', 'indirect.service', 'Also', '', 'indirect.service', {'CC_TEST_STATE': 'indirect'}, ok),
        ):
            with self.subTest(operation=operation, unit=unit, effect=effect, names=names, extra=extra):
                if log.exists():
                    log.unlink()
                env = dict(os.environ, CC_TEST_EFFECT=effect, CC_TEST_KEY=key,
                           CC_TEST_NAMES=names, CC_TEST_LOG=str(log), **extra)
                result = subprocess.run([str(helper), operation, unit], env=env, check=False,
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, status, result.stderr)
                self.assertEqual(log.exists(), status == ok)
                if status != ok:
                    self.assertTrue(result.stderr.startswith('cc-systemd-unit-files: '), result.stderr)

    def test_generic_helper_checks_each_nested_template_instance(self):
        helper = self.installed_helper(
            '#!/bin/sh\ncase "$1" in\n'
            'show) case "$2" in --property=LoadState) echo loaded ;; *) printf "%s\\n" "$5" ;; esac ;;\n'
            'cat) case "$3" in\n'
            'a@safe.service) printf "[Install]\\nAlso=b@cloud-connector.service\\n" ;;\n'
            'b@cloud-connector.service) printf "[Install]\\nAlso=%%i.service\\n" ;;\n'
            'a@unknown.service) printf "[Install]\\nAlso=%%n.service\\n" ;;\n'
            'esac ;;\n'
            'is-enabled) echo disabled ;;\n'
            'enable|disable) echo "$*" >> "$CC_TEST_LOG" ;;\n'
            'esac\n')
        log = self.root / 'calls'
        env = dict(os.environ, CC_TEST_LOG=str(log))
        for operation, unit, status in (
            ('disable', 'a@safe.service', 77),
            ('enable', 'a@safe.service', 0),
            ('enable', 'a@unknown.service', 77),
        ):
            with self.subTest(operation=operation, unit=unit):
                if log.exists():
                    log.unlink()
                result = subprocess.run([str(helper), operation, unit], env=env, check=False,
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, status, result.stderr)
                self.assertEqual(log.exists(), status == 0)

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
