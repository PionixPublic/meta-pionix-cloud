SUMMARY = "ORAS CLI — OCI Registry As Storage"
DESCRIPTION = "Command-line tool for pushing and pulling OCI artifacts. \
Used at build time by cloudconnector-install.bbclass to fetch the cloud \
connector binary and plugins from an OCI registry."
HOMEPAGE = "https://oras.land"
LICENSE = "Apache-2.0"
LIC_FILES_CHKSUM = "file://LICENSE;md5=019fcb726ce54798fc2e56a02520dae8"

inherit native

# The v1.3.6 release binaries use Go 1.26.9. Build the immutable tagged source
# with the patched Go 1.27.3 toolchain on both supported build hosts.
ORAS_COMMIT = "9b1fc815f6b7fba743f08b9b5c5846639cc11d3c"
GO_VERSION = "1.27.3"
SRC_URI = "git://github.com/oras-project/oras.git;protocol=https;nobranch=1"
SRCREV = "${ORAS_COMMIT}"

python __anonymous() {
    build_arch = d.getVar('BUILD_ARCH')
    arch_map = {
        'x86_64':  ('amd64', '65efbc80fdc1fa2cd2631cad5b481777a68e8725f34e89f50fc6ac714e379b40'),
        'aarch64': ('arm64', 'a06e99309dbcbdca1a8ccd2282c3ee146e55930886e26b4f1193269587165f49'),
    }

    if build_arch not in arch_map:
        bb.fatal('oras-native: unsupported build host architecture: %s' % build_arch)

    go_arch, sha256 = arch_map[build_arch]
    d.appendVar('SRC_URI', ' https://go.dev/dl/go%s.linux-%s.tar.gz;name=go' % (d.getVar('GO_VERSION'), go_arch))
    d.setVarFlag('SRC_URI', 'go.sha256sum', sha256)
}

S = "${WORKDIR}/git"

# Go modules are authenticated by upstream go.sum. Fetch them in do_compile,
# since the Yocto-provided Go 1.22 cannot build this release's Go 1.26 module.
do_compile[network] = "1"
do_compile() {
    export GOTOOLCHAIN=local CGO_ENABLED=0
    export GOPATH="${WORKDIR}/gopath" GOCACHE="${WORKDIR}/gocache"
    ${WORKDIR}/go/bin/go build -mod=readonly -modcacherw -trimpath -o ${B}/oras ./cmd/oras
    ${WORKDIR}/go/bin/go version -m ${B}/oras | head -1
}

do_install() {
    install -d ${D}${bindir}
    install -m 0755 ${B}/oras ${D}${bindir}/oras
}
