#!/data/data/com.termux/files/usr/bin/bash
#
# One command. Everything.
#
#   curl -fsSL https://raw.githubusercontent.com/IvanSkainet/arena-agent/master/scripts/bootstrap_android.sh | bash
#
# Why this exists
# ---------------
#
# The previous instructions were: install unzip, make a directory, find
# the zip you downloaded in a browser, unzip it with the right
# --strip-components, then run a second script. The operator's verdict
# was blunt and correct: *"not everyone will climb into Termux to get
# who-knows-what."* Seven manual steps is not an install, it is a
# developer workflow.
#
# This does the whole thing: packages, download, verify, unpack,
# dependencies, self-test, autostart, and it leaves the bridge running
# with its URL and token on screen.
#
# What it deliberately keeps
# --------------------------
#
#   * SHA-256 verification of the release archive against the digest
#     GitHub reports. An install that skips this is a remote-code
#     execution channel with extra steps.
#   * Hash-pinned dependencies (--require-hashes), optional extras in a
#     separate pip run so psutil -- which cannot build on Android at all
#     -- can fail without taking the install with it.
#   * Loopback bind by default. A phone roams between untrusted
#     networks. The access profile starts `cautious` and there is now a
#     button in the Dashboard to widen it.
#
set -euo pipefail

REPO="IvanSkainet/arena-agent"
BRIDGE_DIR="${ARENA_BRIDGE_DIR:-$HOME/arena-bridge}"
PORT="${ARENA_PORT:-8765}"

say()  { printf '\033[1;36m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m !\033[0m %s\n' "$*"; }
die()  { printf '\033[1;31mERROR:\033[0m %s\n' "$*" >&2; exit 1; }

# ---------------------------------------------------------------- checks
[ -n "${PREFIX:-}" ] && [ -d "$PREFIX" ] \
    || die "PREFIX is not set. Run this inside Termux."
case "$PREFIX" in
    *com.termux*) ;;
    *) die "PREFIX=$PREFIX does not look like Termux." ;;
esac
[ -n "${ANDROID_ROOT:-}" ] || die "ANDROID_ROOT unset -- this is not Android."

say "Termux detected."

# ------------------------------------------------------------- packages
say "Installing python…"
pkg install -y python >/dev/null 2>&1 \
    || die "pkg install failed. Run 'pkg update' first, then retry."

# --------------------------------------------------------------- fetch
# Python rather than curl+unzip: it is already required, it gives real
# error messages, and it removes two package dependencies from the
# critical path.
mkdir -p "$BRIDGE_DIR"
say "Downloading the latest release…"
python3 - "$REPO" "$BRIDGE_DIR" <<'PY' || die "download or verification failed"
import hashlib
import io
import json
import sys
import urllib.request
import zipfile
from pathlib import Path

repo, target = sys.argv[1], Path(sys.argv[2])


def fetch(url, accept="application/vnd.github+json"):
    request = urllib.request.Request(url, headers={
        "Accept": accept,
        "User-Agent": "arena-bootstrap",
    })
    return urllib.request.urlopen(request, timeout=300)


release = json.load(fetch(f"https://api.github.com/repos/{repo}/releases/latest"))
tag = release["tag_name"]
asset = next((a for a in release["assets"]
              if a["name"] == f"arena-agent-{tag}.zip"), None)
if asset is None:
    asset = next((a for a in release["assets"]
                  if a["name"].endswith(".zip")), None)
if asset is None:
    print("no zip asset in the latest release", file=sys.stderr)
    raise SystemExit(1)

print(f"    release  : {tag}")
print(f"    asset    : {asset['name']} ({asset['size']} bytes)")

blob = fetch(asset["browser_download_url"], accept="application/octet-stream").read()
digest = hashlib.sha256(blob).hexdigest()
print(f"    sha256   : {digest}")

# GitHub reports the digest it stored. Comparing against it turns a
# silent corrupt/substituted download into a hard stop.
declared = (asset.get("digest") or "").replace("sha256:", "")
if declared and declared != digest:
    print(f"DIGEST MISMATCH: GitHub says {declared}", file=sys.stderr)
    raise SystemExit(1)
if declared:
    print("    verified : matches the digest GitHub reports")
else:
    print("    verified : GitHub reported no digest for this asset")

if len(blob) != asset["size"]:
    print(f"SIZE MISMATCH: got {len(blob)}, expected {asset['size']}",
          file=sys.stderr)
    raise SystemExit(1)

# Unpack, stripping the leading arena-bridge/ component. Refuse any
# member that would escape the target directory -- a zip is untrusted
# input even when it came from our own release.
target.mkdir(parents=True, exist_ok=True)
resolved_target = target.resolve()
with zipfile.ZipFile(io.BytesIO(blob)) as archive:
    for member in archive.infolist():
        name = member.filename
        parts = name.split("/", 1)
        if len(parts) != 2 or not parts[1]:
            continue
        destination = (target / parts[1]).resolve()
        if not str(destination).startswith(str(resolved_target)):
            print(f"refusing path traversal in archive: {name}", file=sys.stderr)
            raise SystemExit(1)
        if member.is_dir():
            destination.mkdir(parents=True, exist_ok=True)
            continue
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(archive.read(member))

print(f"    unpacked : {target}")
PY

cd "$BRIDGE_DIR"
[ -f unified_bridge.py ] || die "release did not contain unified_bridge.py"

# The interpreter of the bridge. Everything below uses this one: the pinned
# dependencies and the SDK are installed into it, the import check runs in
# it, and the autostart hook and the start below run it. The default is the
# `python3` on PATH; ARENA_MCP_PYTHON names another. pip is always its
# `-m pip`, never the `pip` on PATH: on the phone that one belonged to
# another venv than `python3` did, and the SDK went there (#790 review).
MCP_PYTHON="${ARENA_MCP_PYTHON:-python3}"
command -v "$MCP_PYTHON" >/dev/null 2>&1 \
    || die "ARENA_MCP_PYTHON=$MCP_PYTHON is not a program that can be run"
# The floor of this release (requires-python in pyproject.toml). The desktop
# installers refuse an older interpreter, and so does this one: the pinned
# packages below are locked for Python 3.11 and newer.
"$MCP_PYTHON" -c 'import sys; raise SystemExit(sys.version_info < (3, 11))' \
    || die "this release needs Python 3.11 or newer, and $MCP_PYTHON is $("$MCP_PYTHON" -V 2>&1)"

# -------------------------------------------------------- dependencies
REQUIREMENTS="$BRIDGE_DIR/scripts/requirements-termux.txt"
[ -f "$REQUIREMENTS" ] || die "release is missing $REQUIREMENTS"

say "Installing pinned dependencies (hash-verified)…"
if ! "$MCP_PYTHON" -m pip install --quiet --require-hashes -r "$REQUIREMENTS"; then
    say "Wheels unavailable -- installing build tools and retrying."
    pkg install -y clang libffi openssl >/dev/null 2>&1 || true
    "$MCP_PYTHON" -m pip install --quiet --require-hashes -r "$REQUIREMENTS" \
        || die "dependency install failed. If pip reported a HASH MISMATCH,
do NOT work around it -- that is the check doing its job."
fi

OPTIONAL="$BRIDGE_DIR/scripts/requirements-termux-optional.txt"
if [ -f "$OPTIONAL" ] \
   && "$MCP_PYTHON" -m pip install --quiet --require-hashes -r "$OPTIONAL" >/dev/null 2>&1; then
    say "psutil: installed (richer metrics)"
else
    say "psutil: unavailable on Android, continuing (metrics degrade)"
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

# --------------------------------------------------------------- token
TOKEN_FILE="$BRIDGE_DIR/token.txt"
if [ ! -f "$TOKEN_FILE" ]; then
    "$MCP_PYTHON" -c "import secrets; print('qaz_' + secrets.token_urlsafe(32))" > "$TOKEN_FILE"
    chmod 600 "$TOKEN_FILE"
fi
TOKEN="$(cat "$TOKEN_FILE")"

# ------------------------------------------------------------ self-test
# "Green != works": prove it imports on THIS device before claiming
# success, rather than trusting that the steps above passed.
say "Verifying the bridge imports on this device…"
"$MCP_PYTHON" - <<'PY' || die "the bridge does not import here; see the traceback above"
import sys
sys.path.insert(0, ".")
import unified_bridge  # noqa: F401
from arena import hostplatform as hp
info = hp.describe()
assert info["class"] == "android", f"host misdetected as {info['class']!r}"
assert info["role"] == "on-device", f"role is {info['role']!r}"
print(f"    host  : {info['class']} / {info['role']}")
PY

# ----------------------------------------------------------- autostart
# termux-boot runs anything in ~/.termux/boot on device boot, if the
# Termux:Boot app is installed. Write the hook either way: installing
# the app later then Just Works, and an unused script costs nothing.
BOOT_DIR="$HOME/.termux/boot"
mkdir -p "$BOOT_DIR"
# The hook runs at boot, with another PATH and from another directory, and its text is read by a shell
# once more. So it gets the interpreter by its absolute path, written as one shell word: a name that
# was found through PATH, a path with a space and a path with a `$` in it all start the same program
# then. The path is the one found, not what a link in it points to: the `bin/python` of a venv is a
# link, and following it would leave the venv.
# >>> boot interpreter (tests/test_install_termux_mcp_790.py runs this block)
MCP_PYTHON_PATH="$(command -v "$MCP_PYTHON")"
case "$MCP_PYTHON_PATH" in /*) ;; *) MCP_PYTHON_PATH="$PWD/$MCP_PYTHON_PATH" ;; esac
MCP_PYTHON_WORD="$(printf '%q' "$MCP_PYTHON_PATH")"
# <<< boot interpreter
cat > "$BOOT_DIR/arena-bridge.sh" <<BOOTEOF
#!/data/data/com.termux/files/usr/bin/sh
# Auto-start the Arena bridge at boot.
#
# Refuse to start a second copy. v4.169.18: after an in-place update the
# old process was still holding the port, this script exec'd anyway, and
# aiohttp died with "[errno 98] address already in use" -- into a log
# nobody reads, leaving a phone that looked started and served nothing.
# Exiting 0 on "already running" is correct: the bridge IS up.
# The check runs in the interpreter that would start the bridge. 0: the port answers. 3: it does not.
# Anything else: the check itself could not run, and that is not taken for a free port. 1 is among
# those on purpose: it is what Python exits with after an exception, a port number out of range included.
$MCP_PYTHON_WORD -c "import socket,sys; s=socket.socket(); sys.exit(0 if s.connect_ex(('127.0.0.1', $PORT))==0 else 3)" 2>/dev/null
case \$? in
    0) echo "arena-bridge: port $PORT is already serving; not starting a second copy"; exit 0 ;;
    3) ;;
    *) echo "arena-bridge: the port check could not run; not starting the bridge" >&2; exit 1 ;;
esac
termux-wake-lock
cd "$BRIDGE_DIR" || exit 1
exec $MCP_PYTHON_WORD unified_bridge.py serve --port $PORT \\
    --token-file "$TOKEN_FILE" --profile cautious --bind 127.0.0.1
BOOTEOF
chmod +x "$BOOT_DIR/arena-bridge.sh"

if pm path ai.arena.bridge >/dev/null 2>&1; then
    say "Autostart: enabled (the Arena Bridge app is installed)."
elif [ -d /data/data/com.termux.boot ] || pm path com.termux.boot >/dev/null 2>&1; then
    say "Autostart: enabled (Termux:Boot found)."
else
    warn "Autostart hook written, but nothing will run it at boot."
    warn "Install arena-bridge.apk from the release page -- it carries its"
    warn "own boot receiver and the battery exemption HyperOS needs."
fi

# ---------------------------------------------------------------- run
termux-wake-lock >/dev/null 2>&1 || true
say "Starting the bridge…"
nohup "$MCP_PYTHON" unified_bridge.py serve --port "$PORT" \
    --token-file "$TOKEN_FILE" --profile cautious --bind 127.0.0.1 \
    > "$BRIDGE_DIR/bridge.log" 2>&1 &

# Wait for it to actually answer rather than printing "started" and
# hoping. Reporting success for a process that died two seconds later is
# the failure this whole project keeps guarding against.
for _ in $(seq 1 30); do
    sleep 1
    if python3 - "$PORT" "$TOKEN" <<'PY' >/dev/null 2>&1
import json, sys, urllib.request
port, token = sys.argv[1], sys.argv[2]
request = urllib.request.Request(
    f"http://127.0.0.1:{port}/v1/version",
    headers={"Authorization": f"Bearer {token}"})
json.load(urllib.request.urlopen(request, timeout=5))
PY
    then
        cat <<EOF

  ────────────────────────────────────────────────────────────
   Arena Bridge is running on this phone.

   Dashboard:  http://127.0.0.1:$PORT/gui?token=$TOKEN
   Token:      $TOKEN

   Open that link in your browser -- the full Dashboard works
   there, the same one the desktop has.

   Access profile starts restricted. To allow any command,
   use the "Enable full shell" button in Settings.

   Stop it:    pkill -f unified_bridge
   Logs:       tail -f $BRIDGE_DIR/bridge.log
  ────────────────────────────────────────────────────────────

EOF
        exit 0
    fi
done

die "the bridge did not answer within 30s. Last log lines:
$(tail -n 15 "$BRIDGE_DIR/bridge.log" 2>/dev/null)"
