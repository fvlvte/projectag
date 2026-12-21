"""Linux shard setup. Only fixed diagnostics may leave the encrypted run step."""
from contextlib import contextmanager
import errno
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile


def missing(packages):
    absent = []
    for name in packages:
        if not re.fullmatch(r"[a-z0-9][a-z0-9+.-]+", name):
            raise ValueError("invalid dependency")
        result = subprocess.run(["dpkg-query", "-W", "-f=${Status}", name],
                                capture_output=True, timeout=15)
        if result.returncode or result.stdout != b"install ok installed":
            absent.append(name)
    return absent


APT_CODES = frozenset(("apt-update", "apt-install", "apt-verify"))


def failure(stage, error):
    # Only the fixed apt codes may extend the line; other errors can carry paths.
    code = str(error) if isinstance(error, RuntimeError) and str(error) in APT_CODES else ""
    return f"ghci: Linux preflight failed: {stage}" + (f": {code}" if code else "")


def mirror(attempt):
    # Keep the image sources intact. Ubuntu's mirror+file transport can
    # rotate mirrors for package downloads without invalidating apt lists.
    path = Path("/etc/apt/apt-mirrors.txt")
    if not path.is_file():
        return
    choices = ("http://mirrors.edge.kernel.org/ubuntu/", "http://mirror.math.princeton.edu/pub/ubuntu/")
    url = choices[attempt - 1]
    data = f"{url}\tpriority:1\n" + path.read_text()
    subprocess.run(["sudo", "-n", "tee", path], input=data.encode(), capture_output=True,
                   check=True, timeout=15)


def apt(step, limit, *args):
    options = ["Acquire::Retries=0", "Acquire::http::Timeout=15", "Acquire::https::Timeout=15",
               "DPkg::Lock::Timeout=120", "APT::Update::Error-Mode=any"]
    command = ["timeout", "-k", "15", str(limit), "sudo", "-n", "env", "LC_ALL=C",
               "DEBIAN_FRONTEND=noninteractive", "apt-get"]
    for option in options:
        command.extend(("-o", option))
    for attempt in range(1, 4):
        result = subprocess.run([*command, step, *args], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        if not result.returncode:
            return
        output = result.stdout.lower()
        if b"unable to locate package" in output or b"has no installation candidate" in output:
            reason = "permanent error"
        elif result.returncode == 124 or re.search(rb"timed out|connection timeout|gateway timeout", output):
            reason = "timeout"
        elif re.search(rb"temporary failure resolving|could not resolve|connection (reset|refused|failed)|"
                       rb"could not connect|network is unreachable|\b(429|50[0234]) (?:too many|internal|bad|service|gateway)", output):
            reason = "mirror unavailable"
        else:
            reason = "permanent error"
        # Never print apt output, URLs, package arguments or environment.
        print(f"ghci: apt-{step} attempt {attempt}/3: {reason}", flush=True)
        if reason == "permanent error" or attempt == 3:
            raise RuntimeError(f"apt-{step}")
        mirror(attempt)


def dependencies(packages):
    if not packages:
        return
    needed = missing(packages)
    if needed:
        apt("update", 150)
        apt("install", 420, "-y", "-qq", *needed)
        if missing(packages):
            raise RuntimeError("apt-verify")


def history():
    def git(*args):
        return subprocess.check_output(["git", *args], stderr=subprocess.DEVNULL, timeout=420).strip()

    head = git("rev-parse", "HEAD")
    if head != os.environ["GITHUB_SHA"].encode():
        raise ValueError("wrong checkout")
    # Public guard rejects *any* shallow boundary. Fetch only the two relevant
    # histories, leaving old blobs lazy. Never reset or switch the carrier.
    if git("rev-parse", "--is-shallow-repository") == b"true":
        git("fetch", "--quiet", "--no-tags", "--no-recurse-submodules", "--no-write-fetch-head",
            "--filter=blob:none", "--unshallow", "origin", head.decode(),
            "+refs/heads/master:refs/remotes/origin/master")
    if git("rev-parse", "--is-shallow-repository") != b"false":
        raise ValueError("shallow history")
    git("merge-base", "HEAD", "refs/remotes/origin/master")


def listed(path):
    """True when the path carries a POSIX access-control list, or that cannot be told.

    The product's operator-file reader (crates/client-services/src/private_files_unix.c,
    no_access_acl) refuses a key whose directory chain or file has one, so a scratch
    under such a parent fails every test that reads a generated 0600 fixture key
    (2026-12-21: agx.tests, 61 failures with "Operation not permitted")."""
    read = getattr(os, "getxattr", None)
    if read is None:
        return False
    for name in ("system.posix_acl_access", "system.posix_acl_default"):
        try:
            read(path, name, follow_symlinks=False)
        except OSError as error:
            if error.errno in (errno.ENODATA, errno.ENOTSUP):
                continue
        return True
    return False


def trusted(directory):
    for part in (*reversed(directory.parents), directory):
        info = part.lstat()
        if (part.is_symlink() or not part.is_dir() or info.st_uid not in (0, os.geteuid())
                or info.st_mode & 0o022 or listed(part)):
            return False
    return directory.is_absolute()


FALLBACK = Path("/var")


def discard(path, by_root):
    """Remove the scratch directory and all it holds.

    Under the fallback root the runner owns the directory, so it can empty it, but only
    root can take its name out of the root-owned parent."""
    if not by_root:
        shutil.rmtree(path)
        return
    for child in path.iterdir():
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()
    subprocess.run(["sudo", "-n", "rmdir", str(path)], check=True)


@contextmanager
def scratch():
    home = Path.home()
    if trusted(home):
        # Not a hidden name: tools/agx/src/context/patches.py refuses an input under a path part that starts with a dot.
        path = Path(tempfile.mkdtemp(prefix="ghci-", dir=home))
        by_root = False
        print("ghci: scratch under the runner home", flush=True)
    else:
        # Some runner homes are group writable or carry an access-control list.
        # Create under a trusted root instead of relaxing the checks or changing
        # permissions on the image.
        print("ghci: scratch under /var (the runner home is not a trusted parent)", flush=True)
        base = FALLBACK
        by_root = True
        if not trusted(base):
            raise ValueError("unsafe parent")
        path = Path(subprocess.check_output(
            ["sudo", "-n", "mktemp", "-d", f"{base}/ghci.XXXXXXXX"], text=True).strip())
        if path.parent != base or not path.name.startswith("ghci."):
            raise ValueError("unexpected scratch")
        subprocess.run(["sudo", "-n", "chown", str(os.geteuid()), path], check=True)
    try:
        if not trusted(path) or path.stat().st_uid != os.geteuid() or path.stat().st_mode & 0o7777 != 0o700:
            raise ValueError("unsafe scratch")
        yield dict(os.environ, **dict.fromkeys(("RUNNER_TEMP", "TMPDIR", "TMP", "TEMP"), str(path)))
    finally:
        try:
            discard(path, by_root)
        except Exception:
            # The hosted runner is thrown away with its disk. A finished command keeps its own result:
            # on 2026-12-21 a failed removal reported two green runs as "preflight failed: command startup".
            print("ghci: scratch cleanup failed", flush=True)


def lane(backup):
    root = Path.cwd()
    cli = root / ".claude-ci"
    stage = "history (HEAD and origin/master)"
    try:
        history()
        stage = "trusted scratch"
        with scratch() as env:
            stage = "repository view"
            sys.path.insert(0, str(cli / "bin"))
            import github_tree
            github_tree.activate(root, backup)
            with github_tree.lane_index(root):
                meta = json.loads((cli / "meta.json").read_bytes())
                cwd = root / meta.get("sub", "")
                stage = "dependencies (apt)"
                dependencies(meta.get("apt_packages", []))
                stage = "dependencies (vendor)"
                if not Path("vendor/native-ext").is_dir() and Path("scripts/vendor-pack.py").is_file():
                    subprocess.run(["python3", "scripts/vendor-pack.py", "ci-prepare"], check=True, env=env)
                hook = meta.get("focused_compile")
                if hook is not None:
                    stage = "focused compile"
                    if Path(hook).name != hook or not (cli / "ship" / hook).is_file():
                        raise ValueError("missing hook")
                    print("ghci: focused compile", flush=True)
                    rc = subprocess.run(["bash", cli / "ship" / hook], cwd=cwd, env=env).returncode
                    if rc:
                        return rc
                stage = "command startup"
                return subprocess.run(["bash", cli / "cmd.sh"], cwd=cwd, env=env).returncode
    except Exception as error:
        print(failure(stage, error), flush=True)
        return 75


if __name__ == "__main__":
    if sys.argv[1] == "prepare":
        # Get the graph before the Rust toolchain or the multi-GB cache.
        # The encrypted command path verifies it again after unlock.
        try:
            history()
        except Exception:
            sys.exit("ghci: Linux preflight failed: history (HEAD and origin/master)")
        try:
            dependencies(sys.argv[2:])
        except RuntimeError as error:
            sys.exit(f"ghci: Linux preflight failed: {error}")
        except Exception:
            sys.exit("ghci: Linux preflight failed: apt readiness")
    else:
        sys.exit(lane(sys.argv[1]))
