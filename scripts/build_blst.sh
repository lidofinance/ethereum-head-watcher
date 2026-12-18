#!/bin/sh
# Builds the blst Python bindings from vendor/blst and installs `blst.py` and the compiled extension
# into the site-packages of the active Python, so `import blst` works like any other dependency.
# Needs `swig` and a C++ compiler.
set -eu

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
BINDINGS_DIR="$ROOT_DIR/vendor/blst/bindings/python"

if [ ! -f "$BINDINGS_DIR/run.me" ]; then
    echo "vendor/blst is empty. Run: git submodule update --init" >&2
    exit 1
fi

# CFLAGS from the environment replaces the defaults of build.sh, -fPIC among them; an argument is appended either way.
# __BLST_PORTABLE__ picks the instruction set at runtime; without it a build on a CPU with ADX
# dies with SIGILL on one without.
python3 "$BINDINGS_DIR/run.me" -fPIC -D__BLST_PORTABLE__

PURELIB="$(python3 -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')"
PLATLIB="$(python3 -c 'import sysconfig; print(sysconfig.get_paths()["platlib"])')"
cp "$BINDINGS_DIR"/blst.py "$PURELIB/"
cp "$BINDINGS_DIR"/_blst.*.so "$PLATLIB/"

echo "Installed blst into $PLATLIB"
