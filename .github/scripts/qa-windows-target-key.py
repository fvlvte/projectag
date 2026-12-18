#!/usr/bin/env python3
"""Content key for the Windows QA pack target cache.

Cargo rebuilds a path crate when a source file is newer than its dep-info.
The workflow pins vendor/ mtimes before building so a fresh checkout can
reuse vendored dependencies. Every restore prefix includes the same vendor
bytes, toolchain, Cargo config, profiles, build recipe and runner image.
The checked cargo-xwin release identifies the cross-build tool; rebuilding
the same pinned release can change the executable bytes.

The full key includes all three lockfiles. Fallback prefers the same registry
resolution and can reuse dependencies across registry updates. Cargo's locked
build selects the current package sources and versions, validates registry
checksums and checks the unit's dependency, profile and feature fingerprints.
Only vendor/ gets pinned mtimes. Cache saves retain checksum-backed registry
and reviewed vendor dependencies; workspace products are rebuilt.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

# Workspaces that `qa pack` builds into target/qa-pack.
START_MANIFESTS = ("Cargo.toml", "tools/agx/Cargo.toml", "crates/product-start/Cargo.toml")

# Dependency tables that `cargo build` compiles. dev-dependencies are not
# inputs of the pack build.
DEP_TABLES = ("dependencies", "build-dependencies")

LOCKFILES = ("Cargo.lock", "tools/agx/Cargo.lock", "crates/product-start/Cargo.lock")
TOOLCHAIN_FILES = ("rust-toolchain.toml",)
CARGO_CONFIG_DIR = ".cargo"

# Flags and features build-qa-pack actually compiles. The editor scenario adds
# projectag-editor to the private QA set. The pack also builds launcher variants.
BUILD = """\
cargo xwin build --locked --release --target x86_64-pc-windows-msvc
engine --bin engine --features game,local-sim,raytracing,qa-harness,projectag-editor
agx --manifest-path tools/agx/Cargo.toml --bin agx
start --bin start --features launcher-ui
start --bin start --features launcher-ui,knurwy
start --bin start --features knurwy-qa
start --manifest-path crates/product-start/Cargo.toml --bin start
start rustflags -C target-feature=+crt-static
old variants env KNURWY_QA_VERSION=0.0.0
setup tests --release --no-default-features -Ctarget-feature=+crt-static
cargo-xwin 0.25.0
env XWIN_ARCH=x86_64
env XWIN_INCLUDE_DEBUG_SYMBOLS=true
env CARGO_INCREMENTAL=0 CARGO_BUILD_WARNINGS=deny PROJECTAG_DEFAULT_API=off
env CFLAGS_CXXFLAGS=-DHAVE_BUILTIN_CTZL -Wno-implicit-function-declaration
env PROJECTAG_NATIVE_SIGNING_KEY=32-zero-bytes
"""


def _dep_paths(table: dict) -> list[str]:
    found = []
    for value in table.values():
        if not isinstance(value, dict):
            continue
        path = value.get("path")
        if isinstance(path, str) and not path.endswith(".rs"):
            found.append(path)
    return found


def _walk_tables(doc: dict):
    for name in DEP_TABLES:
        table = doc.get(name)
        if isinstance(table, dict):
            yield from _dep_paths(table)
    target = doc.get("target")
    if not isinstance(target, dict):
        return
    for body in target.values():
        if not isinstance(body, dict):
            continue
        for name in DEP_TABLES:
            table = body.get(name)
            if isinstance(table, dict):
                yield from _dep_paths(table)


def path_dependency_roots(root: Path) -> list[str]:
    """Package directories outside crates/ and vendor/ reached from the pack."""
    extra: set[str] = set()
    seen: set[str] = set()

    def walk(manifest_rel: str) -> None:
        if manifest_rel in seen:
            return
        seen.add(manifest_rel)
        manifest = root / manifest_rel
        if not manifest.is_file():
            return
        with manifest.open("rb") as handle:
            doc = tomllib.load(handle)
        base = Path(manifest_rel).parent
        for raw in _walk_tables(doc):
            resolved = os.path.normpath(base / raw).replace(os.sep, "/")
            if resolved.startswith("../") or resolved == ".":
                continue
            package = root / resolved
            if not (package / "Cargo.toml").is_file() and not package.is_dir():
                continue
            manifest_next = f"{resolved}/Cargo.toml"
            if resolved.startswith("crates/") or resolved.startswith("vendor/"):
                walk(manifest_next)
                continue
            extra.add(resolved)
            walk(manifest_next)

    for manifest in START_MANIFESTS:
        walk(manifest)
    return sorted(extra)


def _files(root: Path, rel: str, mutate: tuple[str, bytes] | None) -> list[tuple[str, bytes]]:
    base = root / rel
    found: list[tuple[str, bytes]] = []
    if base.is_symlink():
        raise ValueError("unresolved cache input")
    if base.is_file():
        paths = [base]
    else:
        paths = []
        for dirpath, dirnames, filenames in os.walk(base):
            if any((Path(dirpath) / name).is_symlink() for name in dirnames):
                raise ValueError("unresolved cache directory")
            dirnames[:] = [name for name in dirnames if name not in {".git", "target"}]
            for name in filenames:
                if name == ".DS_Store":
                    continue
                paths.append(Path(dirpath) / name)
    for path in paths:
        if path.is_symlink():
            raise ValueError("unresolved cache file")
        elif path.is_file():
            data = path.read_bytes()
        else:
            continue
        rel_path = path.relative_to(root).as_posix()
        if mutate and rel_path == mutate[0]:
            data += mutate[1]
        found.append((rel_path, data))
    return found


def fingerprint(root: Path, mutate: tuple[str, bytes] | None = None, *, dependencies=False) -> str:
    digest = hashlib.sha256()

    def add(label: str, data: bytes) -> None:
        digest.update(label.encode())
        digest.update(b"\0")
        digest.update(len(data).to_bytes(8, "big"))
        digest.update(data)
        digest.update(b"\0")

    files: list[tuple[str, bytes]] = []
    files.extend(_files(root, "vendor", mutate))
    if dependencies:
        for rel in LOCKFILES:
            packages = [p for p in _toml(root / rel)["package"] if "source" in p and not _registry_package(p)]
            add(rel, json.dumps(packages, sort_keys=True).encode())
        for rel in START_MANIFESTS:
            manifest = _toml(root / rel)
            for table in ("profile", "patch", "replace"):
                add(rel + table, json.dumps(manifest.get(table), sort_keys=True).encode())
    else:
        for rel in path_dependency_roots(root):
            files.extend(_files(root, rel, mutate))
        for rel in (*START_MANIFESTS, *LOCKFILES):
            files.extend(_files(root, rel, mutate))
    for rel in TOOLCHAIN_FILES:
        files.extend(_files(root, rel, mutate))
    cargo = root / CARGO_CONFIG_DIR
    if cargo.is_dir():
        for path in sorted(cargo.iterdir()):
            if path.is_file() and path.name.startswith("config"):
                files.extend(_files(root, path.relative_to(root).as_posix(), mutate))
    for rel, data in sorted(files):
        add(rel, data)
    add("BUILD", BUILD.encode())
    return digest.hexdigest()


def _toml(path: Path) -> dict:
    with path.open("rb") as source:
        return tomllib.load(source)


def _registry_package(package: dict) -> bool:
    return package.get("source", "").startswith("registry+") and bool(package.get("checksum"))


def registry_key(root: Path) -> str:
    packages = {
        rel: [p for p in _toml(root / rel)["package"] if _registry_package(p)]
        for rel in LOCKFILES
    }
    return hashlib.sha256(json.dumps(packages, sort_keys=True).encode()).hexdigest()


# Pure Rust patches and wgpu-hal's cfg_aliases generator. Native generators
# and any new vendor package need explicit review before their outputs qualify.
VENDOR = {"bevy_anti_alias", "bevy_core_pipeline", "bevy_pbr", "bevy_render", "bevy_solari",
          "bevy_ui", "bevy_winit", "block", "parley", "wgpu-hal"}


def retain_dependencies(root: Path) -> None:
    registry, local = set(), set()
    for rel in LOCKFILES:
        for package in _toml(root / rel)["package"]:
            if _registry_package(package):
                registry.add(package["name"])
            else:
                local.add(package["name"])
    allowed = registry - local
    for name in VENDOR:
        manifest = root / "vendor" / name / "Cargo.toml"
        if manifest.is_file() and _toml(manifest)["package"]["name"] == name:
            allowed.add(name)
    libs = {prefix + name.replace("-", "_") for name in allowed for prefix in ("", "lib")}
    profiles = {"release", "x86_64-pc-windows-msvc/release"}
    profiles |= {"product-start/" + profile for profile in profiles}

    # Start with an empty directory. Move just the dependency leaves, so new
    # Cargo layouts, top-level executables and generated products fail closed.
    target = root / "target/qa-pack"
    clean = root / "target/qa-dependencies"
    clean.mkdir()
    for profile in profiles:
        for kind in ("build", ".fingerprint", "deps"):
            source = target / profile / kind
            if not source.is_dir() or source.is_symlink():
                continue
            destination = clean / profile / kind
            destination.mkdir(parents=True)
            for entry in source.iterdir():
                if entry.is_symlink():
                    continue
                if kind == "deps":
                    artifact = re.fullmatch(r"([\w-]+)-[0-9a-f]{16}\.(?:d|rlib|rmeta|so|lib)", entry.name)
                    if not entry.is_file() or not artifact or artifact[1] not in libs:
                        continue
                else:
                    package = re.fullmatch(r"([\w-]+)-[0-9a-f]{16}", entry.name)
                    if not entry.is_dir() or not package or package[1] not in allowed:
                        continue
                entry.rename(destination / entry.name)
    shutil.rmtree(target)
    clean.rename(target)


def compatibility_key(root: Path) -> str:
    digest = hashlib.sha256(fingerprint(root, dependencies=True).encode())
    xwin = shutil.which("cargo-xwin")
    if not xwin:
        raise SystemExit("cargo-xwin is required to key QA dependencies")
    for argv in ([xwin, "--version"], ["rustc", "-vV"], ["cargo", "-V"]):
        digest.update(subprocess.check_output(argv))
    digest.update(os.environ.get("ImageVersion", "").encode())
    return digest.hexdigest()


def require_qa_feature_recipe(root: Path) -> None:
    path = "tools/agx/src/features.rs"
    source = (root / path).read_text(encoding="utf-8")
    actual = re.search(r'^pub const LOCAL_BASE: &str = "([^"]+)";$', source, re.M)
    if actual is None or actual[1] != "game,local-sim,raytracing":
        raise SystemExit(f"{path}: LOCAL_BASE must be game,local-sim,raytracing")


def main() -> None:
    root = Path(".").resolve()
    require_qa_feature_recipe(root)
    compat = compatibility_key(root)
    registry = registry_key(root)
    if sys.argv[1:] == ["--trim"]:
        if compat != os.environ["QA_EXPECTED_COMPAT"] or registry != os.environ["QA_EXPECTED_REGISTRY"]:
            raise SystemExit("QA dependency inputs changed during the build")
        retain_dependencies(root)
        return
    print(f"compat={compat}")
    print(f"registry={registry}")
    print(f"key={fingerprint(root)}")


if __name__ == "__main__":
    main()
