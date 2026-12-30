#!/bin/bash
# Genesis v3 — Full First-Run Installer
# Sets up the complete Genesis environment from a fresh Ubuntu system.
# Handles prerequisites, systemd services, Claude Code,
# interactive API key setup, and smoke testing.
#
# Usage:
#   git clone <genesis-repo>
#   cd genesis
#   ./scripts/install.sh [--non-interactive] [--force-interactive]
#
# Flags:
#   --non-interactive    Skip all prompts (for CI, scripted installs)
#   --force-interactive  Force prompts even if keys already exist
#
# Environment variables (all optional):
#   VENV_PATH              — Python venv path (default: $REPO_DIR/.venv)
#   SECRETS_PATH           — secrets.env location (default: $REPO_DIR/secrets.env)
#   QDRANT_URL             — Qdrant server URL (default: http://localhost:6333)
#   OLLAMA_URL             — Ollama server URL (default: http://localhost:11434)
#   OLLAMA_EMBEDDING_MODEL — Ollama embedding model (default: qwen3-embedding:0.6b-fp16)
#   GENESIS_ENABLE_OLLAMA  — Enable local Ollama (default: false; cloud is default)
#   QDRANT_VERSION         — Qdrant version to install if missing (default: 1.14.0)
#   CC_VERSION             — Claude Code version to install (default from scripts/lib/cc_version.sh)
#   GH_VERSION             — gh CLI version if pkg-mgr fails (default: 2.65.0)
#   RIPGREP_VERSION        — ripgrep version if pkg-mgr fails (default: 14.1.1)
#   NODE_MAJOR             — Node.js major version (default: 22)
#   GENESIS_INSTALL_STRICT — exit nonzero on any smoke failure/setup warning (default: 0; used by CI)

set -euo pipefail

# ── CLI flags ────────────────────────────────────────────────
INTERACTIVE="auto"  # auto | off | on
while [ $# -gt 0 ]; do
    case "$1" in
        --non-interactive)   INTERACTIVE="off" ;;
        --force-interactive) INTERACTIVE="on" ;;
        --standalone)        true ;;  # no-op, kept for backward compat
        -h|--help)
            sed -n '2,/^$/{ s/^# \?//; p }' "$0"
            exit 0
            ;;
        *) echo "  Unknown option: $1"; exit 1 ;;
    esac
    shift
done

# Determine whether to prompt the user
should_prompt() {
    [ "$INTERACTIVE" = "on" ] && return 0
    [ "$INTERACTIVE" = "off" ] && return 1
    # auto: prompt only if stdin is a TTY
    [ -t 0 ] && return 0
    return 1
}

# Write a key=value to secrets.env atomically (no sed metacharacter risk, and no
# lost/duplicated key on interruption). Builds the full new content in a temp file
# in the same dir, then a single atomic rename. mktemp creates the temp 0600, so
# the secret is never world-readable mid-write; perms are matched to the original.
# NOTE: `key` is used as a grep BRE anchor (`^${key}=`); all callers pass literal
# [A-Z_]+ enum keys, so there is no regex metacharacter in the key name.
set_secret() {
    local key="$1" value="$2" file="$3" tmp
    tmp="$(mktemp "${file}.XXXXXX")" || return 1
    # All existing lines except this key, then the (single) new line.
    { grep -v "^${key}=" "$file" 2>/dev/null || true; printf '%s=%s\n' "$key" "$value"; } > "$tmp" \
        || { rm -f "$tmp"; return 1; }
    [ -f "$file" ] && chmod --reference="$file" "$tmp" 2>/dev/null || true
    mv -f "$tmp" "$file" || { rm -f "$tmp"; return 1; }
}

# ── HOME guard ───────────────────────────────────────────────
# Ensure HOME is set (may be empty in container sessions without login shell)
# and persisted in /etc/environment so all future sessions inherit it. Resolve
# from passwd by uid (robust when the name lookup is missing) and fail closed
# rather than proceed with HOME="" (which `set -u` would not catch).
if [ -z "${HOME:-}" ]; then
    HOME="$(getent passwd "$(id -u)" 2>/dev/null | cut -d: -f6)" || HOME=""
    [ -n "$HOME" ] || { echo "ERROR: HOME is unset and could not be resolved from passwd." >&2; exit 1; }
    export HOME
fi
if ! grep -q "^HOME=" /etc/environment 2>/dev/null; then
    # /etc/environment is root-owned. Persist HOME best-effort: write directly
    # if it is writable (root installs), else via passwordless sudo. If neither
    # works, skip silently -- HOME is already exported above, so persistence
    # here is not required. A plain `>> /etc/environment` as a non-root user
    # leaks a shell redirection error ("Permission denied") that 2>/dev/null
    # cannot suppress, because the shell opens the redirect target before
    # applying redirections.
    # A missing /etc/environment in a writable /etc is directly creatable — plain
    # `-w` is false for a nonexistent path, which would otherwise skip creation and
    # lose the persisted HOME on a minimal/container root image (where the previous
    # `>>` created the file). Before appending, ensure the file ends in a newline so
    # an unterminated final assignment isn't concatenated onto (`FOO=barHOME=...`).
    if [ -w /etc/environment ] || { [ ! -e /etc/environment ] && [ -w /etc ]; }; then
        if [ -s /etc/environment ] && [ -n "$(tail -c1 /etc/environment 2>/dev/null)" ]; then
            printf '\n' >> /etc/environment 2>/dev/null || true
        fi
        echo "HOME=$HOME" >> /etc/environment 2>/dev/null || true
    elif command -v sudo >/dev/null 2>&1; then
        if [ -s /etc/environment ] && [ -n "$(sudo -n tail -c1 /etc/environment 2>/dev/null)" ]; then
            printf '\n' | sudo -n tee -a /etc/environment >/dev/null 2>&1 || true
        fi
        echo "HOME=$HOME" | sudo -n tee -a /etc/environment >/dev/null 2>&1 || true
    fi
fi

# ── TMPDIR guard ─────────────────────────────────────────────
# pip downloads large wheels (e.g. torch ~2GB) to TMPDIR and will fail
# with "No space left on device" if /tmp is a small tmpfs (512MB in
# Incus/LXC containers).
if [ -z "${TMPDIR:-}" ]; then
    tmp_avail=$(df --output=avail /tmp 2>/dev/null | tail -1 | tr -d ' ')
    if [ -n "$tmp_avail" ] && [ "$tmp_avail" -lt 2097152 ] 2>/dev/null; then
        mkdir -p "$HOME/tmp"
        export TMPDIR="$HOME/tmp"
        echo "  NOTE: /tmp is small ($(df -h /tmp | tail -1 | awk '{print $4}') avail)."
        echo "        Using $TMPDIR for pip downloads to avoid 'No space left on device'."
        echo ""
    fi
fi

# ── Path setup ───────────────────────────────────────────────
SCRIPT_DIR="$(unset CDPATH; cd "$(dirname "$0")" && pwd)"
REPO_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
VENV_PATH="${VENV_PATH:-$REPO_DIR/.venv}"
# shellcheck source=lib/secrets_path.sh
. "$SCRIPT_DIR/lib/secrets_path.sh"
SECRETS_FILE="$(genesis_secrets_path "$REPO_DIR")"
SETUP_WARNINGS=0
# Every setter of SETUP_WARNINGS goes through setup_warn, so the flag can name
# its own causes. The flag alone made a strict-mode failure undiagnosable: the
# exit line said only "SETUP_WARNINGS=1" while eight separate sites can set it,
# several of which print no "WARNING:" text at all — so identifying the cause
# meant grepping the script for setters and cross-reading a 900-line CI log.
# A newline-joined string rather than an array: nothing else in this script uses
# arrays, and an empty-array expansion under `set -u` is a bash-version trap.
SETUP_WARNING_LOG=""
setup_warn() {
    SETUP_WARNINGS=1
    SETUP_WARNING_LOG="${SETUP_WARNING_LOG}${SETUP_WARNING_LOG:+
}    • $1"
}
TOTAL_STEPS=14

echo ""
echo "  Genesis v3 — Setup"
echo "  ─────────────────────────────────────────"
echo "  Mode: standalone"
echo ""
echo "  TIP: This script is safe to re-run at any point. If you get"
echo "  disconnected or something fails, just run it again — it detects"
echo "  what's already done and picks up where it left off."
echo ""

# ══════════════════════════════════════════════════════════════
# Pre-flight checks — run BEFORE any mutations. Fail fast.
# ══════════════════════════════════════════════════════════════
echo "  Pre-flight checks..."
PREFLIGHT_OK=1

# Size constants (KB)
_KB_PER_GB=1048576
_MIN_DISK_KB=$(( 5 * _KB_PER_GB ))   # 5GB
_WARN_DISK_KB=$(( 10 * _KB_PER_GB )) # 10GB
_MIN_RAM_KB=$(( _KB_PER_GB + _KB_PER_GB / 2 ))  # 1.5GB (2GB VMs report ~1.8GB after kernel)
_WARN_RAM_KB=$(( 4 * _KB_PER_GB ))   # 4GB

# Disk: >= 5GB free on $HOME (Genesis ~2GB + Qdrant ~1GB + headroom)
# AZ with torch needs more but torch is optional for cloud-primary setups.
home_avail_kb=$(df --output=avail "$HOME" 2>/dev/null | tail -1 | tr -d ' ')
if [ -n "$home_avail_kb" ] && [ "$home_avail_kb" -lt "$_MIN_DISK_KB" ] 2>/dev/null; then
    home_avail_h=$(df -h "$HOME" | tail -1 | awk '{print $4}')
    echo "    FAIL  Disk: need >= 5GB free on \$HOME, only $home_avail_h available"
    # Check if running inside a container with a separate larger disk on the host
    if [ -f /run/incus_config/config.toml ] || grep -q 'container\|lxc' /proc/1/environ 2>/dev/null || \
       [ -f /.dockerenv ] || grep -qE '^(lxc|incus)' /proc/1/cgroup 2>/dev/null; then
        _root_dev=$(df --output=source / 2>/dev/null | tail -1)
        _home_dev=$(df --output=source "$HOME" 2>/dev/null | tail -1)
        if [ "$_root_dev" = "$_home_dev" ]; then
            echo ""
            echo "    Running in a container on a split-disk host (e.g. GCP with /home on a"
            echo "    separate disk)? Re-run host-setup.sh on the host — it will automatically"
            echo "    bind the larger disk into the container's home directory."
            echo "    Manual fix on the host:"
            echo "      sudo mkdir -p /home/genesis-home"
            echo "      sudo chown 1001000:1001000 /home/genesis-home   # for ubuntu UID 1000"
            echo "      incus config device add genesis homedisk disk source=/home/genesis-home path=/home/ubuntu"
            echo "      incus restart genesis"
        fi
    fi
    PREFLIGHT_OK=0
elif [ -n "$home_avail_kb" ] && [ "$home_avail_kb" -lt "$_WARN_DISK_KB" ] 2>/dev/null; then
    echo "    WARN  Disk: $(df -h "$HOME" | tail -1 | awk '{print $4}') free (10GB+ recommended)"
else
    echo "    OK    Disk: $(df -h "$HOME" | tail -1 | awk '{print $4}') free"
fi

# OS floor: glibc 2.38 (Ubuntu 24.04+) on x86_64 or aarch64. pyproject.toml
# declares the graph engine's wheel, built for nothing else, so off the floor
# the package install in step 6 would fail after pip tried to compile the
# engine from source. The floor lives in lib/falkordb_install.sh, which
# bootstrap.sh and update.sh check too.
if [ -f "$SCRIPT_DIR/lib/falkordb_install.sh" ]; then
    # shellcheck source=lib/falkordb_install.sh
    source "$SCRIPT_DIR/lib/falkordb_install.sh"
    if falkordb_os_floor_ok; then
        echo "    OK    OS: $(getconf GNU_LIBC_VERSION 2>/dev/null) on $("$FALKORDB_UNAME" -m 2>/dev/null)"
    else
        echo "    FAIL  OS: $(falkordb_os_floor_message)"
        PREFLIGHT_OK=0
    fi
fi

# RAM
mem_total_kb=$(grep MemTotal /proc/meminfo 2>/dev/null | awk '{print $2}')
if [ -n "${mem_total_kb:-}" ]; then
    mem_total_gb=$((mem_total_kb / _KB_PER_GB))
    mem_total_mb=$((mem_total_kb / 1024))
    if [ "$mem_total_kb" -lt "$_MIN_RAM_KB" ]; then
        echo "    FAIL  RAM: ${mem_total_mb}MB (need >= 1536MB / a 2GB instance)"
        PREFLIGHT_OK=0
    elif [ "$mem_total_kb" -lt "$_WARN_RAM_KB" ]; then
        echo "    WARN  RAM: ${mem_total_gb}GB (Genesis will work but may be slow)"
    elif [ "$mem_total_kb" -lt 8388608 ]; then
        echo "    OK    RAM: ${mem_total_gb}GB (8GB+ recommended for torch models)"
    else
        echo "    OK    RAM: ${mem_total_gb}GB"
    fi
fi

# Network: critical (hard fail)
for endpoint in github.com pypi.org; do
    if curl --max-time 5 -sf "https://$endpoint" >/dev/null 2>&1; then
        echo "    OK    Network: $endpoint"
    else
        echo "    FAIL  Network: cannot reach $endpoint"
        PREFLIGHT_OK=0
    fi
done

# Network: cloud providers (warning only)
for endpoint in openrouter.ai api.deepinfra.com; do
    if curl --max-time 5 -sf "https://$endpoint" >/dev/null 2>&1; then
        echo "    OK    Network: $endpoint"
    else
        echo "    WARN  Network: $endpoint unreachable (cloud providers may not work)"
    fi
done

# Ports: check 5000 and 6333
if command -v ss &>/dev/null; then
    for port in 5000 6333; do
        bound_by=$(ss -tlnp "sport = :$port" 2>/dev/null | tail -n +2 | head -1)
        if [ -n "$bound_by" ]; then
            echo "    WARN  Port $port already in use"
        fi
    done
else
    echo "    WARN  'ss' not found — cannot check for port conflicts"
fi

# Python 3.12-3.14 — prefer explicit python3.12 binary
# shellcheck source=lib/python312.sh
. "$SCRIPT_DIR/lib/python312.sh"
_install_python312() {
    # Attempt to install Python 3.12 using the available package manager and OS-specific sources.
    if command -v apt-get &>/dev/null; then
        sudo apt-get update -qq 2>/dev/null || true
        if sudo apt-get install -y -qq python3.12 python3.12-venv 2>/dev/null; then
            return 0
        fi
        # Not in default repos — try OS-specific backport source
        if grep -qi 'ubuntu' /etc/os-release 2>/dev/null; then
            echo "    Trying deadsnakes PPA (Ubuntu)..."
            sudo apt-get install -y -qq software-properties-common 2>/dev/null || true
            sudo add-apt-repository -y ppa:deadsnakes/ppa 2>/dev/null || true
            sudo apt-get update -qq 2>/dev/null || true
            sudo apt-get install -y -qq python3.12 python3.12-venv 2>/dev/null && return 0
        elif grep -qi 'debian' /etc/os-release 2>/dev/null; then
            echo "    Trying bookworm-backports (Debian 12)..."
            if ! grep -rq 'backports' /etc/apt/sources.list /etc/apt/sources.list.d/ 2>/dev/null; then
                echo "deb http://deb.debian.org/debian bookworm-backports main" | \
                    sudo tee /etc/apt/sources.list.d/backports.list > /dev/null
            fi
            sudo apt-get update -qq 2>/dev/null || true
            sudo apt-get install -y -qq -t bookworm-backports python3.12 python3.12-venv 2>/dev/null && return 0
        fi
    elif command -v dnf &>/dev/null; then
        sudo dnf install -y python3.12 2>/dev/null && return 0
    elif command -v yum &>/dev/null; then
        sudo yum install -y python3.12 2>/dev/null && return 0
    fi
    # Universal fallback.
    # Works on Debian 12, RHEL, and any Linux where the package manager lacks python3.12.
    genesis_install_python312_uv && return 0
    return 1
}

if command -v python3.12 &>/dev/null; then
    py_version=$(python3.12 --version 2>&1 | grep -oP '\d+\.\d+' || echo "3.12")
    echo "    OK    Python $py_version"
elif command -v python3 &>/dev/null; then
    py_version=$(python3 --version 2>&1 | grep -oP '\d+\.\d+' || echo "0.0")
    # Upper bound mirrors pyproject's requires-python (litellm caps Python <3.15).
    if python3 -c "import sys; sys.exit(0 if (3, 12) <= sys.version_info[:2] < (3, 15) else 1)" 2>/dev/null; then
        if [ "$PREFLIGHT_OK" = 1 ] && genesis_new_venv_wants_python312 "$VENV_PATH" python3; then
            echo "    Python $py_version found, but Genesis is tested on 3.12 — installing python3.12..."
            if genesis_install_python312_uv; then
                py_version=$(python3.12 --version 2>&1 | grep -oP '\d+\.\d+' || echo "3.12")
                echo "    OK    Python $py_version (installed)"
            else
                echo "    WARN  Could not install python3.12; continuing on Python $py_version, which CI does not test. To retry, delete $VENV_PATH and re-run."
                setup_warn "python3.12 could not be installed; the venv uses Python $py_version, which CI does not test"
            fi
        else
            echo "    OK    Python $py_version"
        fi
    else
        # Try to install Python 3.12 explicitly
        echo "    Python $py_version found but 3.12-3.14 required — installing python3.12..."
        _install_python312 || true
        if command -v python3.12 &>/dev/null; then
            py_version=$(python3.12 --version 2>&1 | grep -oP '\d+\.\d+' || echo "3.12")
            echo "    OK    Python $py_version (installed)"
        else
            echo "    FAIL  Python 3.12-3.14 required, found $py_version"
            if command -v apt-get &>/dev/null; then
                echo "    Install manually:"
                echo "      Ubuntu: sudo add-apt-repository ppa:deadsnakes/ppa && sudo apt-get install python3.12 python3.12-venv"
                echo "      Debian: sudo apt-get install -t bookworm-backports python3.12 python3.12-venv"
            else
                echo "    Install manually: sudo dnf install python3.12"
            fi
            PREFLIGHT_OK=0
        fi
    fi
else
    echo "    python3 not found — installing..."
    _install_python312 || true
    if command -v python3.12 &>/dev/null || command -v python3 &>/dev/null; then
        py_version=$( (python3.12 --version 2>&1 || python3 --version 2>&1) | grep -oP '\d+\.\d+' || echo "unknown")
        echo "    OK    Python $py_version (installed)"
    else
        echo "    FAIL  python3 not found and could not auto-install"
        PREFLIGHT_OK=0
    fi
fi

if [ "$PREFLIGHT_OK" = "0" ]; then
    echo ""
    echo "  Pre-flight FAILED — fix the errors above before continuing."
    exit 1
fi
echo ""


# ══════════════════════════════════════════════════════════════
#  Step 0 — Prerequisites (system deps, AZ, venv, requirements)
# ══════════════════════════════════════════════════════════════
echo "  [0/$TOTAL_STEPS] Installing prerequisites..."

# Detect package manager
if command -v apt-get &>/dev/null; then
    _PKG_MGR="apt"
elif command -v dnf &>/dev/null; then
    _PKG_MGR="dnf"
elif command -v yum &>/dev/null; then
    _PKG_MGR="yum"
else
    _PKG_MGR=""
fi

# Helper: install a package, with optional different names per package manager
# Usage: _install_pkg <pkg> [<pkg-for-dnf/yum>]
_install_pkg() {
    local pkg_apt="$1"
    local pkg_dnf="${2:-$1}"
    if [[ "$_PKG_MGR" == "apt" ]]; then
        sudo apt-get install -y -qq "$pkg_apt" 2>/dev/null
    elif [[ "$_PKG_MGR" == "dnf" ]]; then
        sudo dnf install -y "$pkg_dnf" 2>/dev/null
    elif [[ "$_PKG_MGR" == "yum" ]]; then
        sudo yum install -y "$pkg_dnf" 2>/dev/null
    else
        return 1
    fi
}

# Helper: download a binary from a GitHub release tarball
# Usage: _install_github_binary <org/repo> <version> <url_template> <binary_name> [strip_components]
# URL template tokens: {version}, {arch} (x86_64/aarch64), {arch_alt} (amd64/arm64)
_install_github_binary() {
    local repo="$1" version="$2" url_tmpl="$3" bin_name="$4" strip="${5:-0}"
    local arch; arch=$(uname -m)
    local arch_alt="$arch"
    [ "$arch_alt" = "x86_64" ] && arch_alt="amd64"
    [ "$arch_alt" = "aarch64" ] && arch_alt="arm64"
    local url="${url_tmpl//\{version\}/$version}"
    url="${url//\{arch\}/$arch}"
    url="${url//\{arch_alt\}/$arch_alt}"
    local tmp_dir; tmp_dir=$(mktemp -d)
    local tarball="$tmp_dir/release.tar.gz"
    if ! curl -fsSL "$url" -o "$tarball" 2>/dev/null; then
        rm -rf "$tmp_dir"
        return 1
    fi
    local strip_args=""
    [ "$strip" -gt 0 ] && strip_args="--strip-components=$strip"
    # shellcheck disable=SC2086
    tar -xf "$tarball" -C "$tmp_dir" $strip_args 2>/dev/null || { rm -rf "$tmp_dir"; return 1; }
    local bin_path; bin_path=$(find "$tmp_dir" -type f -name "$bin_name" | head -1)
    if [ -z "$bin_path" ]; then
        rm -rf "$tmp_dir"
        return 1
    fi
    chmod +x "$bin_path"
    if sudo mv "$bin_path" "/usr/local/bin/$bin_name" 2>/dev/null; then
        true
    else
        mkdir -p "${HOME}/.local/bin"
        mv "$bin_path" "${HOME}/.local/bin/$bin_name"
        export PATH="${HOME}/.local/bin:$PATH"
    fi
    rm -rf "$tmp_dir"
    command -v "$bin_name" &>/dev/null
}

# Update package index once before any installs — fresh EC2/VM instances often
# have a stale or uninitialized apt cache that causes all installs to fail.
echo "    Updating package index..."
if [[ "$_PKG_MGR" == "apt" ]]; then
    timeout 120 sudo apt-get update -qq 2>/dev/null || true
elif [[ "$_PKG_MGR" == "dnf" ]]; then
    sudo dnf check-update -q 2>/dev/null; true  # returns 100 when updates available — not an error
elif [[ "$_PKG_MGR" == "yum" ]]; then
    sudo yum check-update -q 2>/dev/null; true
fi

# pip — check on python3.12 first (installed in pre-flight), then fall back to python3
_PIP_BIN=$(genesis_python_bin)
if ! "$_PIP_BIN" -m pip --version &>/dev/null; then
    echo "    pip not found — installing..."
    if [[ "$_PKG_MGR" == "apt" ]]; then
        sudo apt-get install -y -qq python3-pip 2>/dev/null || {
            echo "    ERROR: Could not install python3-pip. Install manually:"
            echo "      sudo apt-get install python3-pip"
            exit 1
        }
        echo "    + python3-pip installed"
    elif [[ "$_PKG_MGR" == "dnf" || "$_PKG_MGR" == "yum" ]]; then
        # On dnf/yum systems pip comes bundled with python3.12 package installed in pre-flight
        # Try explicit install as fallback
        _install_pkg python3-pip python3-pip 2>/dev/null || true
    else
        echo "    ERROR: pip not found and no package manager available."
        exit 1
    fi
fi

# venv module — check ensurepip, not just "import venv" (the venv module ships
# with base Python but ensurepip requires the python3.XX-venv package on apt systems)
_CHECK_PY=$(genesis_python_bin)
_PY_MINOR=$("$_CHECK_PY" -c 'import sys; print(sys.version_info.minor)')
if ! "$_CHECK_PY" -c "import ensurepip" &>/dev/null; then
    echo "    python3.${_PY_MINOR}-venv not found — installing..."
    if [[ "$_PKG_MGR" == "apt" ]]; then
        sudo apt-get install -y -qq "python3.${_PY_MINOR}-venv" 2>/dev/null || {
            echo "    ERROR: Could not install python3.${_PY_MINOR}-venv."
            exit 1
        }
        echo "    + python3.${_PY_MINOR}-venv installed"
    elif [[ "$_PKG_MGR" == "dnf" || "$_PKG_MGR" == "yum" ]]; then
        # On dnf/yum, venv is bundled with the Python package — no separate install needed
        echo "    NOTE: venv module should be bundled with python3.12 on this system"
    else
        echo "    ERROR: python3.${_PY_MINOR}-venv not found. Install manually."
        exit 1
    fi
fi

# curl
if ! command -v curl &>/dev/null; then
    echo "    curl not found — installing..."
    _install_pkg curl || {
        echo "    ERROR: curl required. Install manually."
        exit 1
    }
    echo "    + curl installed"
fi

# jq (safety hook JSON parsing — required for PreToolUse hooks)
if ! command -v jq &>/dev/null; then
    echo "    jq not found — installing..."
    _install_pkg jq || {
        echo "    ERROR: jq required (safety hooks depend on it). Install manually."
        exit 1
    }
    echo "    + jq installed"
fi

# Node.js version check — the floor of the pinned Claude Code release (>= 22,
# see scripts/lib/cc_version.sh) raised to the pinned GitNexus engine range
# (^22.18.0 || >=24.11.0, see scripts/lib/gitnexus_version.sh) so an install does
# not strand GitNexus on a Node its pin refuses.
_node_version_ok() {
    command -v node &>/dev/null || return 1
    local ver; ver=$(node --version 2>/dev/null | sed 's/^v//') || ver=""
    local major="${ver%%.*}" minor="${ver#*.}"; minor="${minor%%.*}"
    [[ "$major" =~ ^[0-9]+$ && "$minor" =~ ^[0-9]+$ ]] || return 1
    { [[ "$major" -eq 22 && "$minor" -ge 18 ]] \
        || [[ "$major" -eq 24 && "$minor" -ge 11 ]] \
        || [[ "$major" -gt 24 ]]; } 2>/dev/null
}

# Install Node.js with full fallback chain: pkg-mgr → NodeSource → nvm
_install_node() {
    # 1. Package manager
    if [[ "$_PKG_MGR" == "apt" ]]; then
        sudo apt-get install -y -qq nodejs npm 2>/dev/null && _node_version_ok && return 0
    elif [[ "$_PKG_MGR" == "dnf" || "$_PKG_MGR" == "yum" ]]; then
        sudo "$_PKG_MGR" install -y nodejs npm 2>/dev/null && _node_version_ok && return 0
    fi
    # 2. NodeSource (official — always ships current LTS)
    echo "    Trying NodeSource (Node.js ${NODE_MAJOR}.x)..."
    if [[ "$_PKG_MGR" == "apt" ]]; then
        if curl -fsSL "https://deb.nodesource.com/setup_${NODE_MAJOR}.x" 2>/dev/null | sudo -E bash - 2>/dev/null; then
            sudo apt-get install -y -qq nodejs 2>/dev/null && _node_version_ok && return 0
        fi
    elif [[ "$_PKG_MGR" == "dnf" || "$_PKG_MGR" == "yum" ]]; then
        if curl -fsSL "https://rpm.nodesource.com/setup_${NODE_MAJOR}.x" 2>/dev/null | sudo bash - 2>/dev/null; then
            sudo "$_PKG_MGR" install -y nodejs 2>/dev/null && _node_version_ok && return 0
        fi
    fi
    # 3. nvm (cross-distro, no sudo required)
    echo "    Trying nvm..."
    local nvm_dir="${HOME}/.nvm"
    if curl -o- "https://raw.githubusercontent.com/nvm-sh/nvm/v0.40.1/install.sh" 2>/dev/null | bash 2>/dev/null; then
        export NVM_DIR="$nvm_dir"
        # shellcheck disable=SC1091
        [ -s "$nvm_dir/nvm.sh" ] && \. "$nvm_dir/nvm.sh"
        if command -v nvm &>/dev/null; then
            nvm install "$NODE_MAJOR" 2>/dev/null && nvm use "$NODE_MAJOR" 2>/dev/null && _node_version_ok && return 0
        fi
    fi
    return 1
}

# Node.js (REQUIRED — Claude Code will not run without it)
NODE_MAJOR="${NODE_MAJOR:-22}"
if _node_version_ok; then
    echo "    . Node.js $(node --version)"
else
    echo "    Node.js not found or too old — installing..."
    if _install_node; then
        echo "    + Node.js installed ($(node --version))"
    else
        echo ""
        echo "    ERROR: Node.js ${NODE_MAJOR}.x install failed by all methods."
        echo "    Claude Code requires Node.js >= 22. Install manually, then re-run:"
        echo "      Ubuntu/Debian: curl -fsSL https://deb.nodesource.com/setup_${NODE_MAJOR}.x | sudo -E bash - && sudo apt-get install -y nodejs"
        echo "      AL2023/RHEL:   curl -fsSL https://rpm.nodesource.com/setup_${NODE_MAJOR}.x | sudo bash - && sudo dnf install -y nodejs"
        echo "      Universal:     curl -o- https://raw.githubusercontent.com/nvm-sh/nvm/v0.40.1/install.sh | bash"
        exit 1
    fi
fi

# sqlite3 CLI (DB dumps in backup.sh, ad-hoc debugging)
# Package name differs: "sqlite3" on apt, "sqlite" on dnf/yum
if ! command -v sqlite3 &>/dev/null; then
    echo "    sqlite3 not found — installing..."
    _install_pkg sqlite3 sqlite 2>/dev/null || \
        echo "    NOTE: sqlite3 CLI unavailable — ad-hoc DB queries will require Python"
fi

# gh (GitHub CLI — recon gatherer, release workflow, onboarding)
GH_VERSION="${GH_VERSION:-2.65.0}"
if ! command -v gh &>/dev/null; then
    echo "    gh not found — installing..."
    if ! _install_pkg gh 2>/dev/null; then
        echo "    Trying gh binary download (v${GH_VERSION})..."
        if ! _install_github_binary "cli/cli" "$GH_VERSION" \
            "https://github.com/cli/cli/releases/download/v{version}/gh_{version}_linux_{arch_alt}.tar.gz" \
            "gh" 2; then
            echo "    NOTE: gh unavailable — GitHub release tracking and repo recon will be limited"
        else
            echo "    + gh installed ($(gh --version | head -1))"
        fi
    else
        echo "    + gh installed ($(gh --version | head -1))"
    fi
fi

# ripgrep (portability checks, code search)
RIPGREP_VERSION="${RIPGREP_VERSION:-14.1.1}"
if ! command -v rg &>/dev/null; then
    echo "    ripgrep not found — installing..."
    if ! _install_pkg ripgrep 2>/dev/null; then
        echo "    Trying ripgrep binary download (v${RIPGREP_VERSION})..."
        if ! _install_github_binary "BurntSushi/ripgrep" "$RIPGREP_VERSION" \
            "https://github.com/BurntSushi/ripgrep/releases/download/{version}/ripgrep-{version}-{arch}-unknown-linux-musl.tar.gz" \
            "rg" 1; then
            echo "    NOTE: ripgrep unavailable — code search will use grep (slower)"
        else
            echo "    + ripgrep installed"
        fi
    fi
fi

# rclone (inbox sync via Dropbox)
if ! command -v rclone &>/dev/null; then
    echo "    rclone not found — installing..."
    if ! _install_pkg rclone 2>/dev/null; then
        echo "    Trying rclone official installer..."
        if curl -sfL https://rclone.org/install.sh 2>/dev/null | sudo bash 2>/dev/null && command -v rclone &>/dev/null; then
            echo "    + rclone installed ($(rclone --version 2>/dev/null | head -1))"
        else
            echo "    NOTE: rclone unavailable — Dropbox inbox sync will not work"
        fi
    else
        echo "    + rclone installed"
    fi
fi

# ffmpeg (video processing skill)
if ! command -v ffmpeg &>/dev/null; then
    echo "    ffmpeg not found — installing..."
    if ! _install_pkg ffmpeg 2>/dev/null; then
        echo "    Trying ffmpeg static build (BtbN)..."
        _ffmpeg_arch="linux64"
        [ "$(uname -m)" = "aarch64" ] && _ffmpeg_arch="linuxarm64"
        _ffmpeg_url="https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-${_ffmpeg_arch}-gpl.tar.xz"
        _ffmpeg_tmp=$(mktemp -d)
        if curl -fsSL "$_ffmpeg_url" -o "$_ffmpeg_tmp/ffmpeg.tar.xz" 2>/dev/null && \
           tar -xf "$_ffmpeg_tmp/ffmpeg.tar.xz" -C "$_ffmpeg_tmp" --strip-components=2 2>/dev/null; then
            _ffmpeg_bin=$(find "$_ffmpeg_tmp" -type f -name "ffmpeg" | head -1)
            if [ -n "$_ffmpeg_bin" ]; then
                chmod +x "$_ffmpeg_bin"
                if sudo mv "$_ffmpeg_bin" /usr/local/bin/ffmpeg 2>/dev/null; then
                    echo "    + ffmpeg installed (static build)"
                else
                    mkdir -p "${HOME}/.local/bin"
                    mv "$_ffmpeg_bin" "${HOME}/.local/bin/ffmpeg"
                    export PATH="${HOME}/.local/bin:$PATH"
                    echo "    + ffmpeg installed (static build, ~/.local/bin)"
                fi
            else
                echo "    NOTE: ffmpeg unavailable — video processing skill will not work"
            fi
        else
            echo "    NOTE: ffmpeg unavailable — video processing skill will not work"
        fi
        rm -rf "$_ffmpeg_tmp"
    else
        echo "    + ffmpeg installed"
    fi
fi

# Utility tools
for tool in unzip htop tmux tree; do
    if ! command -v "$tool" &>/dev/null; then
        echo "    $tool not found — installing..."
        _install_pkg "$tool" 2>/dev/null || \
            echo "    NOTE: $tool unavailable (optional convenience tool)"
    fi
done

# Code intelligence tools (optional — enhance Claude Code sessions)
echo "    Installing code intelligence tools..."

# The kill-switch path resolves through the ONE shared site — an override via
# CODEBASE_MEMORY_MCP_DISABLE_FILE is honoured here the same way the launcher
# and indexer honour it, and an UNRESOLVABLE path refuses rather than falling
# through to an install the machine may have disabled.
_cbm_disable=""
if [ -r "$SCRIPT_DIR/lib/cbm_disable_file.sh" ]; then
    # shellcheck source=lib/cbm_disable_file.sh
    . "$SCRIPT_DIR/lib/cbm_disable_file.sh"
    _cbm_disable="$(genesis_cbm_disable_file 2>/dev/null)" || _cbm_disable=""
fi
# Setup is deliberately manual (configure needs a pinned binary); whether it is
# still owed is reported under "Next steps", after .mcp.json is rendered.

_GITNEXUS_PIN_READY=0
_gitnexus_pin_file="$SCRIPT_DIR/lib/gitnexus_version.sh"
if [ -r "$_gitnexus_pin_file" ]; then
    # shellcheck source=lib/gitnexus_version.sh
    if source "$_gitnexus_pin_file"; then
        if [[ "${GENESIS_GITNEXUS_VERSION:-}" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] \
            && declare -F genesis_gitnexus_node_supported >/dev/null \
            && declare -F genesis_gitnexus_resolve_binary >/dev/null \
            && declare -F genesis_gitnexus_installed_version >/dev/null \
            && declare -F genesis_gitnexus_installed_is_pinned >/dev/null \
            && declare -F genesis_gitnexus_ensure_pin >/dev/null; then
            _GITNEXUS_PIN_READY=1
        fi
    fi
fi
if [ "$_GITNEXUS_PIN_READY" -ne 1 ]; then
    echo "    NOTE: GitNexus pin metadata unavailable — GitNexus skipped (optional)"
elif ! genesis_gitnexus_node_supported; then
    echo "    NOTE: GitNexus ${GENESIS_GITNEXUS_VERSION} requires Node ^22.18.0 or >=24.11.0; found $(node --version 2>/dev/null || echo unavailable) — skipped"
else
    # Exact, shared pin — GitNexus index storage formats can change between
    # releases.  Installing an older binary after a newer rebuild makes the
    # otherwise-healthy index unreadable.  Bump only after index + query E2E.
    if ! genesis_gitnexus_resolve_binary >/dev/null; then
        _gitnexus_action="installed"
    else
        _gitnexus_action="aligned"
    fi
    if genesis_gitnexus_ensure_pin; then
        echo "    + GitNexus ${_gitnexus_action} ($(genesis_gitnexus_installed_version 2>/dev/null))"
    else
        _gitnexus_rc=$?
        if [ "$_gitnexus_rc" -eq 2 ]; then
            echo "    NOTE: newer GitNexus $(genesis_gitnexus_installed_version 2>/dev/null || echo unknown) left installed; refusing automatic downgrade to ${GENESIS_GITNEXUS_VERSION}"
        elif [ "$_gitnexus_rc" -eq 3 ]; then
            echo "    NOTE: unrecognized GitNexus version output left installed; refusing unsafe replacement with ${GENESIS_GITNEXUS_VERSION}"
        else
            echo "    NOTE: GitNexus pin enforcement failed (wanted ${GENESIS_GITNEXUS_VERSION})"
        fi
    fi
    if genesis_gitnexus_resolve_binary >/dev/null && ! genesis_gitnexus_installed_is_pinned; then
        echo "    NOTE: stale GitNexus $(genesis_gitnexus_installed_version 2>/dev/null || echo unknown) remains on disk but will not be registered or indexed"
    fi
fi

if ! command -v uv &>/dev/null; then
    curl -LsSf "https://astral.sh/uv/$GENESIS_UV_VERSION/install.sh" 2>/dev/null | sh 2>/dev/null || true
    export PATH="$HOME/.local/bin:$PATH"
fi
# shellcheck source=lib/serena_install.sh
. "$SCRIPT_DIR/lib/serena_install.sh"
if command -v uv &>/dev/null; then
    _install_serena
fi

# Python venv — prefer python3.12 for venv creation
PYTHON_BIN=$(genesis_python_bin)
"$PYTHON_BIN" -I -S "$SCRIPT_DIR/lib/harness_align.py" \
    || setup_warn "Optional harness alignment incomplete. An update will retry."
if [ ! -d "$VENV_PATH" ] || [ ! -x "$VENV_PATH/bin/python" ] || [ ! -x "$VENV_PATH/bin/pip" ]; then
    # Remove broken venv before recreating
    if [ -d "$VENV_PATH" ]; then
        echo "    Existing venv is broken (missing python or pip) — recreating..."
        rm -rf "$VENV_PATH"
    fi
    echo "    Creating venv at $VENV_PATH (using $PYTHON_BIN)..."
    "$PYTHON_BIN" -m venv "$VENV_PATH"
    echo "    + venv created"
    # Verify venv Python is 3.12-3.14 (defense-in-depth — pre-flight should catch this)
    _venv_pyver=$("$VENV_PATH/bin/python" --version 2>&1 | grep -oP '\d+\.\d+' || echo "0.0")
    if ! "$VENV_PATH/bin/python" -c "import sys; sys.exit(0 if (3, 12) <= sys.version_info[:2] < (3, 15) else 1)" 2>/dev/null; then
        echo "    WARNING: venv Python is $_venv_pyver but Genesis requires 3.12-3.14"
        echo "    Install Python 3.12 and re-run this script."
        setup_warn "venv Python is $_venv_pyver but Genesis requires 3.12-3.14"
    fi
fi

# secrets.env
if [ ! -f "$SECRETS_FILE" ]; then
    if [ -f "$REPO_DIR/secrets.env.example" ]; then
        mkdir -p -m 0700 "$(dirname "$SECRETS_FILE")"
        cp "$REPO_DIR/secrets.env.example" "$SECRETS_FILE"
        chmod 600 "$SECRETS_FILE"
        echo "    + Created secrets.env from template"
    fi
fi

# Identity seed files (runtime-generated, gitignored) — mirror bootstrap.sh so
# install.sh-only setups don't triage/act with empty calibration until first regen.
for f in TRIAGE_CALIBRATION.md USER_KNOWLEDGE.md USER.md; do
    if [ ! -f "$REPO_DIR/src/genesis/identity/$f" ] && [ -f "$REPO_DIR/src/genesis/identity/$f.example" ]; then
        cp "$REPO_DIR/src/genesis/identity/$f.example" "$REPO_DIR/src/genesis/identity/$f"
        echo "    + Seeded $f from template"
    fi
done

echo ""


# ══════════════════════════════════════════════════════════════
#  Step 1 — Git hooks
# ══════════════════════════════════════════════════════════════
echo "  [1/$TOTAL_STEPS] Installing git hooks..."

HOOKS_SRC="$REPO_DIR/scripts/hooks"
# Handle both regular repos (.git/hooks) and worktrees (.git is a file)
GIT_COMMON_DIR=$(cd "$REPO_DIR" && _gcd=$(git rev-parse --git-common-dir 2>/dev/null) && cd "$_gcd" && pwd || echo "")
if [ -n "$GIT_COMMON_DIR" ] && [ -d "$GIT_COMMON_DIR/hooks" ]; then
    HOOKS_DST="$GIT_COMMON_DIR/hooks"
elif [ -d "$REPO_DIR/.git/hooks" ]; then
    HOOKS_DST="$REPO_DIR/.git/hooks"
else
    echo "    WARNING: .git/hooks not found (not a git repo?) — skipping"
    HOOKS_DST=""
fi

if [ -n "$HOOKS_DST" ]; then
    for hook in pre-commit pre-push pre-merge-commit; do
        if [ -f "$HOOKS_SRC/$hook" ]; then
            cp "$HOOKS_SRC/$hook" "$HOOKS_DST/$hook"
            chmod +x "$HOOKS_DST/$hook"
            echo "    + $hook installed"
        else
            echo "    - $hook source not found (skipping)"
        fi
    done
fi


# ══════════════════════════════════════════════════════════════
#  Step 2 — Directories
# ══════════════════════════════════════════════════════════════
echo "  [2/$TOTAL_STEPS] Creating directories..."

for dir in data logs; do
    if [ ! -d "$REPO_DIR/$dir" ]; then
        mkdir -p "$REPO_DIR/$dir"
        echo "    + $dir/ created"
    else
        echo "    . $dir/ exists"
    fi
done

mkdir -p ~/.genesis 2>/dev/null || true

# ── CC temp directory ────────────────────────────────────────
CC_TMP_DIR="$HOME/.genesis/cc-tmp"
mkdir -p "$CC_TMP_DIR"
chmod 700 "$CC_TMP_DIR"

# Watchgod config. The watchgod (scripts/tmp_watchgod.sh) guards whole
# filesystems and measures cc-tmp's real capacity itself — statvfs plus the
# btrfs quota on the volume — so the only thing it needs from here is where
# cc-tmp lives. The v1 keys this block used to write (a 500 MB budget, a
# "sacred ground", a hand-propagated volume capacity) are gone with the budget
# they served. Install-local overrides — observe mode, thresholds, extra
# watched paths — belong in watchgod.local.conf, which nothing regenerates.
mkdir -p "$HOME/.genesis/config"
cat > "$HOME/.genesis/config/watchgod.conf" <<WEOF
CC_TMP_DIR=$CC_TMP_DIR
WEOF
echo "    + CC temp: ${CC_TMP_DIR}"

# Auto-cd to genesis on login so Claude Code finds the project (slash
# commands, hooks, .claude/settings.json all depend on cwd = project root)
# Guard on the comment, not on the path: the written line now carries the ACTUAL
# repo directory, so a path-based guard would append a duplicate on every re-run
# of an install that lives anywhere but ~/genesis. The comment is also what
# existing installs already have, so this stays idempotent for them.
if ! grep -q '# Auto-cd to Genesis project on login' "$HOME/.bashrc" 2>/dev/null; then
    echo '' >> "$HOME/.bashrc"
    echo '# Auto-cd to Genesis project on login' >> "$HOME/.bashrc"
    # $REPO_DIR, not a hardcoded ~/genesis: the installer already knows where it
    # was cloned, and a clone anywhere else got a login hook pointing at a
    # directory that does not exist.
    #
    # printf %q, not fixed single quotes: a path containing an apostrophe would
    # END the quoted string early, and the line would silently target a DIFFERENT
    # directory (or fail to parse) with nothing to indicate it. %q produces a
    # form the shell re-reads as exactly this path, whatever is in it.
    echo "[ -d $(printf '%q' "$REPO_DIR") ] && cd $(printf '%q' "$REPO_DIR")" >> "$HOME/.bashrc"
    echo "    + Auto-cd to $REPO_DIR on login"
fi

# Enable Genesis CC hooks on first launch. Without this flag,
# SessionStart hook exits immediately → no identity injection,
# no onboarding detection. The /genesis slash command toggles it.
touch "$HOME/.genesis/cc_context_enabled"
echo "    + Genesis CC hooks enabled"


# ══════════════════════════════════════════════════════════════
#  Step 3 — Secrets configuration
# ══════════════════════════════════════════════════════════════
echo "  [3/$TOTAL_STEPS] Checking secrets configuration..."

if [ -f "$SECRETS_FILE" ]; then
    echo "    . secrets.env found at $SECRETS_FILE"
    perms=$(stat -c %a "$SECRETS_FILE" 2>/dev/null || stat -f %Lp "$SECRETS_FILE" 2>/dev/null || echo "unknown")
    if [ "$perms" != "600" ] && [ "$perms" != "unknown" ]; then
        echo "    WARNING: secrets.env permissions are $perms (should be 600)"
        echo "    Fix with: chmod 600 $SECRETS_FILE"
    fi
else
    echo "    ! secrets.env not found at $SECRETS_FILE"
    echo "    Create from template:"
    echo "      cp $REPO_DIR/secrets.env.example $SECRETS_FILE"
    echo "      chmod 600 $SECRETS_FILE"
fi


# Steps 4-5 removed (Agent Zero plugins and run_ui.py patching no longer needed)


# ══════════════════════════════════════════════════════════════
#  Step 6 — Install Genesis package
# ══════════════════════════════════════════════════════════════
echo "  [6/$TOTAL_STEPS] Installing Genesis package..."

_genesis_installed=0  # the browser stack step (step 11) needs Genesis importable
# Shared package guards and timer readiness checks (also used by bootstrap).
# shellcheck source=lib/venv_setup.sh
. "$SCRIPT_DIR/lib/venv_setup.sh"
if [ -d "$VENV_PATH" ]; then
    # The graph engine's hash-pinned wheel, BEFORE the editable install:
    # pyproject.toml declares the same falkordblite pin, and installed first it is
    # what the editable install finds satisfied, rather than a copy fetched on
    # TLS alone. Never fatal (rc 0 by contract), but a refused wheel skips the
    # editable install below; the resolved engine paths it exports feed the unit
    # render in step 7. bootstrap.sh runs the same call.
    if [[ -f "$SCRIPT_DIR/lib/falkordb_install.sh" ]]; then
        # shellcheck source=lib/falkordb_install.sh
        source "$SCRIPT_DIR/lib/falkordb_install.sh"
        # Not piped: a pipeline would run it in a subshell and drop its exports.
        falkordb_provision "$VENV_PATH"
    fi
    _ei_rc=0
    if [ "${FALKORDB_PIP_REFUSED:-}" = "1" ]; then
        # The hash-pinned wheel was refused: the editable install would fetch the
        # same mandatory wheel with no hash check, so it does not run.
        _ei_rc=3
    else
        editable_install_guarded "$REPO_DIR" "$VENV_PATH" || _ei_rc=$?
    fi
    case $_ei_rc in
        0)
            echo "    + Genesis installed in editable mode"
            _genesis_installed=1
            install_transcript_analytics_extra "$REPO_DIR" "$VENV_PATH" \
                || setup_warn "optional transcript analytics packages could not be installed"
            # The browser packages, after the core and never fatal (see
            # install_browser_extra); their engine and Chromium download in step 11.
            if install_browser_extra "$REPO_DIR" "$VENV_PATH" | sed 's/^/    /'; then
                echo "    + browser packages installed"
            else
                setup_warn "browser packages incomplete (see above; re-run scripts/bootstrap.sh)"
            fi
            # The test and payments extras, the same way (see install_runtime_extras).
            if install_runtime_extras "$REPO_DIR" "$VENV_PATH" | sed 's/^/    /'; then
                echo "    + test and payments packages installed"
            else
                setup_warn "test/payments packages incomplete (see above; re-run scripts/bootstrap.sh)"
            fi
            ;;
        1)
            # Blocked (worktree) — guard already printed the reason; the
            # install continues, matching the previous inline behavior.
            ;;
        3)
            echo "    FAIL  the graph engine's hash-pinned wheel did not install (see above);"
            echo "          Genesis was not installed, so nothing fetched it unverified."
            setup_warn "Genesis not installed: the graph engine's hash-pinned wheel did not install (re-run scripts/install.sh)"
            ;;
        *)
            echo "    FAIL  pip install completed but Genesis is not importable."
            echo "    Re-run with verbose output: $VENV_PATH/bin/pip install -e $REPO_DIR --verbose"
            setup_warn "Genesis is not importable after the editable install step"
            ;;
    esac
else
    echo "    WARNING: venv not found at $VENV_PATH — skipping pip install"
fi


# ══════════════════════════════════════════════════════════════
#  Step 7 — Generate systemd service files from templates
# ══════════════════════════════════════════════════════════════
# Install Claude Code BEFORE generating the systemd units (next step) so the
# unit PATH can be resolved from claude's real install location via `command
# -v` instead of guessing where npm will place it. cc_ensure_local is
# idempotent; Step 12 re-runs it (a no-op here) and finalizes wrapper/settings.
_cc_env="$SCRIPT_DIR/lib/cc_version.sh"
if [ -f "$_cc_env" ]; then
    # shellcheck source=/dev/null
    source "$_cc_env"
    echo "  Installing Claude Code (v${CC_VERSION}) before service generation..."
    unset CC_SUPPRESSION_STATE
    if ! cc_ensure_local; then
        echo "    (will finalize at step 12; manual: npm install -g @anthropic-ai/claude-code@${CC_VERSION})"
        setup_warn "Claude Code could not be installed/aligned before service generation"
    fi
    # cc_ensure_local's return code carries only the VERSION outcome; suppression
    # travels on CC_SUPPRESSION_STATE and used to be dropped here entirely. A
    # warning suffices at this step — step 12 makes the authoritative call and
    # sets SETUP_WARNINGS if it still cannot verify.
    # The shared predicate (scripts/lib/cc_version.sh), never a local list.
    if ! cc_suppression_verified; then
        echo "    WARNING: CC auto-updater suppression not verified yet" \
             "(${CC_SUPPRESSION_STATE:-unverified}) — step 12 will retry"
    fi
fi

echo "  [7/$TOTAL_STEPS] Generating systemd service files from templates..."

SYSTEMD_USER_DIR="$HOME/.config/systemd/user"
mkdir -p "$SYSTEMD_USER_DIR"
SYSTEMD_TEMPLATE_DIR="$REPO_DIR/scripts/systemd"
SERVICES_GENERATED=0

if [ -d "$SYSTEMD_TEMPLATE_DIR" ]; then
    # Detect the Claude Code binary directory for systemd PATH injection.
    # CC is installed above (before this step), so `command -v` resolves its
    # real location (nvm bin, ~/.npm-global, or a system prefix) — no guessing.
    # The fallback applies only if that install failed, in which case services
    # can't spawn CC regardless; a later bootstrap.sh re-renders the units with
    # the correct path once CC is present.
    _cc_path="$(command -v claude 2>/dev/null || true)"
    # The npm prefix is needed in BOTH branches: it is the bin dir that actually
    # receives `npm install -g` (gitnexus, and claude itself when cc_ensure_local
    # installs it). When _install_node fell back to nvm, that prefix is the nvm
    # bin — while a pinned claude already on PATH (e.g. /usr/local/bin) answers
    # `command -v` first, and rendering only claude's dir leaves GitNexus
    # invisible to the units forever. (guarded so a missing npm can't abort
    # under set -e)
    _cc_prefix="$(npm config get prefix 2>/dev/null || true)"
    [ -n "$_cc_prefix" ] || _cc_prefix="/usr/local"
    [ "$_cc_prefix" = "/usr" ] && _cc_prefix="/usr/local"
    if [ -n "$_cc_path" ]; then
        CC_BIN_DIR="$(dirname "$_cc_path")"
    else
        CC_BIN_DIR="$_cc_prefix/bin"
    fi
    if [ "$_cc_prefix/bin" != "$CC_BIN_DIR" ]; then
        CC_BIN_DIR="$CC_BIN_DIR:$_cc_prefix/bin"
    fi

    # genesis-falkordb.service.template carries four placeholders beyond the
    # shared ones: __REDIS_SERVER__, __REDIS_CLI__, __FALKORDB_MODULE__ and
    # __FALKORDB_DIGESTS__, the engine-copy paths falkordb_provision placed in
    # step 6. NOT re-sourced here:
    # sourcing the lib resets those results. When step 6 never provisioned (no
    # venv, or the lib is absent) the unit is not rendered at all.
    if ! declare -F falkordb_unit_keep_existing >/dev/null; then
        falkordb_unit_keep_existing() { FALKORDB_KEEP_REASON="unverified"; return 0; }
        _falkordb_redis_server_bin() { :; }
        _falkordb_redis_cli_bin() { :; }
        _falkordb_module_path() { :; }
        _falkordb_digests_path() { :; }
    fi

    for template in "$SYSTEMD_TEMPLATE_DIR"/*.service.template "$SYSTEMD_TEMPLATE_DIR"/*.timer.template "$SYSTEMD_TEMPLATE_DIR"/*.slice.template; do
        [ -f "$template" ] || continue
        svc_name=$(basename "$template" .template)

        target="$SYSTEMD_USER_DIR/$svc_name"
        # Keep links (including masks) through the ordinary policy below, without
        # writing through them. Other nonregular Codebase destinations refuse.
        case "$svc_name" in
            genesis-cbm-query.service | genesis-cbm-query-clients.slice)
                if [[ ! -L "$target" && -e "$target" && ! -f "$target" ]]; then
                    echo "    ERROR: refusing nonregular managed Codebase unit: $target" >&2
                    exit 1
                fi ;;
        esac
        # Any existing path counts, not only a regular file: a masked unit is a
        # symlink to /dev/null, and replacing it would unmask it (the timer loop
        # below then enables it). Bootstrap keeps such a unit the same way.
        if [ -L "$target" ] || { [ -e "$target" ] && [ ! -f "$target" ]; }; then
            echo "    . $svc_name is a symlink or not a regular file (masked?) — kept"
        elif [ -f "$target" ]; then
            echo "    . $svc_name already exists (not overwriting)"
        elif [ "$svc_name" = "genesis-falkordb.service" ] \
            && falkordb_unit_keep_existing "$target"; then
            # No unit exists here, so the only keep reason is an engine step 6
            # did not verify: there are no engine paths to render with.
            echo "    . $svc_name not rendered (graph engine not verified)"
        else
            # __AZ_ROOT__ (agent-zero.service.template's WorkingDirectory) was
            # absent from this list, so that unit shipped with a literal
            # placeholder where an absolute path belongs — systemd rejects it, and
            # nothing noticed because install.sh never enables agent-zero. Default
            # matches scripts/vendor_assets.sh's own AZ_ROOT default.
            #
            # EVERY value is escaped for use as a sed REPLACEMENT, not just the
            # operator-configurable one. An unescaped `&` means "the whole
            # matched text" to sed, so a repo at /tmp/R&D would render
            # `ExecStart=/tmp/R__REPO_DIR__D/scripts/...`; a `|` is the delimiter
            # here and makes sed reject the expression outright, aborting the
            # install under `set -e`.
            #
            # An earlier revision escaped only AZ_ROOT, reasoning that "the other
            # four are installer-derived paths, not user input". That is wrong for
            # REPO_DIR, which is simply wherever the operator chose to clone — and
            # this same PR had already demonstrated a shell injection through that
            # exact value in the generated `genesis` wrapper. HOME, VENV_PATH and
            # CC_BIN_DIR all derive from paths chosen outside this script too.
            # Escaping the lot costs four lines and removes the judgement call.
            #
            # Replacement is `\\&` in the sed script: `\\` is a literal backslash
            # and `&` the matched char, so each metacharacter gets exactly ONE
            # backslash. `\\\\&` would emit TWO, leaving `&` still meaning "the
            # whole match" — verified by hand, since it looks correct and is not.
            _sed_repl_esc() { printf '%s' "$1" | sed -e 's/[\\&|]/\\&/g'; }
            _systemd_exec_esc() { printf '%s' "$1" | sed -e 's/[\\"]/\\&/g' -e 's/%/%%/g'; }
            _home_exec_esc=$(_sed_repl_esc "$(_systemd_exec_esc "$HOME")")
            _repo_exec_esc=$(_sed_repl_esc "$(_systemd_exec_esc "$REPO_DIR")")
            _venv_exec_esc=$(_sed_repl_esc "$(_systemd_exec_esc "$VENV_PATH")")
            _ccbin_exec_esc=$(_sed_repl_esc "$(_systemd_exec_esc "$CC_BIN_DIR")")
            _home_esc=$(_sed_repl_esc "$HOME")
            _venv_esc=$(_sed_repl_esc "$VENV_PATH")
            _repo_esc=$(_sed_repl_esc "$REPO_DIR")
            _ccbin_esc=$(_sed_repl_esc "$CC_BIN_DIR")
            _az_root_esc=$(_sed_repl_esc "${AZ_ROOT:-$HOME/agent-zero}")
            _redis_bin_esc=$(_sed_repl_esc "$(_falkordb_redis_server_bin 2>/dev/null || true)")
            _redis_cli_esc=$(_sed_repl_esc "$(_falkordb_redis_cli_bin 2>/dev/null || true)")
            _falkordb_mod_esc=$(_sed_repl_esc "$(_falkordb_module_path 2>/dev/null || true)")
            _falkordb_digests_esc=$(_sed_repl_esc "$(_falkordb_digests_path 2>/dev/null || true)")
            # Resolved again here, not reused from $SECRETS_FILE above, so a step that
            # moved the file earlier in this run renders the unit to where it now is.
            # `%` doubled: systemd expands specifiers in EnvironmentFile=, so a bare `%`
            # would make the unit load a different file than the resolver picked.
            # Its own assignment, so set -e stops the render if it fails (inside the
            # escape below the failure would be masked and render `EnvironmentFile=-`).
            # SECRETS_PATH is not followed here: the unit gets the resolver's own file. A
            # shell value never reaches the server, and a user-manager value cannot be
            # rendered faithfully (systemd shell-quotes it, and a relative path is not a
            # valid EnvironmentFile), so either one is named in a warning instead.
            _secrets_file=$(SECRETS_PATH= genesis_secrets_path "$REPO_DIR")
            if [[ -n "$(printenv SECRETS_PATH || true)" ]] || { systemctl --user show-environment 2>/dev/null || true; } | grep '^SECRETS_PATH=' >/dev/null; then
                echo "  WARNING: SECRETS_PATH is set, but the units load $_secrets_file; the server may load another file" >&2
            fi
            if [[ -z "$_secrets_file" ]]; then
                echo "ERROR: could not resolve the secrets file for the unit render" >&2
                exit 1
            fi
            _secrets_file_esc=$(_sed_repl_esc "$(printf '%s' "$_secrets_file" | sed -e 's/%/%%/g')")
            sed -e "s|__HOME__|$_home_esc|g" \
                -e "s|__HOME_EXEC__|$_home_exec_esc|g" \
                -e "s|__REPO_EXEC__|$_repo_exec_esc|g" \
                -e "s|__VENV_EXEC__|$_venv_exec_esc|g" \
                -e "s|__CC_BIN_EXEC__|$_ccbin_exec_esc|g" \
                -e "s|__VENV__|$_venv_esc|g" \
                -e "s|__REPO_DIR__|$_repo_esc|g" \
                -e "s|__CC_BIN_DIR__|$_ccbin_esc|g" \
                -e "s|__AZ_ROOT__|$_az_root_esc|g" \
                -e "s|__REDIS_SERVER__|$_redis_bin_esc|g" \
                -e "s|__REDIS_CLI__|$_redis_cli_esc|g" \
                -e "s|__FALKORDB_MODULE__|$_falkordb_mod_esc|g" \
                -e "s|__FALKORDB_DIGESTS__|$_falkordb_digests_esc|g" \
                -e "s|__SECRETS_FILE__|$_secrets_file_esc|g" \
                "$template" > "$target.render"
            # Stamped like every bootstrap render (scripts/lib/managed_units.py),
            # so a hand edit is recognised from the first update on. Unstamped,
            # the unit would be matched against its template with each
            # __TOKEN__ as a wildcard, and an edit confined to a token's value
            # would be overwritten silently.
            if ! python3 -I -S "$SCRIPT_DIR/lib/managed_units.py" stamp \
                    < "$target.render" > "$target.tmp"; then
                rm -f "$target.render" "$target.tmp"
                echo "    ! $svc_name: could not stamp the rendered unit"
                exit 1
            fi
            rm -f "$target.render"
            mv -f "$target.tmp" "$target"
            echo "    + $svc_name generated"
            SERVICES_GENERATED=1
        fi
    done
else
    echo "    WARNING: Template directory $SYSTEMD_TEMPLATE_DIR not found — skipping"
fi

if [ "$SERVICES_GENERATED" = "1" ]; then
    systemctl --user daemon-reload 2>/dev/null || true
    echo "    + systemd daemon reloaded"
fi


# Step 8 removed (AZ secrets symlink no longer needed)


# ══════════════════════════════════════════════════════════════
#  Step 9 — Claude Code hooks
# ══════════════════════════════════════════════════════════════
echo "  [9/$TOTAL_STEPS] Setting up Claude Code hooks..."

VENV_PYTHON="$VENV_PATH/bin/python"

# .claude/settings.json ships tracked in the repo — hooks are pre-configured on
# every clone, so there is no template to render here. (VENV_PYTHON stays defined:
# the .mcp.json render below runs under it.)

# .mcp.json — MCP server configuration for Claude Code. Rendered by the same code
# bootstrap.sh runs (scripts/setup_claude_config.py), never by a text
# substitution here: the interactive render leaves out servers only a dispatch
# profile uses (INTERACTIVE_EXCLUDED_SERVERS there), which a sed cannot do.
MCP_TEMPLATE="$REPO_DIR/config/mcp.json.template"
MCP_TARGET="$REPO_DIR/.mcp.json"
if [ -f "$MCP_TEMPLATE" ]; then
    if [ -f "$MCP_TARGET" ]; then
        echo "    . .mcp.json already exists (not overwriting)"
    elif "$VENV_PYTHON" "$REPO_DIR/scripts/setup_claude_config.py" --mcp-only \
            --genesis-root "$REPO_DIR" >/dev/null && [ -f "$MCP_TARGET" ]; then
        echo "    + MCP server config generated (.mcp.json)"
    else
        echo "    - .mcp.json render failed (run scripts/bootstrap.sh to render it)"
    fi
else
    echo "    - MCP template not found (skipping)"
fi

# Register code intelligence tools as MCP servers
if command -v claude &>/dev/null; then
    # Shared with bootstrap.sh: registers AND drift-heals user-scope entries
    # (a re-run installer must re-point a stale registration, not skip it).
    # shellcheck source=lib/mcp_register.sh
    . "$SCRIPT_DIR/lib/mcp_register.sh"
    [ -x "$REPO_DIR/.claude/mcp/run-gitnexus" ] && \
        _register_mcp "gitnexus" "user" "$REPO_DIR/.claude/mcp/run-gitnexus" "mcp"
    # Register managed setup on every install; registration never activates CBM.
    _register_mcp "codebase-memory-mcp" "user" "$REPO_DIR/.claude/mcp/run-codebase-memory"
    _serena_registration_available && \
        _register_serena "$REPO_DIR"
    # grep-app (grep.app) — literal/regex code search over ~1M public GitHub
    # repos. Registered under a Genesis-owned name, not the generic `grep`, so
    # an operator's own grep server is never touched.
    # No API key and no local binary, so nothing to gate on `command -v`: it is
    # a remote endpoint. User scope so worktree sessions get it too.
    _register_mcp_http "grep-app" "user" "$GENESIS_GREP_MCP_URL"
fi

# Queue initial code intelligence indexing — write an index-request marker for
# the idle-gated runner (genesis-code-intel.timer) instead of spawning an
# indexer inline. A fire-and-forget full-mode index at setup helped storm the
# container (D-state I/O); a guardrail test bans raw spawns. The runner does the
# first (full, no recorded full success) rebuild at its first idle window, under watchdog.
CI_LOG="$HOME/.genesis/code-intelligence-setup.log"
mkdir -p "$(dirname "$CI_LOG")"
if [ -f "$REPO_DIR/scripts/lib/index_marker.py" ]; then
    if python3 "$REPO_DIR/scripts/lib/index_marker.py" write \
        --repo "$REPO_DIR" --tools both --mode fast >> "$CI_LOG" 2>&1; then
        echo "    + code intelligence: initial index queued (idle-gated runner)"
    else
        echo "    WARNING: could not queue initial code intelligence index (see $CI_LOG)"
        setup_warn "initial code intelligence index could not be queued (see $CI_LOG)"
    fi
fi


# ══════════════════════════════════════════════════════════════
#  Step 10 — Infrastructure services (Qdrant + Ollama)
# ══════════════════════════════════════════════════════════════
echo "  [10/$TOTAL_STEPS] Checking infrastructure..."

# Qdrant (required)
QDRANT_URL="${QDRANT_URL:-http://localhost:6333}"
QDRANT_VERSION="${QDRANT_VERSION:-1.14.0}"
# Bounded probes (--connect-timeout/--max-time, matching the readiness check
# below) so a socket that accepts the connection but never answers can't hang
# the installer here, before the readiness loop even runs.
if curl -sf --connect-timeout 2 --max-time 5 "$QDRANT_URL/collections" >/dev/null 2>&1; then
    qdrant_ver=$(curl -sf --connect-timeout 2 --max-time 5 "$QDRANT_URL" 2>/dev/null | python3 -c "import sys,json; print(json.load(sys.stdin).get('version','unknown'))" 2>/dev/null || echo "unknown")
    if [ "$qdrant_ver" = "unknown" ]; then
        echo "    WARNING: Port 6333 responds but doesn't look like Qdrant"
        echo "    Another service may be using this port."
        setup_warn "port 6333 responds but does not look like Qdrant (another service?)"
    else
        echo "    . Qdrant reachable at $QDRANT_URL (v${qdrant_ver})"
    fi
elif command -v qdrant &>/dev/null; then
    echo "    . Qdrant binary found but not running"
    setup_warn "Qdrant binary is present but not running"
else
    echo "    Qdrant not found — attempting install (v${QDRANT_VERSION})..."
    _qdrant_installed=0
    _qdrant_arch="x86_64"
    [ "$(uname -m)" = "aarch64" ] && _qdrant_arch="aarch64"
    _qdrant_url="https://github.com/qdrant/qdrant/releases/download/v${QDRANT_VERSION}/qdrant-${_qdrant_arch}-unknown-linux-musl.tar.gz"
    if curl -sfL "$_qdrant_url" -o /tmp/qdrant.tar.gz 2>/dev/null; then
        tar xzf /tmp/qdrant.tar.gz -C /tmp/ 2>/dev/null
        if [ -f /tmp/qdrant ]; then
            if sudo mv /tmp/qdrant /usr/local/bin/qdrant 2>/dev/null; then
                echo "    + Qdrant ${QDRANT_VERSION} installed to /usr/local/bin/"
            else
                mkdir -p "$HOME/.local/bin"
                mv /tmp/qdrant "$HOME/.local/bin/qdrant"
                export PATH="$HOME/.local/bin:$PATH"
                echo "    + Qdrant ${QDRANT_VERSION} installed to ~/.local/bin/"
            fi
            _qdrant_installed=1
            rm -f /tmp/qdrant.tar.gz
            # Create data dir and config
            mkdir -p "$HOME/.qdrant/storage"
            if [ ! -f "$HOME/.qdrant/config.yaml" ]; then
                cat > "$HOME/.qdrant/config.yaml" <<QDCONF
storage:
  storage_path: $HOME/.qdrant/storage
# WARN drops the per-request actix access-log INFO lines (the dashboard polls
# a dozen endpoints every few seconds); WARN+ still surfaces real problems.
log_level: WARN
service:
  # Bind to localhost only for security (prevents external access).
  # To allow remote access, change to 0.0.0.0 and add authentication.
  host: 127.0.0.1
  http_port: 6333
  grpc_port: 6334
QDCONF
            fi
        else
            echo "    WARNING: Qdrant download succeeded but binary not found in archive"
        fi
    else
        echo "    WARNING: Could not download Qdrant from $_qdrant_url"
    fi
    # Only a FAILED install warns. This used to warn unconditionally at the end
    # of the branch, so a perfectly successful install printed "+ Qdrant
    # installed" and then "Genesis REQUIRES Qdrant" — advice contradicting the
    # line above it — and left SETUP_WARNINGS set. Invisible on every developer
    # box, because a box that already has Qdrant takes the first branch and never
    # reaches here; only a genuinely fresh machine does, which is why 12 weeks of
    # installer changes went by without anyone seeing it. Found by the first run
    # of the fresh-install CI check this PR adds.
    if [ "$_qdrant_installed" != "1" ]; then
        echo "    Genesis REQUIRES Qdrant for vector storage."
        setup_warn "Qdrant install failed — Genesis requires it for vector storage"
    fi
fi

# Ollama (optional)
OLLAMA_URL="${OLLAMA_URL:-http://localhost:11434}"
GENESIS_ENABLE_OLLAMA="${GENESIS_ENABLE_OLLAMA:-false}"
OLLAMA_EMBEDDING_MODEL="${OLLAMA_EMBEDDING_MODEL:-qwen3-embedding:0.6b-fp16}"
if [ "$GENESIS_ENABLE_OLLAMA" = "false" ] || [ "$GENESIS_ENABLE_OLLAMA" = "0" ]; then
    echo "    . Ollama disabled (cloud providers are the default)"
elif curl -sf "$OLLAMA_URL/api/tags" >/dev/null 2>&1; then
    echo "    . Ollama reachable at $OLLAMA_URL"
    echo "    Pulling embedding model: $OLLAMA_EMBEDDING_MODEL"
    ollama pull "$OLLAMA_EMBEDDING_MODEL" 2>/dev/null && \
        echo "    + $OLLAMA_EMBEDDING_MODEL ready" || \
        echo "    WARNING: Failed to pull $OLLAMA_EMBEDDING_MODEL"
else
    echo "    . Ollama not reachable (optional — cloud providers work without it)"
fi


# ══════════════════════════════════════════════════════════════
#  Step 11 — Systemd services + hardening
# ══════════════════════════════════════════════════════════════
echo "  [11/$TOTAL_STEPS] Setting up systemd services..."

# SYSTEMD_USER_DIR already created by Step 7 (template generation)

# Qdrant user service — skip if a system-level service already exists and runs.
# Qdrant stays inline (not template) because ExecStart depends on the
# dynamically-detected $QDRANT_BIN path from Step 10.
QDRANT_BIN=$(command -v qdrant 2>/dev/null || echo "")
_sys_qdrant_active=$(sudo -n systemctl is-active qdrant 2>/dev/null || echo "inactive")
if [ "$_sys_qdrant_active" = "active" ]; then
    echo "    . Qdrant system service already running — skipping user service"
elif [ -n "$QDRANT_BIN" ] && [ ! -f "$SYSTEMD_USER_DIR/qdrant.service" ]; then
    cat > "$SYSTEMD_USER_DIR/qdrant.service" <<QDSERVICE
[Unit]
Description=Qdrant Vector Database
After=network.target
StartLimitBurst=4
StartLimitIntervalSec=120

[Service]
Type=simple
ExecStart="$QDRANT_BIN" "--config-path" "$HOME/.qdrant/config.yaml"
Restart=on-failure
RestartSec=5
# 25% of container RAM (scales with the box); live qdrant RSS is ~0.3G.
MemoryMax=25%
LimitNOFILE=65536
# 100, not -500: a systemd USER manager cannot apply a negative oom_score_adj
# (lowering below the inherited oom_score_adj_min of 0 needs CAP_SYS_RESOURCE),
# and the write fails SILENTLY — the value reads back correct from
# \`systemctl show\` while the kernel ignores it. Qdrant is a HARD dependency of
# genesis-server, so a kill order that does not match what every configuration
# surface claims is worth getting right. 100 matches genesis-server: both are
# core, both restartable, both below unset units (systemd's 200) and above the
# CC session (0). See genesis-server.service.template for the full note.
OOMScoreAdjust=100
StandardOutput=journal
StandardError=journal
NoNewPrivileges=yes
ProtectSystem=strict
ReadWritePaths=%h

[Install]
WantedBy=default.target
QDSERVICE
    echo "    + qdrant.service created"
elif [ -f "$SYSTEMD_USER_DIR/qdrant.service" ]; then
    # Migrate the exact legacy defaults in place (MemoryMax 4G -> 25%, and the
    # dead OOMScoreAdjust=-500 -> 100 — see lib/qdrant_unit.sh). Qdrant is NOT
    # a template, so bootstrap.sh's template-sync cannot heal it the way it
    # heals genesis-server and agent-zero; the lib is shared with that loop so
    # the normal update path (update.sh -> bootstrap.sh) migrates it too.
    # Only the exact old defaults are touched, so a custom value is never
    # clobbered.
    # shellcheck source=lib/qdrant_unit.sh
    . "$SCRIPT_DIR/lib/qdrant_unit.sh"
    # shellcheck disable=SC2034  # read by genesis_qdrant_unit_migrate (lib/qdrant_unit.sh)
    GENESIS_QDRANT_UNIT_PREFIX="    "
    _qd_rc=0
    genesis_qdrant_unit_migrate "$SYSTEMD_USER_DIR/qdrant.service" || _qd_rc=$?
    if [ "${GENESIS_QDRANT_MIGRATED:-0}" = "1" ]; then
        # OOMScoreAdjust is an EXEC-time property: daemon-reload alone does NOT
        # re-apply it to the running process, so the restart is what makes the
        # new value take effect.
        systemctl --user daemon-reload 2>/dev/null || true
        systemctl --user try-restart qdrant.service 2>/dev/null || true
    elif [ "$_qd_rc" != "2" ]; then
        echo "    . qdrant.service already exists"
    fi
    # rc=2 means a rewrite failed, and that can happen with a PARTIAL migration
    # too (one directive written, the next failed) — so it is recorded
    # independently of GENESIS_QDRANT_MIGRATED. Strict-mode validation in CI
    # must fail on a failed migration, not only on one that changed nothing.
    if [ "$_qd_rc" = "2" ]; then
        setup_warn "qdrant.service legacy-default migration failed (see above)"
    fi
else
    echo "    - Qdrant binary not found — skipping service"
fi

# genesis-server, genesis-bridge, genesis-watchdog are generated from
# templates in Step 7 — just report their status here.
for _svc in genesis-server genesis-bridge genesis-watchdog; do
    if [ -f "$SYSTEMD_USER_DIR/${_svc}.service" ]; then
        echo "    . ${_svc}.service present"
    else
        echo "    - ${_svc}.service not found (check Step 7 template generation)"
    fi
done

# Enable linger for user services to persist across logout
if command -v loginctl &>/dev/null; then
    if ! loginctl show-user "$(whoami)" 2>/dev/null | grep -q "Linger=yes"; then
        if loginctl enable-linger "$(whoami)" 2>/dev/null; then
            echo "    + linger enabled for $(whoami)"
        else
            echo "    WARNING: could not enable linger (services may stop on logout)"
        fi
    fi
fi

# Reload and enable/start services.
# Always attempt enable+start, not just when services were freshly created —
# on re-runs, services already exist but may be disabled or stopped.
systemctl --user daemon-reload 2>/dev/null || true

if [ -f "$SYSTEMD_USER_DIR/qdrant.service" ]; then
    # Readiness below is a real application-level probe (curl /collections), so
    # is-active is deliberately NOT used as a liveness proxy. The gap here is
    # narrower: `enable` was swallowed by `|| true` with nothing asking is-enabled,
    # so a Qdrant that failed to enable but was already running reported success
    # and would be gone after a reboot — on a dependency this file treats as hard.
    systemctl --user enable qdrant 2>/dev/null || true
    _qdrant_state=$(systemctl --user is-enabled qdrant.service 2>/dev/null) || true
    if [ "$_qdrant_state" = "enabled" ]; then
        echo "    + qdrant.service enabled"
    else
        echo "    WARNING: qdrant.service is not durably enabled (state:"
        echo "             ${_qdrant_state:-unknown}) — it will not come back after a reboot"
        setup_warn "qdrant.service is not durably enabled (state: ${_qdrant_state:-unknown}) — it will not survive a reboot"
    fi

    # Start Qdrant if it isn't running. Every probe is bounded
    # (--connect-timeout/--max-time, matching the health check at the top of this
    # script) so a socket that accepts the connection but never answers can't
    # hang the installer — the retry count alone bounds attempts, not the time
    # spent inside each one.
    if ! curl -sf --connect-timeout 2 --max-time 5 "$QDRANT_URL/collections" >/dev/null 2>&1; then
        if systemctl --user start qdrant 2>/dev/null; then
            echo "    + qdrant started"
        else
            # Informational only — readiness below is the strict-mode gate. A
            # nonzero `start` (e.g. a unit already activating, or one another
            # process is bringing up) is not a failure if /collections answers
            # within the window, so the warning that counts is the not-ready one.
            echo "    WARNING: could not start qdrant"
        fi
        # Wait for Qdrant to become ready: up to 15 attempts, 2s apart (≈30s when
        # probes fail fast; bounded probes cap the worst case rather than hanging).
        _qdrant_ready=0
        for _i in $(seq 1 15); do
            if curl -sf --connect-timeout 2 --max-time 5 "$QDRANT_URL/collections" >/dev/null 2>&1; then
                _qdrant_ready=1
                echo "    + Qdrant ready"
                break
            fi
            sleep 2
        done
        if [ "$_qdrant_ready" = "0" ]; then
            echo "    WARNING: Qdrant did not become ready — check: journalctl --user -u qdrant"
            setup_warn "Qdrant did not become ready (journalctl --user -u qdrant)"
        fi
    fi
fi

# Enable + start every rendered timer (idempotent), EXCEPT genesis-backup.timer
# — that one is a deliberate setup step (it needs a passphrase + a verify run
# before it should fire; auto-enabling a 6h schedule gives a false sense of
# safety while data is still local-only). Generic loop (mirrors bootstrap.sh) so
# a newly-added timer is never left rendered-but-dead in the fresh-install path —
# the exact gap that left genesis-cc-align.timer disabled under the old
# hardcoded per-timer list.
if [ -d "$SYSTEMD_TEMPLATE_DIR" ]; then
    GENESIS_ROOT="${GENESIS_ROOT:-$REPO_DIR}"
    # shellcheck source=lib/managed_units.sh
    . "$SCRIPT_DIR/lib/managed_units.sh"
    for template in "$SYSTEMD_TEMPLATE_DIR"/*.timer.template; do
        [ -f "$template" ] || continue
        timer_name=$(basename "$template" .template)
        case "$timer_name" in
            genesis-backup.timer) continue ;;  # deliberate setup step
        esac
        if [ "$timer_name" = genesis-transcript-analytics.timer ] && [ -f "$SYSTEMD_USER_DIR/$timer_name" ]; then
            transcript_analytics_apply_timer "$VENV_PATH" "$REPO_DIR"
            continue
        fi
        # A re-run must not turn back on a timer the operator switched off
        # (~/.genesis/config/disabled_timers; lib/managed_units.sh).
        if genesis_timer_opted_out "$timer_name"; then
            echo "    - $timer_name not enabled (listed in $GENESIS_DISABLED_TIMERS)"
            continue
        fi
        if [ -f "$SYSTEMD_USER_DIR/$timer_name" ]; then
            systemctl --user enable --now "$timer_name" 2>/dev/null && \
                echo "    + $timer_name enabled + started" || true
        fi
    done
    # Arm the graph engine step 6 verified, as bootstrap.sh does: enable, and
    # start it when not running (lib/falkordb_install.sh, falkordb_enable_unit).
    # Defined only when step 6 sourced the lib.
    if declare -F falkordb_enable_unit >/dev/null; then
        falkordb_enable_unit "$SYSTEMD_USER_DIR/genesis-falkordb.service"
    fi
fi

# The browser stack: the Camoufox engine and the Chromium the browser packages pin,
# and their system libraries. Inline here, unlike bootstrap.sh, which starts it as a
# unit: a fresh install has no browser running and the user is present, and a sudo
# credential this run already cached lets the script's `sudo -n` install missing
# libraries. Inside a Claude Code session the provisioner refuses to run, so the
# unit runs it instead, as bootstrap.sh does.
if [ "$_genesis_installed" != "1" ]; then
    echo "    Browser stack: skipped (the Genesis package step above did not complete)"
elif [ -n "${CLAUDECODE:-}" ]; then
    if systemctl --user start --no-block genesis-browser-stack.service 2>/dev/null; then
        echo "    + genesis-browser-stack.service started (journalctl --user -u genesis-browser-stack);"
        echo "      unattended, it reports missing system libraries with the command to run"
    else
        setup_warn "browser stack not started (run scripts/install_browser_stack.sh from a terminal)"
    fi
elif echo "    Browser stack: Camoufox engine and Chromium, about 1.5 GB the first time;" \
    && echo "    no progress is shown while it downloads..." \
    && VENV_PATH="$VENV_PATH" GENESIS_BROWSER_STACK_WAIT_S=7200 \
        bash "$SCRIPT_DIR/install_browser_stack.sh" 2>&1 | sed 's/^/    /'; then
    # Exit 0 is ready, or deliberately skipped (low disk, another run): its line says which.
    echo "    + browser stack step done (its browser-stack: line above says what it did)"
else
    setup_warn "browser stack not ready (see its browser-stack: line above; re-run scripts/install_browser_stack.sh)"
fi

# Enable the cc-tmp cold-start apply SERVICE (WantedBy=default.target, not a
# timer — the loop above only enables timers). Enable-only (not --now): it is
# meant to fire in the CC-quiet cold-start window before genesis-server, so
# arming it for the next boot is correct; the paired timer handles periodic
# attempts. Without this the cold-start leg would render but never activate.
if [ -f "$SYSTEMD_USER_DIR/genesis-cc-tmp-align.service" ]; then
    systemctl --user enable genesis-cc-tmp-align.service 2>/dev/null && \
        echo "    + genesis-cc-tmp-align.service enabled (cold-start cc-tmp apply)" || true
fi

# Enable AND start tmp watchgod (OS-level temp protection).
# The unit is the one Step 7's loop rendered from
# scripts/systemd/genesis-tmp-watchgod.service.template — do NOT copy a second
# copy over it. A checked-in config/genesis-tmp-watchgod.service used to be
# copied here, and because the copy ran last it silently replaced the rendered
# unit with one hardcoding ExecStart=%h/genesis/..., so every install whose repo
# is not at ~/genesis got 203/EXEC behind this block's `|| true`.
#
# No daemon-reload here: the unconditional one above covers this block, and
# nothing writes into $SYSTEMD_USER_DIR between the two.
#
# Failing to arm this is SURFACED rather than skipped in silence. A full disk (or
# a full cc-tmp quota) breaks every session at once and this unit is what watches
# for it, so an install that quietly ends with that guard off is the failure mode
# worth shouting about
# — and it is how the bug above stayed hidden. This is also the only place in
# the repo that enables this unit, so nothing retries a failure here.
if [ -f "$SYSTEMD_USER_DIR/genesis-tmp-watchgod.service" ]; then
    # An earlier install can have left this unit failed; while its restart limit
    # is tripped it will not start again, and the liveness check below would
    # report yesterday's failure. Clearing it makes a re-run self-healing.
    systemctl --user reset-failed genesis-tmp-watchgod.service 2>/dev/null || true
    systemctl --user enable --now genesis-tmp-watchgod.service 2>/dev/null || true
    # Ask for LIVENESS, not the exit code. MEASURED on systemd 255: `enable
    # --now` exits 0 for a unit whose ExecStart does not exist, because
    # Type=simple + Restart=always parks it in `activating (auto-restart)`
    # rather than `failed` — which is precisely the state the duplicate
    # produced, 203/EXEC and all. Keying on the exit status would have printed
    # "enabled + started" over a dead watchgod, i.e. the same silence this block
    # was rewritten to end. A HEALTHY Type=simple unit reads `active`
    # immediately (measured too), so no settle window is needed here.
    # BOTH questions, because they can disagree. `enable` can fail (no user
    # D-Bus, a masked unit) while the service is already running from an earlier
    # install, so liveness alone would report success on a box where temp
    # protection will not survive a reboot.
    # The STATE, not the exit code. `is-enabled` exits 0 for several states that
    # do not mean what this check needs — `static`, `alias`, `indirect`,
    # `generated`, `transient`, and above all `enabled-runtime`, which lives
    # under /run and DISAPPEARS at reboot. A unit runtime-enabled by something
    # earlier, plus a persistent `enable --now` that failed (a read-only user
    # config directory, say), would otherwise be reported as durably enabled
    # when its activation symlink is gone after the next boot. Only the literal
    # `enabled` means the thing the operator is being told.
    _wg_enabled=0; _wg_active=0
    _wg_state=$(systemctl --user is-enabled genesis-tmp-watchgod.service 2>/dev/null) || true
    [ "$_wg_state" = "enabled" ] && _wg_enabled=1
    systemctl --user is-active --quiet genesis-tmp-watchgod.service 2>/dev/null && _wg_active=1
    if [ "$_wg_enabled" = "1" ] && [ "$_wg_active" = "1" ]; then
        echo "    + genesis-tmp-watchgod.service enabled + started"
    else
        # setup_warn rather than a bare flag, and a DIFFERENT reason per branch:
        # the strict-mode exit prints these back, and "temp protection is off"
        # and "it will not survive a reboot" need different operator actions.
        if [ "$_wg_active" = "1" ]; then
            echo "    WARNING: genesis-tmp-watchgod.service is running but not durably"
            echo "             enabled (state: ${_wg_state:-unknown}) — temp protection"
            echo "             will not come back after a reboot"
            setup_warn "genesis-tmp-watchgod.service is running but not durably enabled (state: ${_wg_state:-unknown}) — temp protection will not survive a reboot"
        else
            echo "    WARNING: genesis-tmp-watchgod.service is NOT running — temp protection is OFF"
            setup_warn "genesis-tmp-watchgod.service is not running — temp protection is OFF"
        fi
        # The reason, or the warning is undiagnosable — `enable --now` above
        # discards stderr, so this is the only place the cause surfaces.
        systemctl --user status genesis-tmp-watchgod.service --no-pager -n 5 2>&1 \
            | sed 's/^/      /' || true
    fi
else
    echo "    WARNING: genesis-tmp-watchgod.service was not rendered — temp protection is OFF"
    setup_warn "genesis-tmp-watchgod.service was not rendered — temp protection is OFF"
fi

# Enable AND start genesis-server (standalone)
if [ -f "$SYSTEMD_USER_DIR/genesis-server.service" ]; then
    # Same pattern, same two holes the genesis-tmp-watchgod block above was
    # rewritten to drop. (1) `enable` was swallowed by `|| true` with nothing
    # asking is-enabled, so a unit that failed to enable but was already running
    # reported success and would be gone after a reboot. (2) `start` exiting 0
    # says nothing about liveness: MEASURED on systemd 255, a Type=simple unit
    # whose ExecStart cannot run parks in `activating (auto-restart)` and `start`
    # still returns 0 — so "started" printed over a dead server. A healthy
    # Type=simple unit reads `active` immediately, so re-reading is-active after
    # the start needs no settle window.
    # Clear a tripped restart limit from an earlier install so a re-run self-heals.
    systemctl --user reset-failed genesis-server.service 2>/dev/null || true
    # Enable and start are kept SEPARATE: `enable --now` starts the unit only
    # when enablement succeeds (systemd v255), so a non-writable user config dir
    # would leave the server stopped. Enable best-effort, then start if inactive,
    # so the server still comes up when the durable-enable fails — the is-enabled
    # check below then reports that as the reboot-durability warning.
    systemctl --user enable genesis-server.service 2>/dev/null || true
    if ! systemctl --user is-active --quiet genesis-server.service 2>/dev/null; then
        systemctl --user start genesis-server.service 2>/dev/null || true
    fi
    # The STATE of is-enabled, not its exit code: it exits 0 for `static`,
    # `alias`, `indirect`, `generated`, `transient`, and `enabled-runtime` (under
    # /run, gone at reboot). Only the literal `enabled` means durably enabled.
    _gs_enabled=0; _gs_active=0
    _gs_state=$(systemctl --user is-enabled genesis-server.service 2>/dev/null) || true
    [ "$_gs_state" = "enabled" ] && _gs_enabled=1
    systemctl --user is-active --quiet genesis-server.service 2>/dev/null && _gs_active=1
    if [ "$_gs_enabled" = "1" ] && [ "$_gs_active" = "1" ]; then
        echo "    + genesis-server.service enabled + started"
    else
        # A dead or non-durable primary service is a broken install, so both
        # branches set strict mode with a distinct reason — "it is not running"
        # and "it will not survive a reboot" need different operator actions.
        if [ "$_gs_active" = "1" ]; then
            echo "    WARNING: genesis-server.service is running but not durably"
            echo "             enabled (state: ${_gs_state:-unknown}) — it will not"
            echo "             come back after a reboot"
            setup_warn "genesis-server.service is running but not durably enabled (state: ${_gs_state:-unknown}) — it will not survive a reboot"
        else
            echo "    WARNING: genesis-server.service is NOT running"
            setup_warn "genesis-server.service is not running (journalctl --user -u genesis-server)"
        fi
        # The reason, or the warning is undiagnosable — enable/start discard
        # stderr, so this is the only place the cause surfaces.
        systemctl --user status genesis-server.service --no-pager -n 5 2>&1 \
            | sed 's/^/      /' || true
    fi
fi

# First graph projection. This script starts the graph engine before
# genesis-server has created the memory database, so the engine's own
# start-time projection found nothing to read. Once the server runs, wait
# (bounded) for the two tables the projector reads, then project once; the
# server creates the database file before its tables, so the file existing is
# not enough. A timeout or a failed start is a NOTE: the hourly timer projects.
if [ -f "$SYSTEMD_USER_DIR/genesis-graph-project.service" ] \
    && systemctl --user is-active --quiet genesis-server 2>/dev/null \
    && systemctl --user is-active --quiet genesis-falkordb 2>/dev/null; then
    _first_proj_rc=0
    "$VENV_PATH/bin/python" - <<'PY' 2>/dev/null || _first_proj_rc=$?
import os
import sqlite3
import sys
import time
from urllib.parse import quote

try:
    from genesis.env import genesis_db_path
except Exception:
    sys.exit(2)

uri = "file:" + quote(str(genesis_db_path()), safe="/") + "?mode=ro"
deadline = time.monotonic() + float(os.environ.get("GENESIS_FIRST_PROJECTION_WAIT_S", "120"))
while True:
    try:
        con = sqlite3.connect(uri, uri=True, timeout=2)
        try:
            con.execute("SELECT 1 FROM memory_links LIMIT 0")
            con.execute("SELECT 1 FROM memory_metadata LIMIT 0")
            sys.exit(0)
        finally:
            con.close()
    except sqlite3.Error:
        pass
    if time.monotonic() >= deadline:
        sys.exit(1)
    time.sleep(2)
PY
    if [ "$_first_proj_rc" -eq 0 ]; then
        if systemctl --user start --no-block genesis-graph-project.service 2>/dev/null; then
            echo "    + first graph projection started"
        else
            echo "    NOTE: could not start the first graph projection; the hourly run will project"
        fi
    elif [ "$_first_proj_rc" -eq 1 ]; then
        echo "    NOTE: the memory database was not ready in time; the hourly graph projection will run instead"
    else
        echo "    NOTE: could not run the database readiness check (exit $_first_proj_rc); the hourly graph projection will run instead"
    fi
fi

# --- Memory resilience (systemd-oomd pressure-kill + swap invariant + PID ceiling) ---
# Fresh-install parity with bootstrap.sh/update.sh: without this block a fresh
# container install sat unprotected against the OOM-thrash / fork-exhaustion
# wedge, with NO automatic trigger to run update.sh. Guarded so a tree missing
# the lib degrades (warns) rather than aborting under `set -euo pipefail` — the
# lib's own never-abort contract. Uses install.sh's own `_install_pkg` idiom
# (bootstrap's `install_pkg` is undefined here). See scripts/lib/memory_resilience.sh.
if [[ -f "$SCRIPT_DIR/lib/memory_resilience.sh" ]]; then
    # systemd-oomd is a SEPARATE apt/dnf package; memory_resilience_apply
    # silently skips pressure-kill setup when it's absent, so provision it
    # BEFORE sourcing/applying the lib (install → apply order). _install_pkg is
    # idempotent and degrades to a warning; the lib still guards on PSI/systemd
    # independently. (dnf: oomd ships inside systemd; the subpackage is
    # systemd-oomd-defaults.)
    _install_pkg systemd-oomd systemd-oomd-defaults || echo "  WARNING: Could not install systemd-oomd — if the next step reports 'systemd-oomd not available', pressure-kill protection is off."
    # shellcheck source=lib/memory_resilience.sh
    source "$SCRIPT_DIR/lib/memory_resilience.sh"
    memory_resilience_apply
    # PID/task ceiling: raise the per-user-slice TasksMax above systemd's stock
    # 33% default (the fork-exhaustion blind spot). Same lib, same never-abort
    # contract; surfaces via the posture check (pid_ceiling_effective_ok) when
    # sudo/etc is unavailable.
    pid_budget_apply
else
    echo "  WARNING: lib/memory_resilience.sh missing — skipping OOM-resilience setup"
fi

# Infrastructure report
echo ""
echo "    === Infrastructure Report ==="
_ram_total=$(grep MemTotal /proc/meminfo 2>/dev/null | awk '{printf "%.0fGB", $2/1048576}')
_disk_free=$(df -h "$HOME" 2>/dev/null | tail -1 | awk '{print $4}')
_cgroup_mem=$(cat /sys/fs/cgroup/memory.max 2>/dev/null || echo "unlimited")
if [ "$_cgroup_mem" != "max" ] && [ "$_cgroup_mem" != "unlimited" ]; then
    _cgroup_mem="$((${_cgroup_mem} / 1073741824))GB"
else
    _cgroup_mem="unlimited"
fi
echo "    RAM: $_ram_total (cgroup limit: $_cgroup_mem)"
echo "    Disk: $_disk_free free on \$HOME"
if [ -n "${TMPDIR:-}" ]; then
    echo "    TMPDIR: $TMPDIR (redirected from /tmp)"
fi

# Detect container environment
if [ -f /run/host/container-manager ] || grep -q "lxc" /proc/1/environ 2>/dev/null || [ -f /.dockerenv ]; then
    echo ""
    echo "    NOTE: Running inside a container. For full hardening:"
    echo "      incus config set <container> limits.memory 24GiB"
    echo "      incus config set <container> limits.cpu 8"
    echo "      incus config device set <container> root limits.read 190MB"
    echo "      incus config device set <container> root limits.write 90MB"
    echo "      (the disk limits apply only on physical-device storage, not on device-mapper/LVM, loop-file or md storage)"
fi
echo ""


# ══════════════════════════════════════════════════════════════
#  Step 12 — Claude Code install + login
# ══════════════════════════════════════════════════════════════
# CC version pin — single source of truth: scripts/lib/cc_version.sh
# (2.1.201 = current pin; retains the 2.1.173 fullscreen-renderer scrollback fix — see docs/reference/cc-compatibility.md)
_cc_env="$SCRIPT_DIR/lib/cc_version.sh"
if [ ! -f "$_cc_env" ]; then
    echo "ERROR: missing CC version pin: $_cc_env" >&2
    exit 1
fi
# shellcheck source=/dev/null
source "$_cc_env"
echo "  [12/$TOTAL_STEPS] Setting up Claude Code (v${CC_VERSION})..."

# Install OR align to the pin — cc_ensure_local (scripts/lib/cc_version.sh, sourced
# above) installs when absent AND upgrades/downgrades a drifted-but-present CC to
# the pin (the prior "already installed → skip" check never re-aligned drift).
unset CC_SUPPRESSION_STATE
if ! cc_ensure_local; then
    echo "    Install manually: npm install -g @anthropic-ai/claude-code@${CC_VERSION}"
    setup_warn "Claude Code could not be installed/aligned to the pin"
fi
cc_shadow_scan || true

# Genesis wrapper — lets users type 'genesis' from anywhere inside the container
# to launch Claude Code in the right directory with all hooks/MCP active.
if [ ! -f /usr/local/bin/genesis ]; then
    # Unquoted heredoc so $REPO_DIR is baked in at install time — the previous
    # quoted form hardcoded ~/genesis, so on any clone elsewhere the `genesis`
    # command was installed dead and every assertion about it still passed.
    # "$@" is escaped so it survives to the generated script.
    # printf %q, not fixed single quotes: an apostrophe in the path would end the
    # quoted string early, so the GENERATED script would not even parse
    # (`bash -n` fails on it) — and the failure would only show up the first time
    # someone typed `genesis`. %q emits a form the shell re-reads as exactly this
    # path.
    #
    # The path is interpolated EXACTLY ONCE, into a variable, and everything
    # downstream reads that variable. An earlier form kept the raw `$REPO_DIR` in
    # the diagnostic on the grounds that a message is "prose, not code" — it is
    # not: the message lives inside a double-quoted string in a GENERATED shell
    # script, so `%q` was protecting only the `cd` operand while the echo was
    # still a substitution site. MEASURED with REPO_DIR='/home/u/x"; echo PWNED;
    # echo "', the old form emitted
    #     ... || { echo "Genesis repo not found at /home/u/x"; echo PWNED; echo ""; exit 1; }
    # i.e. an injected command that runs the first time someone types `genesis`
    # and the cd fails. This form emits the path as data and prints it verbatim.
    _repo_q="$(printf '%q' "$REPO_DIR")"
    sudo tee /usr/local/bin/genesis >/dev/null <<WRAPPER
#!/bin/bash
repo=$_repo_q
cd "\$repo" 2>/dev/null || { echo "Genesis repo not found at \$repo"; exit 1; }
# An interactive session gets a systemd scope of its own (scripts/slot_exec.sh),
# with a memory cap, so a runaway session is contained inside its own scope.
# Print mode and the informational flags stay in the caller's scope, as at the
# bashrc door: a headless child must die with the session that started it.
for arg in "\$@"; do
    case "\$arg" in
        -p|--print|--version|-v|--help|-h) exec claude "\$@" ;;
    esac
done
if [ -t 0 ] && [ -t 1 ] && [ "\$(id -u)" != 0 ] && [ -x "\$repo/scripts/slot_exec.sh" ]; then
    exec "\$repo/scripts/slot_exec.sh" bare -- claude "\$@"
fi
exec claude "\$@"
WRAPPER
    sudo chmod +x /usr/local/bin/genesis
    echo "    + genesis command installed (/usr/local/bin/genesis)"
fi

# Suppress CC native installer nag — Genesis uses npm for version control
if ! grep -q 'DISABLE_INSTALLATION_CHECKS' "$HOME/.bashrc" 2>/dev/null; then
    echo 'export DISABLE_INSTALLATION_CHECKS=1  # Genesis: npm-only CC install' >> "$HOME/.bashrc"
    echo "    + Suppressed CC native installer prompt (npm-only)"
fi

# Seed user-level ~/.claude/settings.json with CC defaults: (1) suppress the
# auto-updater, (2) Genesis's subagent-nesting depth and MCP description cap, and
# (3) the claude.ai skills/plugins sync opt-out, each only where nothing of that
# kind is synced yet (see cc_reconcile_container_settings). CC 2.1.217+ made nested
# subagent spawning opt-in (default 1 = no nesting); Genesis allows ONE level
# (session->subagent->subagent = 3 tiers) via CLAUDE_CODE_MAX_SUBAGENT_SPAWN_DEPTH=2.
# Repo-level .claude/settings.json is NOT sufficient — it only applies when CC is
# launched from the project directory, and the auto-updater runs in contexts where
# repo settings don't apply, so we set these at the user level. (The host VM's own
# recovery `claude -p` is single-brain and never nests, so host-setup.sh deliberately
# does NOT set the nesting default.) See docs/reference/cc-compatibility.md.
_settings_file="$HOME/.claude/settings.json"
# Both concerns land in ONE call, and therefore in ONE atomic write:
#   * the two auto-updater keys are ENFORCED to "1" (cc_ensure_updater_suppressed,
#     scripts/lib/cc_version.sh — the SAME function the align path and the
#     genesis-cc-settings-align timer re-run, so setup and steady state cannot
#     drift apart);
#   * the container defaults (subagent nesting, the MCP description cap, and the
#     claude.ai skills/plugins sync opt-outs where nothing was synced when checked) are SET
#     IF ABSENT, so a deliberate operator value is preserved. The list — and its
#     rationale, including CC's trash-on-disable behaviour for synced skills and
#     plugins — lives in scripts/lib/cc_version.sh (cc_reconcile_container_settings),
#     because every container reconcile path runs the same function; this call is
#     one of them, not the only one.
# One call so BOTH policies share a single write contract (mode/xattr carry-over,
# compare-and-swap, fsync) instead of this file keeping a second, weaker copy of
# it. Note what this does NOT claim: on a fresh install the file is still touched
# twice overall, because cc_ensure_local (earlier in this script) already creates
# it with the suppression keys before this line adds the nesting default. Those
# two writes are sequential within one process, so they do not race each other —
# the lost-update hazard the CAS addresses is a CONCURRENT writer (CC itself
# rewrites settings.json), not this ordering.
# (The host VM's recovery `claude -p` is single-brain and never nests, so
# host-setup.sh deliberately passes no nesting default.)
if cc_reconcile_container_settings "$_settings_file"; then
    # rc 0 now means VERIFIED (a post-operation read confirmed the keys), so
    # "verified" is finally true here. The nesting default is deliberately not
    # claimed on this line: on the python3-less create path it is NOT applied
    # (the function says so loudly on stderr), and a summary line that
    # overclaims for a corner case teaches the reader to distrust the summary.
    echo "    + CC auto-updater suppression verified in $_settings_file"
else
    echo "    WARNING: Could not write CC settings in $_settings_file"
    echo "    Add manually:  {\"env\": {\"DISABLE_AUTOUPDATER\": \"1\", \"DISABLE_UPDATES\": \"1\","
    echo "                            \"CLAUDE_CODE_MAX_SUBAGENT_SPAWN_DEPTH\": \"2\","
    # Only the sync opt-outs cc_reconcile_container_settings did NOT hold back: an
    # opt-out withheld because something is already synced must not be suggested
    # here either — pasting it would retire the synced items the check protected.
    _sync_hint=""
    for _pair in "${CC_CLAUDE_AI_SYNC_OPTOUTS[@]}"; do
        _k="${_pair#*:}"
        case " ${CC_SYNC_OPTOUT_WITHHELD[*]:-} " in
            *":${_k}:"*) continue ;;
        esac
        _sync_hint="${_sync_hint}, \"${_k}\": false"
    done
    echo "                            \"CLAUDE_CODE_MAX_MCP_DESCRIPTION_LENGTH\": \"${CC_MCP_DESCRIPTION_LIMIT:-8192}\"}${_sync_hint}}"
    setup_warn "could not write Claude Code settings in $_settings_file"
fi

# Login guidance (interactive only)
if should_prompt && command -v claude &>/dev/null; then
    # Check if already logged in
    if claude auth status &>/dev/null 2>&1; then
        echo "    . Claude Code already authenticated"
    else
        echo ""
        echo "    ── Claude Code Login (Genesis) ──────────────────────"
        echo ""
        echo "    Claude Code powers Genesis's AI capabilities — autonomous"
        echo "    reflection, learning, and the interactive setup that runs"
        echo "    on your first session. Logging in now is strongly recommended."
        echo ""
        if [ -z "${DISPLAY:-}" ] && [ -z "${WAYLAND_DISPLAY:-}" ]; then
            # Headless environment
            echo "    Since you're on a headless machine:"
            echo "      1. It will print a URL — open it in YOUR browser"
            echo "      2. Complete the OAuth flow in your browser"
            echo "      3. Come back here — Claude Code will detect the login"
        else
            echo "    A browser window will open for OAuth login."
        fi
        echo ""
        read -rp "    Log in now? (strongly recommended) [Y/n] " _cc_login
        if [ "${_cc_login:-Y}" != "n" ] && [ "${_cc_login:-Y}" != "N" ]; then
            claude login || echo "    WARNING: Login failed or was skipped"
        else
            echo "    Skipped. To log in later: cd ~/genesis && claude login"
        fi
    fi
fi
echo ""


# ══════════════════════════════════════════════════════════════
#  Step 13 — Interactive API key setup
# ══════════════════════════════════════════════════════════════
echo "  [13/$TOTAL_STEPS] API key configuration..."

# Count existing keys
_has_keys=0
if [ -f "$SECRETS_FILE" ]; then
    _has_keys=$(grep -E '^(API_KEY_|ANTHROPIC_API_KEY|GOOGLE_API_KEY|OPENAI_API_KEY)\w*=.+' "$SECRETS_FILE" 2>/dev/null | grep -cvE '=(your-|changeme|TODO|PLACEHOLDER|sk-xxx)' 2>/dev/null || echo "0")
fi

if should_prompt && { [ "$_has_keys" = "0" ] || [ "$INTERACTIVE" = "on" ]; }; then
    echo ""
    echo "    Genesis needs cloud API keys to function."
    echo "    Minimum: one LLM provider + one embedding provider."
    echo ""
    echo "    Recommended (covers most call sites with two keys):"
    echo "      - OpenRouter: LLM routing to 200+ models (openrouter.ai/keys)"
    echo "      - DeepInfra:  Cloud embeddings (deepinfra.com → Dashboard → API Keys)"
    echo ""

    # OpenRouter
    read -rp "    OpenRouter API key (or Enter to skip): " _or_key
    if [ -n "$_or_key" ]; then
        # Validate
        if curl -sf -H "Authorization: Bearer $_or_key" "https://openrouter.ai/api/v1/models" 2>/dev/null | head -c 20 | grep -q "data" 2>/dev/null; then
            echo "    + OpenRouter key validated"
        else
            echo "    ! Could not validate key (continuing anyway)"
        fi
        set_secret "API_KEY_OPENROUTER" "$_or_key" "$SECRETS_FILE"
        echo "    + Saved to secrets.env"
    fi

    # DeepInfra
    read -rp "    DeepInfra API key (or Enter to skip): " _di_key
    if [ -n "$_di_key" ]; then
        set_secret "API_KEY_DEEPINFRA" "$_di_key" "$SECRETS_FILE"
        echo "    + Saved to secrets.env"
    fi

    # Telegram (optional)
    echo ""
    read -rp "    Telegram bot token (or Enter to skip): " _tg_token
    if [ -n "$_tg_token" ]; then
        # Validate
        if curl -sf "https://api.telegram.org/bot${_tg_token}/getMe" 2>/dev/null | grep -q '"ok":true' 2>/dev/null; then
            echo "    + Telegram bot token validated"
        else
            echo "    ! Could not validate token (continuing anyway)"
        fi
        set_secret "TELEGRAM_BOT_TOKEN" "$_tg_token" "$SECRETS_FILE"
        echo "    + Saved to secrets.env"
    fi

    echo ""
    echo "    You can add more providers later by editing: $SECRETS_FILE"
    echo "    Or let Genesis guide you: on first CC session, Genesis will run"
    echo "    an interactive onboarding that configures and verifies everything."
elif [ "$_has_keys" -gt 0 ] 2>/dev/null; then
    echo "    . $_has_keys API key(s) already configured"
else
    echo "    - Skipped (non-interactive mode)."
    echo "    - On first CC session, Genesis will guide you through setup interactively."
    echo "    - Or edit secrets.env manually: $SECRETS_FILE"
fi
echo ""

# ── Dashboard password (optional) ────────────────────────────
if should_prompt && ! grep -q "^DASHBOARD_PASSWORD=." "$SECRETS_FILE" 2>/dev/null; then
    echo ""
    echo "    ── Dashboard Password (optional) ───────────────────────"
    echo ""
    echo "    The dashboard is accessible from your network."
    echo "    Set a password to protect it from unauthorized access."
    echo "    Leave empty to skip (can set later in Provider Keys panel)."
    echo ""
    read -rsp "    Dashboard password (or Enter to skip): " _dash_pw
    echo ""
    if [ -n "$_dash_pw" ]; then
        set_secret "DASHBOARD_PASSWORD" "$_dash_pw" "$SECRETS_FILE"
        echo "    + Dashboard password saved"
    else
        echo "    - Skipped (dashboard will be open)"
    fi
    echo ""
fi

# ══════════════════════════════════════════════════════════════
#  Timezone configuration
# ══════════════════════════════════════════════════════════════
echo "  Configuring timezone..."

# shellcheck source=lib/timezone.sh
. "$SCRIPT_DIR/lib/timezone.sh"

GENESIS_TIMEZONE="${GENESIS_TIMEZONE:-}"
# genesis.yaml is the authoritative setting (the dashboard writes it). On a re-run
# after first boot it wins over the deprecated secrets.env value, so the clock is
# set to the zone Genesis actually uses rather than a stale one.
if [ -z "$GENESIS_TIMEZONE" ]; then
    GENESIS_TIMEZONE="$(genesis_config_timezone "$HOME/.genesis/config/genesis.yaml")"
fi
if [ -z "$GENESIS_TIMEZONE" ] && [ -f "$SECRETS_FILE" ]; then
    GENESIS_TIMEZONE=$(grep -oP '^USER_TIMEZONE=\K.*' "$SECRETS_FILE" 2>/dev/null || true)
    [ -z "$GENESIS_TIMEZONE" ] && GENESIS_TIMEZONE=$(grep -oP '^GENESIS_TIMEZONE=\K.*' "$SECRETS_FILE" 2>/dev/null || true)
fi
if [ -z "$GENESIS_TIMEZONE" ]; then
    CURRENT_TZ=$(timedatectl show -p Timezone --value 2>/dev/null || echo "UTC")
    if should_prompt; then
        echo "    Current timezone: $CURRENT_TZ"
        read -rp "    Enter timezone (e.g. America/New_York) or press Enter to keep [$CURRENT_TZ]: " INPUT_TZ
        GENESIS_TIMEZONE="${INPUT_TZ:-$CURRENT_TZ}"
    else
        GENESIS_TIMEZONE="$CURRENT_TZ"
        echo "    Using timezone: $GENESIS_TIMEZONE (non-interactive)"
    fi
fi
if command -v timedatectl &>/dev/null; then
    apply_system_timezone "$GENESIS_TIMEZONE" "System" sudo || true
else
    echo "    WARNING: timedatectl not found; the system timezone was not set to $GENESIS_TIMEZONE."
fi
if [ -f "$SECRETS_FILE" ]; then
    # Always update — template ships with USER_TIMEZONE=UTC
    set_secret "USER_TIMEZONE" "$GENESIS_TIMEZONE" "$SECRETS_FILE"
    echo "    + Saved to secrets.env"
fi
echo ""


# ══════════════════════════════════════════════════════════════
#  Step 14 — Verify + Smoke test
# ══════════════════════════════════════════════════════════════
echo "  [14/$TOTAL_STEPS] Verifying installation..."

SMOKE_PASS=0
SMOKE_FAIL=0
SMOKE_SKIP=0

# Genesis import check
VERIFY_PYTHON="${VENV_PATH}/bin/python"
if [ -x "$VERIFY_PYTHON" ]; then
    if "$VERIFY_PYTHON" -c "from genesis.runtime import GenesisRuntime" 2>/dev/null; then
        echo "    PASS  Genesis import"
        SMOKE_PASS=$((SMOKE_PASS + 1))
    else
        echo "    FAIL  Genesis import — check pip install output above"
        SMOKE_FAIL=$((SMOKE_FAIL + 1))
    fi
else
    echo "    SKIP  Genesis import (venv not found)"
    SMOKE_SKIP=$((SMOKE_SKIP + 1))
fi

# Qdrant
if curl -sf "$QDRANT_URL/collections" >/dev/null 2>&1; then
    echo "    PASS  Qdrant reachable"
    SMOKE_PASS=$((SMOKE_PASS + 1))
else
    echo "    FAIL  Qdrant not reachable at $QDRANT_URL"
    SMOKE_FAIL=$((SMOKE_FAIL + 1))
fi

# Node.js version
if _node_version_ok; then
    echo "    PASS  Node.js $(node --version)"
    SMOKE_PASS=$((SMOKE_PASS + 1))
else
    echo "    FAIL  Node.js missing or < v20 (Claude Code will not function)"
    SMOKE_FAIL=$((SMOKE_FAIL + 1))
fi

# Claude Code
if command -v claude &>/dev/null; then
    echo "    PASS  Claude Code installed"
    SMOKE_PASS=$((SMOKE_PASS + 1))
else
    echo "    WARN  Claude Code not installed"
    SMOKE_SKIP=$((SMOKE_SKIP + 1))
fi

# MCP config
if [ -f "$REPO_DIR/.mcp.json" ]; then
    echo "    PASS  .mcp.json"
    SMOKE_PASS=$((SMOKE_PASS + 1))
else
    echo "    FAIL  .mcp.json not found (MCP tools won't work)"
    SMOKE_FAIL=$((SMOKE_FAIL + 1))
fi

# Claude Code hooks config
if [ -f "$REPO_DIR/.claude/settings.json" ]; then
    echo "    PASS  .claude/settings.json (hooks)"
    SMOKE_PASS=$((SMOKE_PASS + 1))
else
    echo "    FAIL  .claude/settings.json not found (hooks won't work)"
    SMOKE_FAIL=$((SMOKE_FAIL + 1))
fi

# Systemd services (template-generated)
_expected_svcs="genesis-server genesis-bridge genesis-watchdog"
for _svc in $_expected_svcs; do
    if [ -f "$SYSTEMD_USER_DIR/${_svc}.service" ]; then
        echo "    PASS  ${_svc}.service"
        SMOKE_PASS=$((SMOKE_PASS + 1))
    else
        echo "    SKIP  ${_svc}.service"
        SMOKE_SKIP=$((SMOKE_SKIP + 1))
    fi
done

# API keys configured
_recheck_keys=0
if [ -f "$SECRETS_FILE" ]; then
    _recheck_keys=$(grep -E '^(API_KEY_|ANTHROPIC_API_KEY|GOOGLE_API_KEY|OPENAI_API_KEY)\w*=.+' "$SECRETS_FILE" 2>/dev/null | grep -cvE '=(your-|changeme|TODO|PLACEHOLDER|sk-xxx)' 2>/dev/null || echo "0")
fi
if [ "$_recheck_keys" -gt 0 ] 2>/dev/null; then
    echo "    PASS  API keys: $_recheck_keys configured"
    SMOKE_PASS=$((SMOKE_PASS + 1))
else
    echo "    WARN  No API keys configured yet"
    SMOKE_SKIP=$((SMOKE_SKIP + 1))
fi

# Embedding test (only if Qdrant is up and keys exist)
if [ "$_recheck_keys" -gt 0 ] 2>/dev/null && curl -sf "$QDRANT_URL/collections" >/dev/null 2>&1 && [ -x "$VERIFY_PYTHON" ]; then
    if GENESIS_SECRETS="$SECRETS_FILE" "$VERIFY_PYTHON" -c "
import asyncio, os
from dotenv import load_dotenv
load_dotenv(os.environ['GENESIS_SECRETS'])
from genesis.memory.embeddings import EmbeddingProvider
async def t():
    p = EmbeddingProvider()
    v = await p.embed('smoke test')
    assert len(v) > 0, 'empty embedding'
asyncio.run(t())
" 2>/dev/null; then
        echo "    PASS  Embedding provider"
        SMOKE_PASS=$((SMOKE_PASS + 1))
    else
        echo "    WARN  Embedding test failed (may need API keys)"
        SMOKE_SKIP=$((SMOKE_SKIP + 1))
    fi
else
    echo "    SKIP  Embedding test (prerequisites not met)"
    SMOKE_SKIP=$((SMOKE_SKIP + 1))
fi

# Summary
echo ""
echo "    ── Smoke Test Summary ──"
echo "    $SMOKE_PASS passed, $SMOKE_FAIL failed, $SMOKE_SKIP skipped"


# ══════════════════════════════════════════════════════════════
#  Done
# ══════════════════════════════════════════════════════════════
echo ""
echo "  ─────────────────────────────────────────"
if [ "$SMOKE_FAIL" -gt 0 ]; then
    echo "  Setup complete (with failures — see above)."
elif [ "${SETUP_WARNINGS:-0}" = "1" ]; then
    echo "  Setup complete (with warnings):"
    # "see above" was the whole problem: the warning can be several hundred lines
    # up a scrolling install, and two of the setters print no "WARNING:" text to
    # scroll back and find. Restate them here, where the reader already is.
    echo "$SETUP_WARNING_LOG"
else
    echo "  Setup complete!"
fi

# Recount keys for final message
_final_keys=$(grep -cE '^(API_KEY_|ANTHROPIC_API_KEY|GOOGLE_API_KEY|OPENAI_API_KEY)\w*=.+' "$SECRETS_FILE" 2>/dev/null || echo "0")

echo ""
echo "  Next steps:"
echo "    cd $REPO_DIR && claude"
echo "    Genesis will guide you through first-time setup."
if [ "$_final_keys" = "0" ] 2>/dev/null; then
    echo "    (API keys, user profile, channels — all handled interactively)"
fi
# codebase-memory-mcp: one line only when it is registered but not set up (or OK).
# shellcheck source=lib/cbm_setup_notice.sh
. "$SCRIPT_DIR/lib/cbm_setup_notice.sh"
genesis_cbm_setup_notice "$VENV_PYTHON" "$REPO_DIR" "    "
# Clarify what the skipped smoke tests mean so new users aren't confused
if [ "${SMOKE_SKIP:-0}" -gt 0 ] && [ "${SMOKE_FAIL:-0}" = "0" ]; then
    echo ""
    echo "  The $SMOKE_SKIP skipped item(s) above are expected:"
    echo "    • API keys — configured on first run of 'claude'"
    echo "    • Embedding test — runs automatically once keys are set"
fi
echo ""
echo "  Services (auto-started):"
_gs_status="stopped"
_qd_status="stopped"
systemctl --user is-active --quiet genesis-server 2>/dev/null && _gs_status="running"
systemctl --user is-active --quiet qdrant 2>/dev/null && _qd_status="running"
echo "    genesis-server: $_gs_status"
echo "    qdrant:         $_qd_status"
echo "    journalctl --user -u genesis-server -f   # live logs"
echo ""
echo "  Dashboard: http://localhost:5000"
echo "    (Access from your browser via host IP — see host setup output)"
# Show a note on releases CI does not test: CI's default runner (now 26.04) runs the
# suite and a fresh install, and a pinned 24.04 job runs the OS-sensitive tests.
# Install works on other distros, but runtime behaviour is not guaranteed.
_os_name=$(grep -oP '^PRETTY_NAME="\K[^"]+' /etc/os-release 2>/dev/null || echo "")
if ! echo "$_os_name" | grep -qiE 'ubuntu (24|26)\.04'; then
    echo ""
    echo "  OS note: Genesis is tested on Ubuntu 24.04 and 26.04."
    echo "  This install ran on: $_os_name"
    echo "  Installation completed but runtime behaviour may vary on this OS."
    echo "  Report issues: https://github.com/WingedGuardian/GENesis-AGI/issues"
fi
echo ""

# Strict mode for CI (the install-test workflow): any smoke-test failure OR
# setup warning must fail the run — SETUP_WARNINGS is where real breakage in
# the Claude Code / venv / port-conflict paths lands (they only WARN for
# humans, and a fresh-install test that greens through a broken CC install is
# a false green). Kept off for humans — a partial install with a readable
# summary beats a nonzero exit mid-setup.
if [ "${GENESIS_INSTALL_STRICT:-0}" = "1" ] \
   && { [ "${SMOKE_FAIL:-0}" -gt 0 ] || [ "${SETUP_WARNINGS:-0}" = "1" ]; }; then
    echo "  STRICT: smoke failures=${SMOKE_FAIL:-0}, SETUP_WARNINGS=${SETUP_WARNINGS:-0} — exiting nonzero." >&2
    if [ -n "$SETUP_WARNING_LOG" ]; then
        # Name the causes. Without this the CI failure is a bare flag, and
        # finding out which of eight setters fired means grepping the script and
        # cross-reading the full job log — which is exactly what the first run of
        # this workflow cost.
        echo "  Setup warnings behind this exit:" >&2
        echo "$SETUP_WARNING_LOG" >&2
    fi
    exit 1
fi
