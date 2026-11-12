SUMMARY = "Pionix Cloud Connector"
DESCRIPTION = "Cloud connectivity service for EV charging devices. \
Fetches the cloud-connector binary and OCI plugins from a registry, \
installs them at paths declared in cloud-connector.yaml, and installs \
a systemd unit to run the service."
HOMEPAGE = "https://pionix.com"
LICENSE = "CLOSED"

# _%.bb yields PV="%", which is invalid for RPM packaging. Pin a real version.
PV = "0.5.2"

SRC_URI = "file://cloud-connector.service \
           file://10-cloud-connector-reboot.rules \
           file://20-cloud-connector-manage-units.rules \
           file://dbus-cloudconnector-rauc.conf \
           file://60-cloud-connector-tpm.rules \
           "

# polkit-reboot: lets the unprivileged user reboot via logind. Always on;
# reboot_command is a free-form shell string, so unlike rauc-dbus-access below
# this can't be derived from the config. Remove it if reboots are authorized
# another way (root or CAP_SYS_BOOT).
# polkit-manage-units: lets the unprivileged user act on systemd units — start,
# stop, restart, reload and reset-failed on any unit, plus enabling and disabling
# them at boot — which the systemd plugin needs for cloud-initiated service
# actions. Defaults on iff that plugin is enabled in the config. Leaving it off
# degrades cleanly: the plugin probes polkit per action group and withholds the
# capabilities whose rule is absent.
PACKAGECONFIG ??= "polkit-reboot \
                   ${@'rauc-dbus-access' if d.getVar('CLOUDCONNECTOR_RAUC_UPDATER_ENABLED') else ''} \
                   ${@'polkit-manage-units' if d.getVar('CLOUDCONNECTOR_SYSTEMD_PLUGIN_ENABLED') else ''} \
                   ${@'tpm-device-access' if d.getVar('CLOUDCONNECTOR_TPM_DEVICE_USED') else ''}"
PACKAGECONFIG[polkit-reboot] = ",,,polkit"
PACKAGECONFIG[polkit-manage-units] = ",,,polkit"

# rauc-dbus-access: D-Bus policy for RAUC's Installer interface (root-only by
# default). Defaults on iff the rauc-updater plugin is enabled in the config.
PACKAGECONFIG[rauc-dbus-access] = ""

# tpm-device-access: the tss group, a udev rule giving it /dev/tpmrm*, and the
# unit's SupplementaryGroups=tss. Defaults on iff the config opens a `device:`
# TCTI (a TPM-resident client key or a plugin's tpm_tcti).
PACKAGECONFIG[tpm-device-access] = ""

DEPENDS = "oras-native python3-pyyaml-native"

inherit cloudconnector-install useradd systemd

SYSTEMD_SERVICE:${PN} = "cloud-connector.service"
SYSTEMD_AUTO_ENABLE:${PN} = "enable"

# Path vars are set at parse time by cloudconnector-install.bbclass.
FILES:${PN} = " \
    ${CC_DIRECTORY} \
    ${PLUGINS_DIRECTORY} \
    ${CC_CONFIG_PATH} \
    /usr/bin/cloud-connector \
    ${bindir}/rig \
    ${sysconfdir}/tmpfiles.d/cloud-connector-rig.conf \
    ${systemd_unitdir}/system/cloud-connector.service \
    ${sysconfdir}/tmpfiles.d/cloud-connector-everest.conf \
"

# Installed only under their respective PACKAGECONFIG flags; unlisted paths are fine.
FILES:${PN} += "${sysconfdir}/polkit-1/rules.d/10-cloud-connector-reboot.rules"
FILES:${PN} += "${sysconfdir}/polkit-1/rules.d/20-cloud-connector-manage-units.rules"
FILES:${PN} += "${sysconfdir}/dbus-1/system.d/dbus-cloudconnector-rauc.conf"
FILES:${PN} += "${nonarch_base_libdir}/udev/rules.d/60-cloud-connector-tpm.rules"

python do_install:append() {
    import os
    import shutil

    packageconfig = (d.getVar('PACKAGECONFIG') or '').split()
    workdir = d.getVar('WORKDIR')
    destdir = d.getVar('D')

    if 'rauc-dbus-access' in packageconfig:
        sysconfdir = d.getVar('sysconfdir')
        policy_dir = os.path.join(destdir, sysconfdir.lstrip('/'), 'dbus-1', 'system.d')
        os.makedirs(policy_dir, exist_ok=True)
        shutil.copy2(
            os.path.join(workdir, 'dbus-cloudconnector-rauc.conf'),
            os.path.join(policy_dir, 'dbus-cloudconnector-rauc.conf'),
        )

    if 'tpm-device-access' in packageconfig:
        rules_dir = os.path.join(destdir, d.getVar('nonarch_base_libdir').lstrip('/'), 'udev', 'rules.d')
        os.makedirs(rules_dir, exist_ok=True)
        shutil.copy2(
            os.path.join(workdir, '60-cloud-connector-tpm.rules'),
            os.path.join(rules_dir, '60-cloud-connector-tpm.rules'),
        )
}

# tss is created here as well because the image need not carry tpm2-tss;
# useradd skips a group that already exists.
GROUPADD_PARAM:${PN} = "-r cloud-connector${@'; -r agent' if d.getVar('CLOUDCONNECTOR_RIG_ENABLED') else ''}${@bb.utils.contains('PACKAGECONFIG', 'tpm-device-access', '; -r tss', '', d)}"
USERADD_PARAM:${PN} = "-r -g cloud-connector -s /sbin/nologin -d /nonexistent cloud-connector"
GROUPMEMS_PARAM:${PN} = "-g cloud-connector -a root"
USERADD_PACKAGES = "${PN}"

# Declare polkitd (matching polkit's own definition) so do_install can chown the
# shared rules.d to polkitd:root and avoid an rpm dir-ownership conflict.
USERADD_PARAM:${PN} += "${@bb.utils.contains_any('PACKAGECONFIG', 'polkit-reboot polkit-manage-units', '; --system --no-create-home --user-group --home-dir ${sysconfdir}/polkit-1 polkitd', '', d)}"

# Pre-compiled, fully static musl binaries: no .so consumed or provided, no
# source for debug info, and not to be rewritten (may be digest-pinned). Disable
# the QA checks that assume a source-built, dynamically-linked package.
INHIBIT_PACKAGE_STRIP = "1"
INHIBIT_PACKAGE_DEBUG_SPLIT = "1"
INSANE_SKIP:${PN} += "file-rdeps"
EXCLUDE_FROM_SHLIBS = "1"
