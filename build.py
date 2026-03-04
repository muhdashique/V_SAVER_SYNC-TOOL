"""
build.py — Builds vsaver into a standalone Windows executable.

Usage:
    python build.py
    python build.py --clean

Output:
    dist/vsaver/vsaver.exe    <- give to client
    dist/vsaver/config.json   <- edit client_id + dsn, then give to client

    Full config is bundled INSIDE the exe as config.json (hidden from client).
"""

import os, sys, shutil, subprocess, json
from pathlib import Path

BASE_DIR  = Path(__file__).parent
DIST_DIR  = BASE_DIR / "dist" / "vsaver"
BUILD_DIR = BASE_DIR / "build"
APP_NAME  = "vsaver"
ENTRY     = BASE_DIR / "sync_app.py"

INTERNAL_CONFIG = BASE_DIR / "config.json"


def check_pyinstaller():
    try:
        import PyInstaller
        print(f"PyInstaller {PyInstaller.__version__} found.")
    except ImportError:
        print("Installing PyInstaller...")
        subprocess.check_call([sys.executable, "-m", "pip", "install", "pyinstaller"])


def check_deps():
    pkgs = []
    for pkg, imp in [("pystray","pystray"),("pillow","PIL"),("requests","requests")]:
        try:
            __import__(imp)
        except ImportError:
            pkgs.append(pkg)
    if pkgs:
        print(f"Installing: {', '.join(pkgs)}")
        subprocess.check_call([sys.executable, "-m", "pip", "install"] + pkgs)
    else:
        print("All dependencies found.")


def clean():
    for d in [DIST_DIR.parent, BUILD_DIR]:
        if d.exists():
            shutil.rmtree(d)
            print(f"Cleaned: {d}")


def build():
    print(f"\nBuilding {APP_NAME}.exe...")

    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--onefile",
        "--noconsole",
        "--name",      APP_NAME,
        "--distpath",  str(DIST_DIR.parent),
        "--workpath",  str(BUILD_DIR),
        "--specpath",  str(BUILD_DIR),
        "--hidden-import", "pyodbc",
        "--hidden-import", "requests",
        "--hidden-import", "pystray",
        "--hidden-import", "PIL",
        "--hidden-import", "PIL.Image",
        "--hidden-import", "PIL.ImageDraw",
        "--hidden-import", "PIL.ImageTk",
        "--hidden-import", "tkinter",
        "--hidden-import", "tkinter.ttk",
    ]

    if INTERNAL_CONFIG.exists():
        cmd += ["--add-data", f"{INTERNAL_CONFIG}{os.pathsep}."]
        print(f"  Bundling (hidden inside exe): config.json")
    else:
        print("WARNING: config.json not found!")
        sys.exit(1)

    for asset in ["vcare_icon.png", "vcare_icon_clean.png", "imc_logo_white.png"]:
        asset_path = BASE_DIR / asset
        if asset_path.exists():
            cmd += ["--add-data", f"{asset_path}{os.pathsep}."]
            print(f"  Bundling asset: {asset}")

    ico_path = BASE_DIR / "vcare.ico"
    if ico_path.exists():
        cmd += ["--icon", str(ico_path)]
        print(f"  Using icon: vcare.ico")
    else:
        print("  No .ico file found — using default PyInstaller icon.")

    cmd.append(str(ENTRY))

    result = subprocess.run(cmd, cwd=str(BASE_DIR))
    if result.returncode != 0:
        print("Build FAILED.")
        sys.exit(1)
    print("Build successful!")

    exe_src = BASE_DIR / "dist" / f"{APP_NAME}.exe"
    exe_dst = DIST_DIR / f"{APP_NAME}.exe"
    DIST_DIR.mkdir(parents=True, exist_ok=True)

    if exe_dst.exists():
        try:
            exe_dst.unlink()
            print(f"  Removed old {APP_NAME}.exe")
        except PermissionError:
            print(
                f"\nERROR: Cannot overwrite {exe_dst}\n"
                f"  The file is in use — please close vsaver.exe and try again.\n"
            )
            sys.exit(1)

    if exe_src.exists():
        shutil.move(str(exe_src), str(exe_dst))
        print(f"Moved {APP_NAME}.exe -> {exe_dst}")

    # Remove leftover config.json from dist/vsaver/ (it's inside the exe)
    leftover = DIST_DIR / "config.json"
    if leftover.exists():
        leftover.unlink()


def generate_client_config():
    """Generate a blank config.json template for the client."""
    DIST_DIR.mkdir(parents=True, exist_ok=True)
    dest = DIST_DIR / "config.json"
    data = {
        "client_id": "",
        "dsn": ""
    }
    dest.write_text(json.dumps(data, indent=4) + "\n")
    print(f"config.json (client template) -> {dest}")


def print_summary():
    exe = DIST_DIR / f"{APP_NAME}.exe"
    print("\n" + "=" * 60)
    print("  vsaver BUILD COMPLETE")
    print("=" * 60)
    print(f"  Folder     : {DIST_DIR}")
    print(f"  Executable : {exe}")
    print()
    print("  BEFORE SENDING TO CLIENT:")
    print(f"  Edit {DIST_DIR / 'config.json'}")
    print('    "client_id" : set the client unique ID')
    print('    "dsn"       : set the client DSN name')
    print()
    print("  GIVE CLIENT (2 files only):")
    print("  * vsaver.exe")
    print("  * config.json")
    print()
    print("  HOW CLIENT USES IT:")
    print("  * Double-click vsaver.exe  -> opens window + tray icon")
    print("  * vsaver.exe --minimized   -> starts hidden in tray")
    print("=" * 60)


if __name__ == "__main__":
    import argparse
    p = argparse.ArgumentParser()
    p.add_argument("--clean", action="store_true")
    args = p.parse_args()
    check_pyinstaller()
    check_deps()
    if args.clean:
        clean()
    build()
    generate_client_config()
    print_summary()