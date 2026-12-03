#!/bin/bash
# Build the macOS pilot app and its .dmg: build/dist/Note Generator.app and
# build/Note-Generator-<version>.dmg.
#
# Pilot build: signed ad hoc, not notarized. On first open the clinic approves it
# once in System Settings > Privacy & Security > Open Anyway (see README).
#
#   ./build_mac.sh
#   PYTHON=/path/to/python3.14 ./build_mac.sh
#
# Needs python.org Python 3.14 (Apple Silicon), Xcode command line tools and
# internet access for the packages and the pinned llama.cpp release.
set -euo pipefail

cd "$(dirname "$0")"
ROOT="$PWD"
PYTHON="${PYTHON:-/Library/Frameworks/Python.framework/Versions/3.14/bin/python3.14}"
VERSION="${NOTE_APP_VERSION:-0.1.0}"
export NOTE_APP_VERSION="$VERSION"

# The pinned llama.cpp release (README step 1 and DESKTOP_APP_PLAN.md section 8).
LLAMA_BUILD="b12359"
LLAMA_ARCHIVE="llama-${LLAMA_BUILD}-bin-macos-arm64.tar.gz"
LLAMA_URL="https://github.com/ggml-org/llama.cpp/releases/download/${LLAMA_BUILD}/${LLAMA_ARCHIVE}"
LLAMA_SHA256="82b00abc740160e1b9980e6cc79c117345fa34af058c80e6c0a69aa8ddccde75"
# Only these engine files go in the app: the server and the libraries it loads.
# llama-connect, ggml-rpc-server and the other tools in the archive are left out.
ENGINE_FILES=(
  llama-server
  libllama-server-impl.dylib
  libllama-common.1.dylib
  libmtmd.1.dylib
  libllama.1.dylib
  libggml.1.dylib
  libggml-base.1.dylib
  libggml-cpu.1.dylib
  libggml-blas.1.dylib
  libggml-metal.1.dylib
  libggml-rpc.1.dylib
)

BUILD="$ROOT/build"
VENV="$BUILD/venv"
CACHE="$BUILD/cache"
DIST="$BUILD/dist"
APP="$DIST/Note Generator.app"
ENGINE_DIR="$APP/Contents/Frameworks/llama"
DMG="$BUILD/Note-Generator-${VERSION}.dmg"

say() { printf '\n== %s\n' "$*"; }
fail() { printf 'BUILD FAILED: %s\n' "$*" >&2; exit 1; }

[ "$(uname -s)" = Darwin ] && [ "$(uname -m)" = arm64 ] || fail "build on an Apple Silicon Mac"
[ -x "$PYTHON" ] || fail "no Python at $PYTHON (install python.org 3.14, or set PYTHON)"
"$PYTHON" -c 'import sys; sys.exit(sys.version_info[:2] != (3, 14))' || fail "$PYTHON is not Python 3.14"
case "$("$PYTHON" -c 'import sys; print(sys.base_prefix)')" in
  /Library/Frameworks/Python.framework/*) ;;
  *) fail "$PYTHON is not the python.org framework build" ;;
esac

say "Python environment"
# Reuse build/venv only if it was made from this same python.org 3.14.
if [ ! -x "$VENV/bin/python" ] || [ "$("$VENV/bin/python" -c 'import sys; print(sys.base_prefix)' 2>/dev/null)" \
    != "$("$PYTHON" -c 'import sys; print(sys.base_prefix)')" ]; then
  rm -rf "$VENV"
  "$PYTHON" -m venv "$VENV"
fi
"$VENV/bin/python" -m pip install --quiet --disable-pip-version-check -r requirements.txt -r requirements-build.txt

say "Tests"
"$VENV/bin/python" -m unittest -q

say "llama.cpp $LLAMA_BUILD"
mkdir -p "$CACHE"
if [ ! -f "$CACHE/$LLAMA_ARCHIVE" ]; then
  curl --fail --location --proto '=https' --tlsv1.2 --silent --show-error \
    --output "$CACHE/$LLAMA_ARCHIVE.part" "$LLAMA_URL"
  mv "$CACHE/$LLAMA_ARCHIVE.part" "$CACHE/$LLAMA_ARCHIVE"
fi
echo "$LLAMA_SHA256  $CACHE/$LLAMA_ARCHIVE" | shasum -a 256 -c - >/dev/null \
  || { rm -f "$CACHE/$LLAMA_ARCHIVE"; fail "the llama.cpp archive did not match its SHA-256; deleted it"; }
LLAMA_SRC="$CACHE/llama-$LLAMA_BUILD"
rm -rf "$LLAMA_SRC"
mkdir -p "$LLAMA_SRC"
tar -xzf "$CACHE/$LLAMA_ARCHIVE" -C "$LLAMA_SRC" --strip-components 1

say "PyInstaller"
rm -rf "$DIST" "$BUILD/work"
"$VENV/bin/python" -m PyInstaller note_generator.spec --noconfirm --clean \
  --distpath "$DIST" --workpath "$BUILD/work" --log-level WARN

say "Engine into the bundle"
mkdir -p "$ENGINE_DIR"
for name in "${ENGINE_FILES[@]}"; do
  # cp -L: the archive's libraries are symlink chains; copy one real file per name.
  cp -L "$LLAMA_SRC/$name" "$ENGINE_DIR/$name"
done
cp "$LLAMA_SRC/LICENSE" "$APP/Contents/Resources/llama.cpp-LICENSE"
chmod 755 "$ENGINE_DIR/llama-server"

say "Ad hoc signature"
# Inner code first, then the bundle, so the bundle's seal covers the engine.
for file in "$ENGINE_DIR"/*; do
  codesign --force --sign - --timestamp=none "$file"
done
codesign --force --sign - --timestamp=none "$APP"
codesign --verify --deep --strict "$APP"

say "Checks"
# 1. Only the allowlisted engine files are present.
extra="$(cd "$ENGINE_DIR" && ls | sort | comm -23 - <(printf '%s\n' "${ENGINE_FILES[@]}" | sort))"
[ -z "$extra" ] || fail "unexpected engine files: $extra"
for tool in llama-connect ggml-rpc-server llama-cli ggml-metal-tuning; do
  [ -z "$(find "$APP" -name "$tool")" ] || fail "$tool is in the app"
done
# 2. Every Mach-O loads only system libraries or files inside the bundle,
#    and needs no macOS newer than the app's minimum. The lists are built first,
#    so a failing find or otool stops the build instead of checking nothing.
find "$APP" -type f > "$BUILD/files.txt"
macho=()
while IFS= read -r file; do
  kind="$(file -b "$file")"
  case "$kind" in *Mach-O*) macho+=("$file") ;; esac
done < "$BUILD/files.txt"
# PyInstaller's Python runtime and extension modules plus the 11 engine files.
[ "${#macho[@]}" -ge 40 ] || fail "only ${#macho[@]} Mach-O files found; the check would prove nothing"
bad=0
for file in "${macho[@]}"; do
  libs="$(otool -L "$file")"
  for lib in $(printf '%s\n' "$libs" | tail -n +2 | awk '{print $1}'); do
    case "$lib" in
      /usr/lib/*|/System/*|@loader_path/*|@executable_path/*) ;;
      @rpath/*)
        # Engine libraries are found through @loader_path: the file must be beside it.
        if [ "$(dirname "$file")" = "$ENGINE_DIR" ] && [ ! -f "$ENGINE_DIR/${lib#@rpath/}" ]; then
          echo "  $file loads $lib, which is not in the engine folder"; bad=1
        fi ;;
      *) echo "  $file loads $lib"; bad=1 ;;
    esac
  done
  loads="$(otool -l "$file")"
  minos="$(printf '%s\n' "$loads" | awk '/LC_BUILD_VERSION/{f=1} f&&/minos/{print $2; exit}')"
  if [ -z "$minos" ]; then
    echo "  $file has no LC_BUILD_VERSION minimum macOS"; bad=1
  elif [ "$(printf '%s\n13.3\n' "$minos" | sort -V | tail -1)" != 13.3 ]; then
    echo "  $file needs macOS $minos"; bad=1
  fi
done
[ "$bad" = 0 ] || fail "library or macOS version problems (above)"
echo "checked ${#macho[@]} Mach-O files"
# 3. The engine resolves its libraries from its own folder.
rpaths="$(otool -l "$ENGINE_DIR/llama-server")"
case "$rpaths" in
  *"path @loader_path (offset"*) ;;
  *) fail "llama-server lost its @loader_path rpath" ;;
esac
# 4. The data the app reads at run time is in the bundle.
for data in web/index.html certifi/cacert.pem licenses/Apache-2.0.txt; do
  [ -s "$APP/Contents/Resources/$data" ] || fail "$data is missing from the app"
done

say "Disk image"
STAGE="$BUILD/dmg"
rm -rf "$STAGE" "$DMG"
mkdir -p "$STAGE"
cp -R "$APP" "$STAGE/"
ln -s /Applications "$STAGE/Applications"
hdiutil create -quiet -volname "Note Generator" -srcfolder "$STAGE" -fs HFS+ -format UDZO "$DMG"
rm -rf "$STAGE"

du -sh "$APP" "$DMG"
echo
echo "Built: $DMG"
