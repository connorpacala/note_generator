# PyInstaller spec for the macOS app. Run it through build_mac.sh, not directly:
# the script also adds the llama.cpp engine to the bundle, signs it and checks it.
#
# The engine is copied in by build_mac.sh after PyInstaller runs, not listed here
# as binaries. PyInstaller would otherwise follow llama-server's libraries, copy
# them a second time to the bundle's top folder and rewrite their load paths.

import os

APP_NAME = "Note Generator"
BUNDLE_ID = "local.notegenerator.app"
VERSION = os.environ.get("NOTE_APP_VERSION", "0.1.0")

a = Analysis(
    ["app.py"],
    pathex=[],
    binaries=[],
    datas=[
        ("web/index.html", "web"),
        # The pinned models' license (Mistral AI, Apache 2.0); see models.py.
        ("licenses/Apache-2.0.txt", "licenses"),
    ],
    hiddenimports=[],
    hookspath=[],
    runtime_hooks=[],
    # Nothing here is used by the app. The CLI (main.py) stays, because app.py imports it.
    excludes=["tkinter", "unittest", "pydoc", "test", "stub_llama_server"],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name=APP_NAME,
    debug=False,
    strip=False,
    upx=False,
    console=False,
    # Finder must not pass a file-open event as arguments: app.main() refuses arguments.
    argv_emulation=False,
    target_arch="arm64",
    codesign_identity=None,
    entitlements_file=None,
)
coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False, name=APP_NAME)
app = BUNDLE(
    coll,
    name=APP_NAME + ".app",
    bundle_identifier=BUNDLE_ID,
    version=VERSION,
    info_plist={
        "CFBundleName": APP_NAME,
        "CFBundleDisplayName": APP_NAME,
        "CFBundleShortVersionString": VERSION,
        "CFBundleVersion": VERSION,
        # The llama.cpp release binaries need macOS 13.3.
        "LSMinimumSystemVersion": "13.3",
        "LSArchitecturePriority": ["arm64"],
        "NSHighResolutionCapable": True,
        "NSHumanReadableCopyright": "For a one-clinic pilot. Not notarized.",
    },
)
