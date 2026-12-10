#!/data/data/com.termux/files/usr/bin/bash
#
# Install Skainet Bridge on the phone itself, inside Termux.
#
# The bridge has exactly one hard dependency (aiohttp) and is pure
# Python, so "installing on Android" is far less exotic than it sounds:
# measured on a POCO F7 Pro (Android 16, SDK 36, arm64-v8a, 11 GB RAM),
# Artifact selection targets Android API 24+ conservatively; this is not
# a claim of device testing on every older Android release. On that device,
# the bridge idles at ~57 MB RSS with 6 threads and starts in 0.42 s.
#
# What this script does NOT do, deliberately:
#   * bind to 0.0.0.0 by default. A phone joins untrusted Wi-Fi; a
#     bridge listening on every interface with an owner-shell profile is
#     a remote shell handed to the coffee shop. Default is loopback and
#     the script prints how to widen it over Tailscale.
#   * install a root-only anything. This targets an unrooted device.
#   * ask for a password. The token is generated locally and printed
#     once.
#
# Usage (inside Termux):
#     bash install_termux.sh              # install + print run command
#     bash install_termux.sh --start      # install and start now
set -euo pipefail

BRIDGE_DIR="${ARENA_BRIDGE_DIR:-$HOME/arena-bridge}"
START_NOW=0
for arg in "$@"; do
    case "$arg" in
        --start) START_NOW=1 ;;
        -h|--help) sed -n '2,25p' "$0"; exit 0 ;;
        *) echo "unknown option: $arg" >&2; exit 2 ;;
    esac
done

say() { printf '\033[1;36m==>\033[0m %s\n' "$*"; }
die() { printf '\033[1;31mERROR:\033[0m %s\n' "$*" >&2; exit 1; }

# ---------------------------------------------------------------- checks
# Refuse early and clearly rather than failing three steps later with a
# confusing package-manager error.
[ -n "${PREFIX:-}" ] && [ -d "$PREFIX" ] \
    || die "PREFIX is not set. This script must run inside Termux."
case "$PREFIX" in
    *com.termux*) ;;
    *) die "PREFIX=$PREFIX does not look like Termux." ;;
esac
[ -n "${ANDROID_ROOT:-}" ] \
    || die "ANDROID_ROOT is unset -- this does not look like Android."

say "Termux detected: PREFIX=$PREFIX"

# ---------------------------------------------------------------- files
# Checked BEFORE installing anything: the pinned requirements file
# lives inside the release, so a missing or partial unpack must fail
# here rather than after pip has already changed the environment.
if [ ! -d "$BRIDGE_DIR" ]; then
    die "Bridge directory not found: $BRIDGE_DIR
Unpack the release zip there first, e.g.:
    mkdir -p $BRIDGE_DIR && cd $BRIDGE_DIR
    unzip ~/storage/downloads/arena-agent.zip --strip-components=1"
fi
[ -f "$BRIDGE_DIR/unified_bridge.py" ] \
    || die "$BRIDGE_DIR does not contain unified_bridge.py"

cd "$BRIDGE_DIR"

# ------------------------------------------------------------- packages
say "Installing packages (python, git)…"
pkg install -y python git >/dev/null 2>&1 \
    || die "pkg install failed. Run 'pkg update' first, then retry."

# The interpreter of the bridge. Everything below uses this one: the pinned
# dependencies and the SDK are installed into it, the import check runs in
# it, and the start command names it. The default is the `python3` on
# PATH. A bridge someone runs from a venv, or from another Python, is not
# that interpreter: the command its 503 gives sets ARENA_MCP_PYTHON to it.
# pip is always its `-m pip`, never the `pip` on PATH: on the phone that
# one belonged to another venv than `python3` did, and the SDK went there
# (#790 review).
MCP_PYTHON="${ARENA_MCP_PYTHON:-python3}"
command -v "$MCP_PYTHON" >/dev/null 2>&1 \
    || die "ARENA_MCP_PYTHON=$MCP_PYTHON is not a program that can be run"
# The floor of this release (requires-python in pyproject.toml). The desktop
# installers refuse an older interpreter, and so does this one: the pinned
# packages below are locked for Python 3.11 and newer.
"$MCP_PYTHON" -c 'import sys; raise SystemExit(sys.version_info < (3, 11))' \
    || die "this release needs Python 3.11 or newer, and $MCP_PYTHON is $("$MCP_PYTHON" -V 2>&1)"

python_version="$("$MCP_PYTHON" -V 2>&1)"
say "Python: $python_version"

# Dependencies are installed from a hash-pinned requirements file, not
# by name. Scorecard raised three Pinned-Dependencies alerts (#317,
# #318, #319) against the bare `pip install` calls that used to live
# here, and they were right: this artifact lands on a phone and is
# imported by a bridge that holds shell access on a device roaming
# between untrusted networks. A typosquat or a compromised release
# would arrive with execution rights.
#
# `--require-hashes` makes pip refuse anything whose digest is not in
# the file, transitive dependencies included.
REQUIREMENTS="$BRIDGE_DIR/scripts/requirements-termux.txt"
[ -f "$REQUIREMENTS" ] \
    || die "missing $REQUIREMENTS -- unpack the full release, not just the bridge"

say "Installing pinned dependencies (hash-verified)…"
if ! "$MCP_PYTHON" -m pip install --quiet --require-hashes -r "$REQUIREMENTS"; then
    say "Wheels unavailable -- installing build tools and retrying."
    # These come from Termux's own signed package repository, which is
    # the trust root for the whole userland; pinning them here would
    # duplicate pkg's job and rot on every Termux release.
    pkg install -y clang libffi openssl >/dev/null 2>&1 || true
    "$MCP_PYTHON" -m pip install --quiet --require-hashes -r "$REQUIREMENTS" \
        || die "dependency install failed. If pip reported a HASH MISMATCH,
do NOT work around it -- that is the check doing its job. Refresh the
pins on a trusted machine with:
    python scripts/refresh_termux_requirements.py"
fi
say "Dependencies installed and hash-verified."

# Optional extras go in a SEPARATE pip run, on purpose.
#
# v4.167.6: psutil was in the main requirements file, and `pip install
# -r` is all-or-nothing -- so psutil failing took aiohttp down with it
# and aborted the whole install. Measured on a POCO F7 Pro during the
# first real on-device run:
#
#     platform android is not supported
#     ERROR: Failed to build 'psutil' when getting requirements to build
#     wheel
#
# The pip build failed on the device tested above. Termux also offers
# python-psutil as a distribution package; its availability and permissions
# may differ from pip, and some metrics or process APIs can be denied.
# Keep the optional pip install separate so it cannot abort core setup.
OPTIONAL="$BRIDGE_DIR/scripts/requirements-termux-optional.txt"
if [ -f "$OPTIONAL" ] \
   && "$MCP_PYTHON" -m pip install --quiet --require-hashes -r "$OPTIONAL" >/dev/null 2>&1; then
    say "psutil: installed (richer metrics)"
else
    say "psutil: unavailable, continuing without optional metrics"
fi

# The MCP SDK goes in its own pip run too, after everything the bridge
# cannot run without (#732, #790). It is optional: without it the bridge
# starts and serves everything except /mcp, /sse and /messages, which
# answer 503 and say what is missing.
#
# Two of its dependencies, pydantic-core and rpds-py, have no Android
# wheel and are compiled on the phone. That needs Rust: 132 MB to
# download and 621 MB on disk, measured on a POCO F7 Pro. ARENA_LITE=1
# skips all of it.
#
# TMPDIR and CARGO_TARGET_DIR point under $HOME on purpose. With the
# defaults the first build on that phone failed after 359 s with
# "couldn't create a temp dir" under $PREFIX/tmp; under $HOME it took
# 150 s.
MCP_LOCK="$BRIDGE_DIR/scripts/requirements-termux-mcp.txt"
# The SDK belongs in the interpreter that runs the bridge, MCP_PYTHON
# above: the version check, the conflict report, pip and the import at
# the end all run in it.
install_mcp_sdk() {
    [[ -f "$MCP_LOCK" ]] || { say "MCP SDK: $MCP_LOCK is missing"; return 1; }
    # The desktop installers refuse to replace another tool's SDK; this one must too (#790 review).
    # Report mode exits non-zero when something here needs a different `mcp`, and prints what.
    local conflict_tool="$BRIDGE_DIR/scripts/mcp_sdk_conflict.py"
    if [ ! -f "$conflict_tool" ] || [ ! -f "$BRIDGE_DIR/requirements.txt" ]; then
        say "MCP SDK: cannot check for conflicts; missing:"
        [ -f "$conflict_tool" ] || say "  $conflict_tool"
        [ -f "$BRIDGE_DIR/requirements.txt" ] || say "  $BRIDGE_DIR/requirements.txt"
        return 1
    fi
    # 0: nothing objects. 3: a tool is named. Anything else: the check did not run, and its answer is not
    # taken for a "no" (the desktop installers read the codes the same way).
    local report conflict_status=0
    report=$(cd "$BRIDGE_DIR" && "$MCP_PYTHON" scripts/mcp_sdk_conflict.py 2>&1) || conflict_status=$?
    if [ "$conflict_status" -eq 3 ]; then
        say "MCP SDK: not installed; another tool in this Python needs a different mcp:"
        printf '%s\n' "$report"
        say "MCP SDK: give the bridge an interpreter of its own (a venv) or remove that tool, then run this again."
        return 1
    elif [ "$conflict_status" -ne 0 ]; then
        say "MCP SDK: not installed; the check for a tool that needs another mcp did not run (exit code $conflict_status):"
        printf '%s\n' "$report"
        return 1
    fi
    say "MCP SDK: installing Rust and building (several minutes the first time)…"
    pkg install -y python-cryptography rust clang >/dev/null 2>&1 \
        || { say "MCP SDK: pkg could not install python-cryptography, rust, clang"; return 1; }
    # pkg gives `cryptography` to the Python of Termux, and the lock leaves it out for that reason. In an
    # interpreter that does not see that package pip refuses the lock ("must have their versions pinned"),
    # and running the installer again changes nothing. Measured on the phone with a plain venv.
    "$MCP_PYTHON" -c 'import cryptography' >/dev/null 2>&1 \
        || { say "MCP SDK: $MCP_PYTHON does not see the cryptography package that pkg installed for the Python of Termux. A virtual environment sees it when it was made with --system-site-packages; make this one again that way, or run the bridge with the Python of Termux"; return 1; }
    local scratch="$HOME/.cache/arena-mcp-build"
    mkdir -p "$scratch/tmp" "$scratch/cargo" || return 1
    local status=0
    TMPDIR="$scratch/tmp" CARGO_TARGET_DIR="$scratch/cargo" \
        "$MCP_PYTHON" -m pip install --quiet --require-hashes -r "$MCP_LOCK" || status=$?
    rm -rf "$scratch"
    [[ "$status" -eq 0 ]] || return "$status"
    # Asked, not assumed: the SDK is called installed when the interpreter that got it can load it.
    # `mcp.server`, not `mcp`: the release has a directory named `mcp`, and from the checkout a plain
    # `import mcp` finds that directory and succeeds without any SDK (seen on the phone).
    "$MCP_PYTHON" -c 'import mcp.server' >/dev/null 2>&1 \
        || { say "MCP SDK: pip finished without an error, but $MCP_PYTHON cannot import the SDK"; return 1; }
}
if [[ "${ARENA_LITE:-0}" = "1" ]]; then
    say "MCP SDK: skipped (ARENA_LITE=1); unless this Python already has the SDK, /mcp and /sse answer 503. The rest of the bridge works."
elif install_mcp_sdk; then
    say "MCP SDK: installed and hash-verified"
else
    say "MCP SDK: not installed by this run; unless this Python already has the SDK, /mcp and /sse answer 503. The rest of the bridge works. The lines above say why; run this installer again once that is dealt with."
fi

# ---------------------------------------------------------------- token
TOKEN_FILE="$BRIDGE_DIR/token.txt"
if [ -f "$TOKEN_FILE" ]; then
    say "Reusing existing token: $TOKEN_FILE"
else
    say "Generating a token…"
    "$MCP_PYTHON" -c "import secrets; print('qaz_' + secrets.token_urlsafe(32))" > "$TOKEN_FILE"
    chmod 600 "$TOKEN_FILE"
fi

# ------------------------------------------------------------ self-test
# "Green != works": prove the thing imports on THIS device before
# claiming success, rather than trusting that the install steps passed.
say "Verifying the bridge imports on this device…"
"$MCP_PYTHON" - <<'PY' || die "the bridge does not import here; see the traceback above"
import sys
sys.path.insert(0, ".")
import unified_bridge  # noqa: F401
from arena import hostplatform as hp
info = hp.describe()
assert info["class"] == "android", f"host misdetected as {info['class']!r}"
assert info["role"] == "on-device", f"role is {info['role']!r}, expected on-device"
print(f"    host class : {info['class']}")
print(f"    role       : {info['role']}")
print(f"    termux     : {info['termux']}")
print(f"    prefix     : {info['termux_prefix']}")
PY

say "Import check passed."

# ------------------------------------------------------------------ run
# Printed to be pasted into a shell: the interpreter and the token file are written as one word each,
# so a path with a space or a `$` in it reaches the shell whole.
BASE_CMD="$(printf '%q' "$MCP_PYTHON") unified_bridge.py serve --port 8765 --token-file $(printf '%q' "$TOKEN_FILE") --profile cautious"
RUN_CMD="$BASE_CMD --bind 127.0.0.1"

cat <<EOF

  Installed in: $BRIDGE_DIR
  Token file  : $TOKEN_FILE

  Start it:
      cd $BRIDGE_DIR
      $RUN_CMD

  Reach it from another machine WITHOUT exposing it to the local
  network -- install Tailscale on the phone, then:

      $BASE_CMD --bind \$(ifconfig tailscale0 2>/dev/null | awk '/inet /{print \$2}')

  Do NOT use --bind 0.0.0.0 on public Wi-Fi. A phone roams between
  untrusted networks, and an owner-shell bridge on every interface is
  a shell handed to whoever else is on that network.

  Keep it alive when the screen locks:
      termux-wake-lock

EOF

if [ "$START_NOW" -eq 1 ]; then
    say "Starting the bridge…"
    # The words of RUN_CMD, each as one argument: a path with a space in it stays one word.
    exec "$MCP_PYTHON" unified_bridge.py serve --port 8765 --token-file "$TOKEN_FILE" --profile cautious --bind 127.0.0.1
fi
