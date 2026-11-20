# Preset-all creates Alias= links before the image policy reads the rootfs.
python do_image:append() {
    import os

    manifest = os.path.join(d.getVar('IMAGE_ROOTFS'), d.getVar('datadir').lstrip('/'),
                            'cloudconnector/systemd-policy.json')
    if os.path.isfile(manifest):
        bb.build.exec_func('cloudconnector_finalize_systemd_policy', d)
        bb.build.exec_func('reproducible_final_image_task', d)
}

python cloudconnector_finalize_systemd_policy() {
    import hashlib
    import json
    import os
    import re

    root = d.getVar('IMAGE_ROOTFS')
    manifest = os.path.join(root, d.getVar('datadir').lstrip('/'), 'cloudconnector/systemd-policy.json')
    if not os.path.isfile(manifest):
        return

    with open(manifest) as f:
        policy = json.load(f)
    template = os.path.join(os.path.dirname(manifest),
                            '20-cloud-connector-manage-units.rules.template')
    if not os.path.isfile(template):
        bb.fatal('systemd policy manifest has no rule template')
    configured = policy['units']
    rule_path = os.path.join(root, policy['rule_path'].lstrip('/'))
    if not os.path.isfile(rule_path):
        bb.fatal('systemd policy manifest has no installed polkit rule')

    # Disabling these units can remove the connector's route back after reboot.
    protected = set(policy['protected'])

    class Unsafe(Exception):
        pass
    search_dirs = ('/etc/systemd/system', '/run/systemd/system',
                   '/usr/local/lib/systemd/system', '/usr/lib/systemd/system',
                   '/lib/systemd/system')

    def root_path(path):
        pending = os.path.normpath('/' + path.lstrip('/')).split('/')[1:]
        parts = []
        links = 0
        while pending:
            part = pending.pop(0)
            if part in ('', '.'):
                continue
            if part == '..':
                if parts:
                    parts.pop()
                continue
            parts.append(part)
            candidate = os.path.join(root, *parts)
            if os.path.islink(candidate):
                links += 1
                if links > 40:
                    bb.fatal('systemd policy: symlink loop at %s' % path)
                target = os.readlink(candidate)
                if target.startswith('/'):
                    parts = []
                else:
                    parts.pop()
                pending = target.split('/') + pending
        return os.path.join(root, *parts)

    def checked(path):
        resolved = root_path(path)
        current = resolved
        while current != root:
            try:
                info = os.stat(current)
            except FileNotFoundError:
                raise Unsafe('%s resolves to a missing path' % path)
            if info.st_uid != 0 or info.st_mode & 0o022:
                raise Unsafe('%s is not root-owned and non-writable by group/others' % path)
            current = os.path.dirname(current)
        return resolved

    def unit_file(name):
        candidates = [name]
        if re.fullmatch(r'[^@]+@[^@]+\.service', name):
            candidates.append(name.split('@', 1)[0] + '@.service')
        for candidate in candidates:
            for directory in search_dirs:
                path = directory + '/' + candidate
                resolved = root_path(path)
                if os.path.isfile(resolved):
                    checked(directory)
                    checked(path)
                    return resolved
        return None

    def aliases(file):
        names = set()
        for directory in search_dirs:
            resolved = root_path(directory)
            if not os.path.isdir(resolved):
                continue
            for name in os.listdir(resolved):
                path = directory + '/' + name
                if name.endswith(('.service', '.socket')) and os.path.islink(os.path.join(resolved, name)) and root_path(path) == file:
                    names.add(name)
        return names

    def unit_lines(path):
        with open(path) as f:
            lines = iter(f)
            for raw in lines:
                line = raw.strip()
                while line.endswith('\\'):
                    line = line[:-1] + next(lines, '').strip()
                yield line

    # The booleans systemd's parse_boolean() accepts as true.
    def has_allow_isolate(file, name):
        for path in [file] + dropins(name):
            section = ''
            for line in unit_lines(path):
                if line.startswith('[') and line.endswith(']'):
                    section = line[1:-1]
                elif section == 'Unit' and re.fullmatch(r'AllowIsolate\s*=\s*(1|yes|y|true|t|on)', line, re.I):
                    return True
        return False

    def dropins(name, validate=True):
        stem, suffix = name.rsplit('.', 1)
        prefixes = [suffix + '.d', name + '.d']
        if '@' in stem and not stem.endswith('@'):
            prefixes.append(stem.split('@', 1)[0] + '@.' + suffix + '.d')
        for index, char in enumerate(stem):
            if char == '-':
                prefixes.append(stem[:index + 1] + '.' + suffix + '.d')
        files = []
        for directory in search_dirs:
            for suffix in prefixes:
                path = directory + '/' + suffix
                resolved = root_path(path)
                if not os.path.isdir(resolved):
                    continue
                if validate:
                    checked(directory)
                    checked(path)
                for filename in sorted(os.listdir(resolved)):
                    if filename.endswith('.conf'):
                        entry = os.path.join(resolved, filename)
                        if os.path.islink(entry) and os.readlink(entry) == '/dev/null':
                            continue
                        if not validate and not os.path.exists(root_path(path + '/' + filename)):
                            continue
                        file_path = path + '/' + filename
                        files.append(checked(file_path) if validate else root_path(file_path))
        return files

    def install_effects(name, file, validate=True):
        effects = {'Alias': set(), 'Also': set()}
        instance = name.split('@', 1)[1].rsplit('.', 1)[0] if '@' in name and not name.split('@', 1)[1].startswith('.') else ''
        for path in [file] + dropins(name, validate):
            section = ''
            for line in unit_lines(path):
                if line.startswith('[') and line.endswith(']'):
                    section = line[1:-1]
                elif section == 'Install' and '=' in line and not line.startswith(('#', ';')):
                    key, value = line.split('=', 1)
                    if key.strip() in effects:
                        effects[key.strip()].update(entry.replace('%i', instance) for entry in value.split())
        return effects

    def is_protected(name):
        return name in protected or name.startswith('cc-systemd-')

    def template_helper(verb, name):
        escaped = ''.join(chr(byte) if chr(byte).isalnum() or chr(byte) in ':_' or byte == ord('.') and index != 0
                          else '\\x%02x' % byte for index, byte in enumerate(name.encode()))
        return 'cc-systemd-%s@%s.service' % (verb, escaped)

    def missing_alias(name):
        for directory in search_dirs:
            resolved = root_path(directory)
            if not os.path.isdir(resolved):
                continue
            for entry in os.listdir(resolved):
                if not entry.endswith(('.service', '.socket')):
                    continue
                file = root_path(directory + '/' + entry)
                if os.path.isfile(file) and name in install_effects(entry, file, False)['Alias']:
                    return entry
        return None

    def inspect(name, visited, verb):
        file = unit_file(name)
        if file is None:
            alias_target = missing_alias(name)
            if alias_target:
                raise Unsafe('alias %s has no unit file in rootfs (declared by %s)' % (name, alias_target))
            bb.warn('systemd policy: %s is absent from image rootfs; no enablement helper' % name)
            return False
        canonical = name if os.path.basename(file).endswith('@.service') else os.path.basename(file)
        if verb == 'disable' and (is_protected(name) or is_protected(canonical)):
            return False
        file_aliases = aliases(file)
        if verb == 'disable' and any(is_protected(alias) for alias in file_aliases):
            return False
        if canonical in visited:
            return True
        visited.add(canonical)
        effects = install_effects(canonical, file)
        for alias in file_aliases | {name} | effects['Alias']:
            alias_effects = install_effects(alias, file)
            for key in effects:
                effects[key].update(alias_effects[key])
        for alias in effects['Alias']:
            if '%' in alias or '\\' in alias:
                raise Unsafe('%s has unsafe Alias=%s' % (canonical, alias))
            if is_protected(alias):
                if verb == 'disable':
                    return False
                raise Unsafe('%s has unsafe Alias=%s' % (canonical, alias))
            alias_file = unit_file(alias)
            if alias_file and is_protected(os.path.basename(alias_file)):
                if verb == 'disable':
                    return False
                raise Unsafe('%s has unsafe Alias=%s' % (canonical, alias))
        for also in effects['Also']:
            if '%' in also or '\\' in also:
                raise Unsafe('%s has unsafe Also=%s' % (canonical, also))
            if not inspect(also, visited, verb):
                return False
        return True

    allowed = {}
    helpers = set()
    unit_dir = root_path(policy['unit_dir'])
    os.makedirs(unit_dir, exist_ok=True)
    for entry in os.listdir(unit_dir):
        if re.fullmatch(r'cc-systemd-(enable|disable)-[0-9a-f]{64}\.service', entry):
            os.remove(os.path.join(unit_dir, entry))
    for supplied, verbs in sorted(configured.items()):
        unit_helpers = {}
        try:
            for directory in search_dirs:
                if os.path.isdir(root_path(directory)):
                    checked(directory)
            file = unit_file(supplied)
            if file is None:
                alias_target = missing_alias(supplied)
                if alias_target:
                    raise Unsafe('alias %s has no unit file in rootfs (declared by %s)' % (supplied, alias_target))
                bb.warn('systemd policy: %s is absent from image rootfs; no fixed enablement helper' % supplied)
                canonical = supplied
            else:
                canonical = supplied if os.path.basename(file).endswith('@.service') else os.path.basename(file)
                if canonical != supplied:
                    bb.note('systemd policy: resolved alias %s to %s' % (supplied, canonical))
                    dropins(supplied)
                dropins(canonical)
                for alias in aliases(file):
                    dropins(alias)
            isolate = file is not None and any(has_allow_isolate(file, name) for name in aliases(file) | {canonical, supplied})
            for verb in ('enable', 'disable'):
                if verb not in verbs:
                    continue
                if file is None:
                    if verb == 'disable' and is_protected(canonical):
                        continue
                    helper = template_helper(verb, canonical)
                    if len(helper) > 255:
                        bb.warn('systemd policy: template helper for %s exceeds systemd unit name limit' % canonical)
                    else:
                        unit_helpers[helper] = None
                    continue
                if not inspect(supplied, set(), verb):
                    if verb == 'disable':
                        bb.warn('systemd policy: disable not permitted for %s; no disable helper' % supplied)
                    continue
                checked(policy['unit_dir'])
                digest = hashlib.sha256(canonical.encode()).hexdigest()
                # systemd C-unescapes ExecStart= arguments.
                argument = canonical.replace('\\', '\\\\')
                with open(os.path.join(unit_dir, 'cc-systemd-%s@.service' % verb)) as f:
                    unit_helpers['cc-systemd-%s-%s.service' % (verb, digest)] = f.read().replace('%I', argument)
        except Unsafe as error:
            bb.warn('systemd policy: %s; no grant for %s' % (error, supplied))
            continue
        actions = allowed.setdefault(canonical, set())
        actions.update(verbs)
        if isolate and 'start' in actions:
            bb.warn('systemd policy: %s has AllowIsolate=yes; start grant omitted' % canonical)
            actions.discard('start')
        for helper, content in unit_helpers.items():
            helpers.add(helper)
            if content is not None:
                with open(os.path.join(unit_dir, helper), 'w') as f:
                    f.write(content)
                os.chmod(os.path.join(unit_dir, helper), 0o644)
    with open(template) as f:
        rule = f.read()
    image_rule_path = rule_path if policy['legacy'] else os.path.join(os.path.dirname(rule_path), '19-cloud-connector-manage-units.rules')
    with open(image_rule_path, 'w') as f:
        f.write(rule.replace('var UNITS = {};', 'var UNITS = %s;' % json.dumps({unit: {verb: True for verb in sorted(actions - {'enable', 'disable'})} for unit, actions in sorted(allowed.items())}))
                    .replace('var HELPERS = {};', 'var HELPERS = %s;' % json.dumps(dict.fromkeys(sorted(helpers), True)))
                    .replace('var LEGACY = true;', 'var LEGACY = %s;' % str(policy['legacy']).lower())
                    .replace('var AUTHORITATIVE = false;', 'var AUTHORITATIVE = %s;' % str(not policy['legacy']).lower()))
}
