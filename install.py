"""Make Houdini start the bridge by itself.

    python install.py              install into every Houdini prefs folder found
    python install.py --uninstall  remove it again
    python install.py --dry-run    show what would change

Writes one small package file, houdini_bridge.json, into the `packages`
folder of each Houdini 20.5+ preferences folder. The package adds this repo's
`houdini` folder to the Houdini path, and Houdini then runs the uiready.py
there in graphical sessions. Nothing is written inside the Houdini installs.

Re-run after installing a new Houdini version (it gets a new prefs folder)
or after moving this repo.
"""
import argparse
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PACKAGE_NAME = "houdini_bridge.json"
MINIMUM = (20, 5)  # uiready.py does not exist before 20.5


def documents_folder():
    if os.name == "nt":
        import winreg
        try:
            key = winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders")
            with key:
                return os.path.expandvars(winreg.QueryValueEx(key, "Personal")[0])
        except OSError:
            pass
    return os.path.join(os.path.expanduser("~"), "Documents")


def prefs_folders(roots=None):
    """Houdini prefs folders, newest first. Houdini uses <Documents>/houdiniX.Y
    on Windows, or <HOME>/houdiniX.Y when HOME is set (as it is in Git Bash).
    Only macOS leaves out the "houdini" prefix, inside a folder of its own."""
    mac = os.path.expanduser("~/Library/Preferences/houdini")
    if roots is None:
        roots = [documents_folder(), os.path.expanduser("~")]
        if sys.platform == "darwin":
            roots.append(mac)
    found = {}
    for root in roots:
        try:
            names = os.listdir(root)
        except OSError:
            continue
        for name in names:
            match = re.fullmatch(r"(\d+)\.(\d+)" if root == mac else r"houdini(\d+)\.(\d+)", name)
            path = os.path.join(root, name)
            if match and os.path.isdir(path):
                found[os.path.normcase(os.path.abspath(path))] = (
                    (int(match.group(1)), int(match.group(2))), path)
    return sorted(found.values(), reverse=True)


def main(argv=None, roots=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--uninstall", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    houdini_path = os.path.join(HERE, "houdini").replace("\\", "/")
    package = json.dumps({"hpath": houdini_path}, indent=4) + "\n"
    started_by = sorted(name for name in os.listdir(os.path.join(HERE, "houdini"))
                        if re.fullmatch(r"python3\.\d+libs", name))
    would = "would " if args.dry_run else ""

    folders = prefs_folders(roots)
    if not folders:
        print("No Houdini preferences folders found.")
        return 1
    for version, folder in folders:
        target = os.path.join(folder, "packages", PACKAGE_NAME)
        if version < MINIMUM:
            print("skip      %s (Houdini %d.%d has no uiready.py)" % (folder, *version))
            continue
        if args.uninstall:
            if os.path.exists(target):
                if not args.dry_run:
                    os.remove(target)
                print("%sremove  %s" % (would, target))
            continue
        if not args.dry_run:
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, "w", encoding="utf-8") as f:
                f.write(package)
        print("%swrite   %s" % (would, target))
    if not args.uninstall:
        print("\nHoudini path entry: %s" % houdini_path)
        print("Auto-start scripts exist for: %s" % ", ".join(started_by))
        print("Restart Houdini. Then `python hou_send.py --list` should show the session.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
