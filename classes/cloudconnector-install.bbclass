# cloudconnector-install.bbclass
#
# Reads a cloud-connector.yaml config file at recipe-parse time, derives all
# install-time values from it, then fetches OCI artifacts with `oras` and
# installs them at the paths declared in the config.
#
# Consumer usage (local.conf or machine config):
#   CLOUDCONNECTOR_CONFIG_FILE = "/path/to/cloud-connector.yaml"
#
# The recipe that inherits this class must also set:
#   DEPENDS += "oras-native python3-pyyaml-native"

CLOUDCONNECTOR_CONFIG_FILE ?= ""

# Derive all install-time values from the config at parse time.
python __anonymous() {
    import json
    import os

    config_file = d.getVar('CLOUDCONNECTOR_CONFIG_FILE')
    if not config_file:
        bb.fatal("CLOUDCONNECTOR_CONFIG_FILE is not set. "
                 "Add it to local.conf or your machine config.")
    if not os.path.isfile(config_file):
        bb.fatal("CLOUDCONNECTOR_CONFIG_FILE does not exist: %s" % config_file)

    # Reparse when the config changes, else BitBake reports non-deterministic
    # metadata (cached vs. fresh parse disagree).
    bb.parse.mark_dependency(d, config_file)

    try:
        import yaml
    except ImportError:
        bb.fatal("PyYAML is not available. Add python3-pyyaml-native to DEPENDS.")

    with open(config_file) as f:
        cfg = yaml.safe_load(f)

    inst = cfg.get('device', {}).get('installation', {})
    registry    = inst.get('registry', '')
    default_tag = inst.get('tag', 'stable')

    cc_inst = inst.get('cloud_connector', {})
    cc_name = cc_inst.get('name')
    if not cc_name:
        bb.fatal("device.installation.cloud_connector.name is required in %s" % config_file)
    cc_dir   = cc_inst.get('directory', '/opt/pionix')
    cc_ref   = cc_inst.get('digest') or ('%s/%s:%s' % (registry, cc_name, cc_inst.get('tag') or default_tag))

    plugins_cfg  = cfg.get('cloud_connector', {}).get('plugins', {})
    plugins_dir  = plugins_cfg.get('directory', '/opt/pionix')
    oci_plugins  = [
        lib for lib in plugins_cfg.get('libraries', [])
        if lib.get('source', {}).get('type') == 'oci'
    ]

    # Qualified name mirrors Rust's qualify_oci_name(): registry-prefixed unless
    # the name's first segment already contains '.' or ':'. The daemon uses it as
    # the on-disk subdir, so the install path must match.
    for plugin in oci_plugins:
        src = plugin['source']
        name = src.get('name', '')
        tag_or_digest = src.get('digest') or src.get('tag') or default_tag
        first_segment = name.split('/')[0] if name else ''
        if '.' in first_segment or ':' in first_segment:
            src['_qualified_name'] = name
            src['_ref'] = '%s:%s' % (name, tag_or_digest)
        else:
            src['_qualified_name'] = '%s/%s' % (registry, name)
            src['_ref'] = '%s/%s:%s' % (registry, name, tag_or_digest)

    # Identity for matching a library against a known plugin: the OCI basename,
    # never the user-chosen id.
    def oci_basename(lib):
        return lib.get('source', {}).get('name', '').rsplit('/', 1)[-1].split(':')[0]

    # EVerest config dirs needing group-write (the daemon swaps a symlink there),
    # derived per plugin from config_symlink/config_dir or the plugin default.
    everest_dirs = []
    for lib in plugins_cfg.get('libraries', []):
        ev = (lib.get('config') or {}).get('everest')
        source = lib.get('source', {})
        is_everest_plugin = (oci_basename(lib) == 'cc-plugin-everest-2026_02'
                             or os.path.basename(source.get('filename', '')) == 'cc-plugin-everest-2026_02')
        if not isinstance(ev, dict) and not is_everest_plugin:
            continue
        ev = ev if isinstance(ev, dict) else {}
        symlink = ev.get('config_symlink')
        target = (os.path.dirname(symlink) if symlink else ev.get('config_dir')) or (
            '/etc/everest' if is_everest_plugin else None)
        if target and target not in everest_dirs:
            everest_dirs.append(target)

    def enabled(lib):
        return lib.get('enabled', oci_basename(lib) == 'cc-plugin-rig')

    if sum(enabled(lib) and oci_basename(lib) == 'cc-plugin-rig'
           for lib in plugins_cfg.get('libraries', [])) > 1:
        bb.fatal("only one enabled rig plugin is supported per device: "
                 "the cloud identifies a test rig by its charger")

    def plugin_enabled(basename):
        return any(
            enabled(lib) and oci_basename(lib) == basename
            for lib in plugins_cfg.get('libraries', [])
        )

    # The systemd plugin reads the journal (needs the systemd-journal group).
    # Grant it via SupplementaryGroups= only when enabled.
    d.setVar('SYSTEMD_JOURNAL_ACCESS', '1' if plugin_enabled('cc-plugin-systemd') else '')

    # Drives the rauc-dbus-access PACKAGECONFIG default in cloudconnector_%.bb.
    d.setVar('CLOUDCONNECTOR_RAUC_UPDATER_ENABLED', '1' if plugin_enabled('cc-plugin-rauc-updater') else '')

    d.setVar('CLOUDCONNECTOR_RIG_ENABLED', '1' if plugin_enabled('cc-plugin-rig') else '')

    # Drives the polkit-manage-units PACKAGECONFIG default in cloudconnector_%.bb.
    d.setVar('CLOUDCONNECTOR_SYSTEMD_PLUGIN_ENABLED', '1' if plugin_enabled('cc-plugin-systemd') else '')

    # Drives the tpm-device-access PACKAGECONFIG default in cloudconnector_%.bb: a
    # `device:` TCTI, from the daemon's TPM-resident client key (which defaults to
    # one) or an enabled plugin's tpm_tcti, opens the TPM device node. A plugin's
    # config is free-form YAML, so every step checks for a mapping.
    def lookup(value, *keys):
        for key in keys:
            value = value.get(key) if isinstance(value, dict) else None
        return value

    tctis = []
    client_key = lookup(cfg, 'cloud_connector', 'mqtt', 'cloud', 'tls', 'client_credentials', 'key')
    if lookup(client_key, 'type') == 'tpm':
        tctis.append(lookup(client_key, 'tcti') or 'device:/dev/tpmrm0')
    tctis += [
        lookup(lib, 'config', 'tpm_tcti')
        for lib in plugins_cfg.get('libraries', [])
        if enabled(lib)
    ]
    d.setVar('CLOUDCONNECTOR_TPM_DEVICE_USED',
             '1' if any(isinstance(t, str) and t.startswith('device:') for t in tctis) else '')

    creds = inst.get('registry_creds', {})
    auths = creds.get('auths', {})

    client_creds_dir = (cfg.get('cloud_connector', {})
                          .get('mqtt', {})
                          .get('cloud', {})
                          .get('tls', {})
                          .get('client_credentials', {})
                          .get('directory', '/etc/mosquitto'))

    # Provision the service's top-level state dir under /var/lib (owned by the
    # service user at runtime). Use the first path segment, not the full creds
    # path: systemd leaves intermediate dirs root-owned, so provisioning the
    # leaf would block plugins from creating sibling subdirs (e.g. remote-ssh)
    # under it. Outside /var/lib the integrator owns the dir; warn.
    state_prefix = '/var/lib/'
    state_rel = ''
    if client_creds_dir.startswith(state_prefix):
        state_rel = client_creds_dir[len(state_prefix):].strip('/').split('/')[0]
    if not state_rel:
        bb.warn(
            "cloud-connector: client_credentials.directory '%s' is not under "
            "/var/lib/, so the systemd unit cannot provision it via "
            "StateDirectory=. This layer will NOT create it or grant the "
            "'cloud-connector' user write access. Either move it under /var/lib/ "
            "(recommended) or ensure the directory exists and is writable by the "
            "cloud-connector user yourself." % client_creds_dir
        )
    d.setVar('STATE_DIRECTORY_REL', state_rel)

    cc_config_path = cc_inst.get('config_path') or (cc_dir + '/cloud-connector.yaml')

    d.setVar('CC_DIRECTORY',             cc_dir)
    d.setVar('CC_REF',                   cc_ref)
    d.setVar('CC_CONFIG_PATH',           cc_config_path)
    d.setVar('PLUGINS_DIRECTORY',        plugins_dir)
    d.setVar('OCI_PLUGINS_JSON',         json.dumps(oci_plugins))
    d.setVar('REGISTRY_AUTHS_JSON',      json.dumps(auths))
    d.setVar('CLIENT_CREDENTIALS_DIR',   client_creds_dir)
    d.setVar('EVEREST_CONFIG_DIRS',      ' '.join(everest_dirs))
}

# ── Fetch OCI artifacts ───────────────────────────────────────────────────────
# Separate task so the standard do_fetch/do_unpack still handle file:// SRC_URI.
python do_fetch_oci() {
    import json, os, shutil, subprocess

    workdir = d.getVar('WORKDIR')

    # Registry auth, scoped to WORKDIR so we never touch a global ~/.docker.
    # Two sources, in priority order:
    #   1. registry_creds embedded in the config (legacy; keeps a token in the
    #      config YAML).
    #   2. CLOUDCONNECTOR_REGISTRY_AUTH_FILE — a docker/oras auth file on the
    #      build host (e.g. from `oras login`). Lets the config stay secret-free
    #      and live in git.
    auths = json.loads(d.getVar('REGISTRY_AUTHS_JSON') or '{}')
    auth_file = d.getVar('CLOUDCONNECTOR_REGISTRY_AUTH_FILE')
    docker_cfg_dir = os.path.join(workdir, '.docker')
    os.makedirs(docker_cfg_dir, exist_ok=True)
    docker_cfg = os.path.join(docker_cfg_dir, 'config.json')
    if auths:
        with open(docker_cfg, 'w') as f:
            json.dump({'auths': auths}, f)
    elif auth_file and os.path.isfile(auth_file):
        shutil.copyfile(auth_file, docker_cfg)
    else:
        if auth_file:
            bb.warn("cloud-connector: CLOUDCONNECTOR_REGISTRY_AUTH_FILE does not "
                    "exist: %s — falling back to anonymous pulls." % auth_file)
        else:
            bb.warn("cloud-connector: no registry credentials configured — pulls "
                    "from private registries will fail with HTTP 401. Run "
                    "`oras login` and set CLOUDCONNECTOR_REGISTRY_AUTH_FILE.")
        with open(docker_cfg, 'w') as f:
            json.dump({'auths': {}}, f)

    # The config.json may hold a registry token. copyfile/open create it under
    # the build umask (often 0022, i.e. world-readable); tighten to 0600 so no
    # other local user can read the credential out of WORKDIR.
    os.chmod(docker_cfg, 0o600)

    env = dict(os.environ)
    env['DOCKER_CONFIG'] = docker_cfg_dir

    # Map BitBake TARGET_ARCH to OCI platform string.
    _arch_map = {'x86_64': 'amd64', 'aarch64': 'arm64', 'arm': 'arm'}
    target_arch = d.getVar('TARGET_ARCH') or ''
    oci_arch = _arch_map.get(target_arch, target_arch)
    platform = 'linux/' + oci_arch

    def oras_pull(ref, dest):
        os.makedirs(dest, exist_ok=True)
        result = subprocess.run(
            ['oras', 'pull', '--platform', platform, '--output', dest, ref],
            env=env,
            stderr=subprocess.PIPE,
            text=True,
        )
        if result.returncode != 0:
            bb.fatal("oras pull failed for %s (platform %s):\n%s" % (ref, platform, result.stderr.strip()))

    # Cloud-connector binary and libs.
    oras_pull(d.getVar('CC_REF'), os.path.join(workdir, 'cc'))

    # OCI plugins.
    oci_plugins = json.loads(d.getVar('OCI_PLUGINS_JSON') or '[]')
    for plugin in oci_plugins:
        qualified_name = plugin['source']['_qualified_name']
        oras_pull(plugin['source']['_ref'],
                  os.path.join(workdir, 'plugins', qualified_name))
}

addtask do_fetch_oci after do_unpack before do_install
do_fetch_oci[depends] = "oras-native:do_populate_sysroot"
do_fetch_oci[network] = "1"

# ── Install ───────────────────────────────────────────────────────────────────

python do_install() {
    import json, os, re, shutil, subprocess

    workdir  = d.getVar('WORKDIR')
    destdir  = d.getVar('D')
    cc_dir          = d.getVar('CC_DIRECTORY')
    cc_config_path  = d.getVar('CC_CONFIG_PATH')
    plugins_dir     = d.getVar('PLUGINS_DIRECTORY')
    cfg_file        = d.getVar('CLOUDCONNECTOR_CONFIG_FILE')

    def install_flat(src_dir, dst_dir):
        os.makedirs(dst_dir, exist_ok=True)
        for name in os.listdir(src_dir):
            src = os.path.join(src_dir, name)
            dst = os.path.join(dst_dir, name)
            if os.path.islink(src):
                link_target = os.readlink(src)
                if os.path.exists(dst) or os.path.islink(dst):
                    os.remove(dst)
                os.symlink(link_target, dst)
            elif os.path.isfile(src):
                shutil.copy2(src, dst)

    def chmod_entrypoint(src_dir, dst_dir, label):
        oci_json_path = os.path.join(src_dir, 'oci.json')
        if not os.path.isfile(oci_json_path):
            bb.warn("cloud-connector: %s has no oci.json in its OCI artifact; "
                    "no entrypoint could be marked executable. The subprocess "
                    "will fail to spawn with 'Permission denied' at runtime."
                    % label)
            return
        with open(oci_json_path) as f:
            oci = json.load(f)
        entrypoint = oci.get('entrypoint')
        if not entrypoint:
            bb.warn("cloud-connector: %s oci.json has no 'entrypoint' field; no "
                    "binary marked executable. The subprocess will fail to "
                    "spawn with 'Permission denied' at runtime." % label)
            return
        ep_path = os.path.join(dst_dir, entrypoint)
        if not os.path.isfile(ep_path):
            bb.warn("cloud-connector: %s entrypoint '%s' (from oci.json) is not "
                    "present in the artifact; cannot mark it executable. The "
                    "subprocess will fail to spawn at runtime."
                    % (label, entrypoint))
            return
        os.chmod(ep_path, 0o755)

    # Cloud-connector binary + libs → CC_DIRECTORY
    cc_src = os.path.join(workdir, 'cc')
    cc_dest = os.path.join(destdir, cc_dir.lstrip('/'))
    install_flat(cc_src, cc_dest)
    chmod_entrypoint(cc_src, cc_dest, 'cloud-connector')

    # Plugins → PLUGINS_DIRECTORY/<qualified-oci-name>/ (matches config.rs).
    oci_plugins = json.loads(d.getVar('OCI_PLUGINS_JSON') or '[]')
    for plugin in oci_plugins:
        qualified_name = plugin['source']['_qualified_name']
        plugin_src = os.path.join(workdir, 'plugins', qualified_name)
        plugin_dest = os.path.join(destdir, plugins_dir.lstrip('/'), qualified_name)
        install_flat(plugin_src, plugin_dest)
        chmod_entrypoint(plugin_src, plugin_dest, qualified_name)
        if plugin['source']['name'].rsplit('/', 1)[-1].split(':')[0] == 'cc-plugin-rig':
            rig_cli = os.path.join(plugin_dest, 'rig')
            os.chmod(rig_cli, 0o755)
            bindir = os.path.join(destdir, d.getVar('bindir').lstrip('/'))
            os.makedirs(bindir, exist_ok=True)
            rig_link = os.path.join(bindir, 'rig')
            rig_target = os.path.join(plugins_dir, qualified_name, 'rig')
            if not os.path.lexists(rig_link):
                os.symlink(rig_target, rig_link)

    # Config YAML → cc_config_path. Copy contents only (copyfile, NOT copy2):
    # the source may be 0600 root-owned, which the unprivileged service user
    # cannot read. Force root:cloud-connector 0640 so the daemon reads it via
    # its group while the secrets it carries (registry auths, TLS material)
    # stay off world-readable.
    cfg_dst = os.path.join(destdir, cc_config_path.lstrip('/'))
    os.makedirs(os.path.dirname(cfg_dst), exist_ok=True)
    shutil.copyfile(cfg_file, cfg_dst)
    os.chmod(cfg_dst, 0o640)
    subprocess.check_call(['chown', 'root:cloud-connector', cfg_dst])

    # systemd unit → ${systemd_unitdir}/system/
    unit_src = os.path.join(workdir, 'cloud-connector.service')
    systemd_unitdir = d.getVar('systemd_unitdir') or '/lib/systemd'
    unit_dst_dir = os.path.join(destdir, systemd_unitdir.lstrip('/'), 'system')
    os.makedirs(unit_dst_dir, exist_ok=True)
    unit_dst = os.path.join(unit_dst_dir, 'cloud-connector.service')
    shutil.copy2(unit_src, unit_dst)

    # Substitute placeholders in the unit file.
    state_rel = d.getVar('STATE_DIRECTORY_REL') or ''
    if state_rel:
        state_block = 'StateDirectory=%s\nStateDirectoryMode=0700' % state_rel
    else:
        state_block = ''
    supp_groups = []
    if d.getVar('CLOUDCONNECTOR_RIG_ENABLED'):
        tmpfiles_dir = os.path.join(destdir, d.getVar('sysconfdir').lstrip('/'), 'tmpfiles.d')
        os.makedirs(tmpfiles_dir, exist_ok=True)
        rig_configs = [lib.get('config') or {} for lib in oci_plugins
                       if lib.get('enabled', True) and lib['source']['name'].rsplit('/', 1)[-1].split(':')[0] == 'cc-plugin-rig']
        if any(config.get('socket_group', 'agent') == 'agent' for config in rig_configs):
            supp_groups.append('agent')
        for config in rig_configs:
            runtime_dir = config.get('runtime_dir', '/run/cloud-connector-rig')
            if (not isinstance(runtime_dir, str)
                    or not re.fullmatch(r'/run/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*', runtime_dir)
                    or any(part in ('.', '..') for part in runtime_dir.split('/'))):
                bb.fatal("rig runtime_dir must be a strict child of /run with plain path components")
            pause_file = config.get('pause_file', '/data/cloud-connector-rig/scheduling_paused')
            if (not isinstance(pause_file, str) or not os.path.isabs(pause_file)
                    or '..' in pause_file.split('/')):
                bb.fatal("rig pause_file must be absolute without parent components")
            reserved = [runtime_dir, runtime_dir + '/status.sock',
                        runtime_dir + '/status.pb', runtime_dir + '/status.tmp',
                        '/run/cloud-connector-rig-private',
                        '/run/cloud-connector-rig-private/instance.lock']
            suffixes = ('', '.tmp', '.corrupt')
            pause_file = os.path.normpath('/' + pause_file.lstrip('/'))
            reserved = [path + suffix for path in reserved for suffix in suffixes]
            pause_paths = [pause_file + suffix for suffix in suffixes]
            if any(os.path.commonpath((pause, endpoint)) in (pause, endpoint)
                   for endpoint in reserved for pause in pause_paths):
                bb.fatal("rig pause_file overlaps a rig runtime endpoint")
            group = config.get('socket_group', 'agent')
            if not isinstance(group, str) or not re.fullmatch(r'[a-z_][a-z0-9_-]{0,31}', group):
                bb.fatal("rig socket_group must be one Linux group name matching [a-z_][a-z0-9_-]{0,31}")
        with open(os.path.join(tmpfiles_dir, 'cloud-connector-rig.conf'), 'w') as f:
            f.write('d /run/cloud-connector-rig-private 0700 cloud-connector cloud-connector -\n')
            for config in rig_configs:
                runtime_dir = config.get('runtime_dir', '/run/cloud-connector-rig')
                pause_dir = os.path.dirname(config.get('pause_file', '/data/cloud-connector-rig/scheduling_paused'))
                if pause_dir == '/data/cloud-connector-rig':
                    f.write('d %s 0700 cloud-connector cloud-connector -\n' % pause_dir)
                group = config.get('socket_group', 'agent')
                f.write('d %s 2750 cloud-connector %s -\n' % (runtime_dir, group))
    if d.getVar('SYSTEMD_JOURNAL_ACCESS'):
        supp_groups.append('systemd-journal')
    if 'tpm-device-access' in (d.getVar('PACKAGECONFIG') or '').split():
        supp_groups.append('tss')
    supp_groups_block = 'SupplementaryGroups=%s' % ' '.join(supp_groups) if supp_groups else ''
    with open(unit_dst) as f:
        unit = f.read()
    with open(unit_dst, 'w') as f:
        f.write(unit.replace('@CC_DIRECTORY@', cc_dir)
                    .replace('@CC_CONFIG_PATH@', cc_config_path)
                    .replace('@STATE_DIRECTORY_BLOCK@', state_block)
                    .replace('@SUPPLEMENTARY_GROUPS_BLOCK@', supp_groups_block))

    # polkit rules, each under its own PACKAGECONFIG flag.
    polkit_rules = []
    packageconfig = (d.getVar('PACKAGECONFIG') or '').split()
    if 'polkit-reboot' in packageconfig:
        polkit_rules.append('10-cloud-connector-reboot.rules')
    if 'polkit-manage-units' in packageconfig:
        polkit_rules.append('20-cloud-connector-manage-units.rules')

    if polkit_rules:
        sysconfdir = d.getVar('sysconfdir')
        rules_dir = os.path.join(destdir, sysconfdir.lstrip('/'), 'polkit-1', 'rules.d')
        os.makedirs(rules_dir, exist_ok=True)
        for rule in polkit_rules:
            shutil.copy2(os.path.join(workdir, rule), os.path.join(rules_dir, rule))
        if 'polkit-manage-units' in packageconfig:
            with open(os.path.join(workdir, 'cc-systemd-protected-units')) as f:
                protected = [line.strip() for line in f if line.strip()]
            if not protected or not all(re.fullmatch(r'[A-Za-z0-9@:_.-]+\.(service|socket)', unit) for unit in protected):
                bb.fatal('cc-systemd-protected-units must list plain unit names')
            helper = os.path.join(d.getVar('libexecdir'), 'cc-systemd-unit-files')
            helper_path = os.path.join(destdir, helper.lstrip('/'))
            os.makedirs(os.path.dirname(helper_path), exist_ok=True)
            with open(os.path.join(workdir, 'cc-systemd-unit-files')) as f:
                script = f.read()
            with open(helper_path, 'w') as f:
                f.write(script.replace('@PROTECTED_UNITS@', '|'.join(protected)))
            os.chmod(helper_path, 0o755)
            unit_dir = os.path.join(destdir, systemd_unitdir.lstrip('/'), 'system')
            for verb in ('enable', 'disable'):
                with open(os.path.join(unit_dir, 'cc-systemd-%s@.service' % verb), 'w') as f:
                    # The image policy derives its per-unit helpers from these.
                    f.write('[Unit]\nDescription=Cloud Connector unit-file helper\n'
                            '[Service]\nType=oneshot\nExecStart=%s %s %%I\n'
                            'NoNewPrivileges=yes\nProtectHome=yes\nPrivateTmp=yes\n' % (helper, verb))
            allowed_units = {}
            verbs = {'start', 'stop', 'restart', 'reload', 'reset-failed', 'enable', 'disable'}
            legacy = False
            enabled_systemd = False
            for plugin in oci_plugins:
                if not plugin.get('enabled', True) or plugin['source']['name'].rsplit('/', 1)[-1].split(':')[0] != 'cc-plugin-systemd':
                    continue
                enabled_systemd = True
                config = plugin.get('config') or {}
                actions = config.get('service_actions')
                if actions is not None and not isinstance(actions, dict):
                    bb.fatal('systemd plugin service_actions must be a map')
                entries = actions.items() if actions is not None else []
                for name, configured_verbs in entries:
                    if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9@:_\\.-]{1,255}', name) or name.startswith('-') or '..' in name:
                        bb.fatal('systemd plugin allow-list contains an invalid unit name')
                    unit = name if name.endswith('.service') else name + '.service'
                    if len(unit) > 255:
                        bb.fatal('systemd plugin allow-list contains an overlong unit name')
                    if not isinstance(configured_verbs, (list, set)) or not set(configured_verbs) <= verbs:
                        bb.fatal('systemd plugin service_actions contains an invalid action')
                    unit_verbs = allowed_units.setdefault(unit, set())
                    unit_verbs.update(configured_verbs)
                if actions is None:
                    legacy = True
            if legacy:
                bb.warn('systemd plugin: no unit list; next major release requires one; broad service actions remain available')
            if not enabled_systemd:
                rule_path = os.path.join(rules_dir, '20-cloud-connector-manage-units.rules')
                with open(rule_path) as f:
                    rule = f.read()
                with open(rule_path, 'w') as f:
                    f.write(rule.replace('var LEGACY = true;', 'var LEGACY = false;'))
            manifest = os.path.join(destdir, d.getVar('datadir').lstrip('/'), 'cloudconnector', 'systemd-policy.json')
            os.makedirs(os.path.dirname(manifest), exist_ok=True)
            shutil.copy2(os.path.join(workdir, '20-cloud-connector-manage-units.rules'),
                         os.path.join(os.path.dirname(manifest), '20-cloud-connector-manage-units.rules.template'))
            with open(manifest, 'w') as f:
                json.dump({
                    'units': {unit: sorted(actions) for unit, actions in sorted(allowed_units.items())},
                    'legacy': legacy,
                    'rule_path': os.path.join(sysconfdir, 'polkit-1/rules.d/20-cloud-connector-manage-units.rules'),
                    'unit_dir': os.path.join(systemd_unitdir, 'system'),
                    'protected': protected,
                }, f)
        # rules.d is shared with polkit; match its 0700 polkitd:root or rpm
        # rejects the conflicting dir metadata.
        os.chmod(rules_dir, 0o700)
        subprocess.check_call(['chown', 'polkitd:root', rules_dir])

    # /usr/bin/cloud-connector wrapper: puts the binary on PATH so the client
    # subcommands (status, ping, get-config, plugin actions) are reachable. The
    # CLI is subcommand-based (clap); --config belongs to `daemon start` only
    # (the systemd unit passes it), so it must NOT be baked in here or it would
    # break every client subcommand.
    wrapper_dir = os.path.join(destdir, 'usr', 'bin')
    os.makedirs(wrapper_dir, exist_ok=True)
    wrapper_path = os.path.join(wrapper_dir, 'cloud-connector')
    with open(wrapper_path, 'w') as f:
        f.write('#!/bin/sh\nexec %s/cloud-connector "$@"\n' % cc_dir)
    os.chmod(wrapper_path, 0o755)

    # The TLS credentials dir is not created here: under /var/lib it is
    # provisioned by StateDirectory=; elsewhere it is the integrator's (warned
    # at parse time).

    # tmpfiles.d: grant the cloud-connector group write on each EVerest config dir
    # so the daemon can swap the config symlink. Non-recursive.
    everest_dirs = (d.getVar('EVEREST_CONFIG_DIRS') or '').split()
    if everest_dirs:
        sysconfdir = d.getVar('sysconfdir')
        tmpfiles_dir = os.path.join(destdir, sysconfdir.lstrip('/'), 'tmpfiles.d')
        os.makedirs(tmpfiles_dir, exist_ok=True)
        lines = [
            "# Generated by cloudconnector-install.bbclass.",
            "# Lets the cloud-connector group write the EVerest config dir(s) so",
            "# the daemon can swap the config symlink (config switching).",
        ]
        lines += ['z %s 0775 root cloud-connector -' % p for p in everest_dirs]
        with open(os.path.join(tmpfiles_dir, 'cloud-connector-everest.conf'), 'w') as f:
            f.write('\n'.join(lines) + '\n')
}

inherit systemd
