"""Stage privately; switch only after a successful live read-only canary."""

import argparse
import fcntl
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = Path.home() / "Library/Application Support/OFCTL"
RELEASES = ROOT / "releases"
CURRENT = ROOT / "current"
STABLE = ROOT / "stable"
CONFIG = Path.home() / ".config/ofctl"
LAUNCHER = Path.home() / "bin/ofctl"
RUN = 'import sys,runpy; sys.path.insert(0,sys.argv.pop(1)); runpy.run_module("ofctl",run_name="__main__")'


def checked(target):
    if (target.parent != RELEASES or target.resolve(strict=True) != target
            or not (target / "ofctl/__main__.py").is_file()
            or any(p.is_symlink() for p in target.rglob("*"))):
        raise SystemExit("Invalid OFCTL release")
    return target


def probe(target):
    with tempfile.TemporaryDirectory(dir=ROOT) as state:
        result = subprocess.run(
            [sys.executable, "-I", "-B", "-c", RUN, str(checked(target)), "doctor"],
            env={**os.environ, "OFCTL_SUPPORT_DIR": state, "OFCTL_CONFIG_DIR": str(CONFIG)},
            capture_output=True, text=True, timeout=20, check=True,
        )
    data = json.loads(result.stdout)
    if not data["ok"] or data["writesEnabled"] or data["probe"]["appVersion"] != "4.10.3":
        raise SystemExit("Expected healthy OmniFocus 4.10.3 with writes disabled")
    print(data["checks"][-1]["detail"])


def point(link, target):
    with tempfile.TemporaryDirectory(dir=ROOT) as tmp:
        staged = Path(tmp) / "link"
        staged.symlink_to(target)
        os.replace(staged, link)


def install():
    source = Path(__file__).resolve().parents[1] / "ofctl"
    release = RELEASES / f"{time.strftime('%Y%m%d%H%M%S')}-{os.getpid()}"
    release.mkdir()
    shutil.copytree(source, release / "ofctl", symlinks=True, ignore=shutil.ignore_patterns("__pycache__"))
    checked(release)
    for module in (release / "ofctl").glob("*.py"):
        compile(module.read_bytes(), str(module), "exec")
    probe(release)
    command = shlex.join([sys.executable, "-I", "-B", "-c", RUN, str(CURRENT)])
    with tempfile.TemporaryDirectory(dir=LAUNCHER.parent) as tmp:
        launcher = Path(tmp) / "ofctl"
        launcher.write_text(
            f"#!/bin/sh\nexport OFCTL_SUPPORT_DIR={shlex.quote(str(ROOT))}\n"
            f"export OFCTL_CONFIG_DIR={shlex.quote(str(CONFIG))}\nexec {command} \"$@\"\n"
        )
        launcher.chmod(0o700)
        os.replace(launcher, LAUNCHER)
    point(CURRENT, release)
    print("Installed", release.name)


def main():
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--mark-stable", metavar="RELEASE_ID")
    mode.add_argument("--rollback", action="store_true")
    mode.add_argument("--uninstall", action="store_true")
    mode.add_argument("--purge-state", action="store_true")
    args = parser.parse_args()
    if sys.version_info[:2] != (3, 13):
        raise SystemExit("Python 3.13 required")
    os.umask(0o077)
    if CONFIG.is_symlink():
        raise SystemExit("Unexpected config symlink")
    CONFIG.mkdir(parents=True, exist_ok=True)
    with (CONFIG / "release.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for directory in (ROOT, RELEASES, LAUNCHER.parent):
            if directory.is_symlink():
                raise SystemExit(f"Unexpected symlink: {directory}")
            directory.mkdir(parents=True, exist_ok=True)
        for link in (CURRENT, STABLE):
            if link.exists() and not link.is_symlink():
                raise SystemExit(f"Not a release link: {link}")
        if args.uninstall or args.purge_state:
            LAUNCHER.unlink(missing_ok=True)
            CURRENT.unlink(missing_ok=True)
            STABLE.unlink(missing_ok=True)
            if args.purge_state:
                shutil.rmtree(ROOT)
            else:
                shutil.rmtree(RELEASES)
                if (ROOT / "lib").is_dir():
                    shutil.rmtree(ROOT / "lib")
            print("Removed OFCTL; write policy preserved")
        elif args.rollback:
            if not STABLE.is_symlink():
                raise SystemExit("No verified stable release")
            target = checked(STABLE.readlink())
            point(CURRENT, target)
            print("Restored", target.name)
        elif args.mark_stable is not None:
            target = checked(CURRENT.readlink())
            if target.name != args.mark_stable:
                raise SystemExit("Reviewed release is not current")
            probe(target)
            point(STABLE, target)
            print("Marked stable", target.name)
        else:
            install()


if __name__ == "__main__":
    main()
