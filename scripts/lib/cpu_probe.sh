# shellcheck shell=bash
# CPU feature probe for prebuilt release binaries (#4730).
#
# Some prebuilt binaries (e.g. OfficeCLI, Node) may require x86-64-v3
# (AVX2). Probe before install so the operator sees a clear message rather
# than a silent SIGILL. SIGILL is never the error message.
#
# AVX2 is an x86_64 requirement only: ARM /proc/cpuinfo has no avx2 flag
# and its prebuilt binaries do not need it, so probe x86_64 alone.
check_avx2() {
    [ "$(uname -m)" = "x86_64" ] || return 0
    if ! grep -qw avx2 /proc/cpuinfo 2>/dev/null; then
        echo "ERROR: needs AVX2 (x86-64-v3); this CPU lacks it" >&2
        return 1
    fi
    return 0
}
