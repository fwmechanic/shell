"""Install independent copies of the listed commands and their sibling modules."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import stat
import sys
import tempfile

SOURCE = Path(__file__).resolve().parent
MODULES = ("CCStmtP2tToCsv.pm", "poll_webcam.pm")


def names(path):
    return [name for line in read_file(path).decode().splitlines()
            if (name := line.partition("#")[0].strip())]


def validate(name):
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.+-]*", name):
        sys.exit(f"Invalid installation name {name!r}")


def read_file(path):
    if not stat.S_ISREG(path.lstat().st_mode):
        sys.exit(f"Expected a regular file at {path}")
    return path.read_bytes()


def write_file(path, data, mode):
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        new = Path(tmp) / path.name
        new.write_bytes(data)
        new.chmod(mode)
        os.replace(new, path)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def install_notice(prefix):
    return f"""Installed shell commands

These are read-only copies. Edit the originals in the source checkout.
To test a change there, run ./program with the command's actual name.

    cd {shlex.quote(str(SOURCE))}
    make check
    make install prefix={shlex.quote(str(prefix))}
    make verify prefix={shlex.quote(str(prefix))}

Review your changes before installing. The installer copies the working
files, including uncommitted edits. It skips unchanged files and refuses
to overwrite locally edited copies. If you edited a copy here, compare
it with the original and save your changes before moving it aside.
""".encode()


def update(action, prefix):
    dest = prefix / "bin"
    record = prefix / "installed.json"
    local = prefix / "local.commands"
    if dest.is_symlink() or dest.resolve() == SOURCE:
        sys.exit(f"Unsafe install directory {dest}")
    old = json.loads(read_file(record)) if os.path.lexists(record) else {}
    # Keep a pending operation recoverable even after an interrupted install.
    pending = prefix / ".pending.json"
    planned = json.loads(read_file(pending)) if os.path.lexists(pending) else {}
    wanted = {}
    if action != "uninstall":
        wanted["README"] = install_notice(prefix), 0o400
        commands = names(SOURCE / "commands.txt")
        if os.path.lexists(local):
            commands += names(local)
        for name in commands + list(MODULES):
            validate(name)
            if name in wanted:
                sys.exit(f"Duplicate install entry {name}")
            data = read_file(SOURCE / name)
            mode = 0o400 if name in MODULES else 0o500
            wanted[name] = data, mode
        for directory in dict.fromkeys(os.get_exec_path()):
            other = Path(directory).resolve()
            if other not in (SOURCE, dest.resolve()):
                duplicates = [name for name in commands if (other / name).is_file()
                              and os.access(other / name, os.X_OK)]
                if duplicates:
                    print(f"Also in {other}: {' '.join(duplicates)}", file=sys.stderr)

    # Preflight every replacement and removal before changing any command.
    stale = (old.keys() | planned.keys()) - wanted.keys()
    actual = {}
    changed = []
    for name in sorted(stale | wanted.keys()):
        validate(name)
        path = dest / name
        if os.path.lexists(path):
            current = read_file(path)
            actual[name] = digest(current)
            if actual[name] not in (old.get(name), planned.get(name)):
                sys.exit(f"Refusing to replace or remove unowned or edited file {path}")
            if name in wanted and (current, stat.S_IMODE(path.stat().st_mode)) == wanted[name]:
                continue
        if name in wanted:
            changed.append(name)

    if action == "verify":
        if changed or stale or not record.exists() or pending.exists():
            sys.exit("Out of date: " + " ".join(sorted(set(changed) | stale)))
        print(f"Verified {len(wanted)} files in {dest}")
        return

    if action == "install":
        dest.mkdir(mode=0o700, exist_ok=True)
        manifest = {name: digest(data) for name, (data, _) in wanted.items()}
        if pending.exists():
            write_file(record, json.dumps(actual).encode(), 0o600)
        write_file(pending, json.dumps(manifest, indent=2).encode() + b"\n", 0o600)
    for name in changed:
        write_file(dest / name, *wanted[name])
    for name in stale:
        (dest / name).unlink(missing_ok=True)
    if action == "install":
        os.replace(pending, record)
    else:
        record.unlink(missing_ok=True)
        pending.unlink(missing_ok=True)
    print(f"{dest} — {len(changed)} installed, {len(stale)} retired")


if __name__ == "__main__":
    action, target = sys.argv[1:]
    if action not in ("install", "verify", "uninstall"):
        sys.exit("Expected install, verify or uninstall")
    prefix = Path(target).absolute()
    if action == "uninstall" and not os.path.lexists(prefix):
        sys.exit(0)
    if action == "install":
        prefix.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(prefix, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        update(action, prefix)
    finally:
        os.close(fd)
