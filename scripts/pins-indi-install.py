#!/usr/bin/env python3
"""Install an INDI 3rdparty package from its GitHub release, with its dependencies.

install-indi-package.sh calls this helper as root while it holds the PINS
package lock. Nothing in the package database changes before step 6:

 1. Validate the selected download URL and asset name strictly.
 2. Read the asset list of the same GitHub release (by tag).
 3. Download the selected package, verify size and SHA-256 digest, and check
    that its control data matches the file name and the host architecture.
 4. Resolve Depends and Pre-Depends, with alternatives, version constraints
    and Provides, transitively. A relation that an installed package or a
    configured APT repository satisfies is left to APT. Otherwise the best
    matching asset of the same release is downloaded and inspected in turn.
 5. Simulate one `apt-get install` of all downloaded packages. Refuse the
    transaction when APT cannot resolve it, or when it would remove or
    downgrade a package or change a protected (kernel, firmware, PINS core)
    package. Then fetch the repository packages of the plan into a private
    cache and refuse it when any package would overwrite a file of an
    installed package it does not Replace (dpkg would stop half-way).
 6. Run exactly that transaction once (never `-f`, never a retry), then verify
    that every package it touched is fully configured.

APT stays the authority: it installs repository dependencies itself and its
simulation decides whether the transaction is consistent.

Diagnostics of the last run stay in PINS_INDI_INSTALL_LOG_DIR
(/var/log/pins-indi-install): report.json, simulation.txt, install.log.
"""
import argparse
import fnmatch
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

RELEASE_OWNER = "acocalypso"
RELEASE_REPO = "indi3rdparty"
DOWNLOAD_HOST = "github.com"
RELEASE_API_URL = f"https://api.github.com/repos/{RELEASE_OWNER}/{RELEASE_REPO}/releases/tags/{{tag}}"
USER_AGENT = "pinsdaemon-indi-installer/2.0"
MAX_PACKAGE_BYTES = 512 * 1024 * 1024
MAX_RELEASE_PACKAGES = 40
DOWNLOAD_ATTEMPTS = 2
NETWORK_TIMEOUT = 60

# Packages an INDI driver installation must never install, upgrade or remove.
PROTECTED_PATTERNS = (
    "linux-image-*",
    "linux-headers-*",
    "linux-kbuild-*",
    "raspberrypi-kernel*",
    "raspberrypi-bootloader",
    "raspi-firmware",
    "rpi-eeprom",
    "pins",
    "pinsdaemon",
    "pins-plugin-*",
)

# The simulation runs without --no-remove so that planned removals show up as
# Remv lines and are refused explicitly; the real run keeps --no-remove as a
# second guard. Recommends are not installed, like the former `dpkg -i`.
APT_SIMULATE_ARGS = ("install", "--no-install-recommends")
APT_INSTALL_ARGS = ("install", "--no-remove", "--no-install-recommends")

EXIT_OK = 0
EXIT_INVALID_REQUEST = 1
EXIT_DOWNLOAD_FAILED = 30
EXIT_INVALID_PACKAGE = 31
EXIT_DEPENDENCY_PROBLEM = 32
EXIT_UNSAFE_PLAN = 33
EXIT_APT_FAILED = 34
EXIT_NOT_CONFIGURED = 35
EXIT_BUSY = 36
EXIT_FILE_CONFLICT = 37

CODES = {
    EXIT_FILE_CONFLICT: "INDI_INSTALL_FILE_CONFLICT",
    EXIT_INVALID_REQUEST: "INDI_INSTALL_INVALID_REQUEST",
    EXIT_DOWNLOAD_FAILED: "INDI_INSTALL_DOWNLOAD_FAILED",
    EXIT_INVALID_PACKAGE: "INDI_INSTALL_INVALID_PACKAGE",
    EXIT_DEPENDENCY_PROBLEM: "INDI_INSTALL_DEPENDENCY_PROBLEM",
    EXIT_UNSAFE_PLAN: "INDI_INSTALL_UNSAFE_PLAN",
    EXIT_APT_FAILED: "INDI_INSTALL_APT_FAILED",
    EXIT_NOT_CONFIGURED: "INDI_INSTALL_NOT_CONFIGURED",
    EXIT_BUSY: "INDI_INSTALL_BUSY",
}

_TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
# Debian pool file name: <name>_<version without epoch>_<arch>.deb
_DEB_FILE_RE = re.compile(
    r"^(?P<name>[a-z0-9][a-z0-9+.-]+)_(?P<version>[0-9][A-Za-z0-9.+~-]*)_(?P<arch>[a-z0-9][a-z0-9-]*)\.deb$"
)
# GitHub escapes '+' as %2B in browser_download_url; nothing else may be escaped.
_RAW_FILE_SEGMENT_RE = re.compile(r"^(?:[A-Za-z0-9._~+-]|%2[Bb])+$")
_RELATION_RE = re.compile(
    r"^(?P<name>[a-z0-9][a-z0-9+.-]*)(?::(?P<qual>[a-z0-9-]+))?"
    r"\s*(?:\(\s*(?P<op><<|<=|=|>=|>>|<|>)\s*(?P<version>[0-9][^\s()]*)\s*\))?$"
)
_DEPRECATED_OPS = {"<": "<=", ">": ">="}
_DPKG_OPS = {"<<": "lt", "<=": "le", "=": "eq", ">=": "ge", ">>": "gt"}


class InstallError(Exception):
    def __init__(self, code, message, diagnostics=()):
        super().__init__(message)
        self.code = code
        self.message = message
        self.diagnostics = list(diagnostics)


def _load_report_module():
    """Reuse the APT simulation parser of the system upgrade (same directory)."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "pins-upgrade-report.py")
    spec = importlib.util.spec_from_file_location("pins_upgrade_report", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


REPORT = _load_report_module()


# --------------------------------------------------------------------------- names and URLs

def is_debug_package(asset_name):
    normalized = asset_name.lower()
    return (
        "dbgsym" in normalized
        or "-dbg_" in normalized
        or "_dbg_" in normalized
        or normalized.endswith("-dbg.deb")
        or normalized.endswith("_dbg.deb")
    )


def parse_deb_filename(asset_name):
    """(name, version, arch) of a Debian package file name, or None."""
    if not isinstance(asset_name, str):
        return None
    match = _DEB_FILE_RE.match(asset_name)
    if not match:
        return None
    return match["name"], match["version"], match["arch"]


def validate_asset_url(url, asset_name, expected_tag=None):
    """Return the release tag of a trusted asset URL, or raise InstallError.

    Accepts exactly https://github.com/<owner>/<repo>/releases/download/<tag>/<file>
    where <file> decodes to asset_name. The only percent escape allowed in
    <file> is %2B ('+'), which GitHub uses for Debian revisions such as
    1.8.1-1+tns34. Host, path, query, fragment, credentials and port are fixed.
    """
    def refuse(reason):
        raise InstallError(EXIT_INVALID_REQUEST, f"Refusing download URL ({reason}): {url!r}")

    if not isinstance(url, str) or not url or len(url) > 2048:
        refuse("empty or too long")
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) > 0x7E for ch in url):
        refuse("whitespace, control or non-ASCII characters")
    if parse_deb_filename(asset_name) is None:
        raise InstallError(EXIT_INVALID_REQUEST, f"Not a Debian package file name: {asset_name!r}")
    if is_debug_package(asset_name):
        raise InstallError(EXIT_INVALID_REQUEST, f"Refusing debug package: {asset_name}")
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https":
        refuse("scheme must be https")
    if parts.netloc != DOWNLOAD_HOST:
        refuse(f"host must be {DOWNLOAD_HOST}")
    if parts.query or parts.fragment or "?" in url or "#" in url:
        refuse("query or fragment")
    segments = parts.path.split("/")
    if len(segments) != 7 or segments[:5] != ["", RELEASE_OWNER, RELEASE_REPO, "releases", "download"]:
        refuse(f"path must be /{RELEASE_OWNER}/{RELEASE_REPO}/releases/download/<tag>/<file>")
    tag, raw_file = segments[5], segments[6]
    if not _TAG_RE.match(tag):
        refuse("invalid release tag")
    if expected_tag is not None and tag != expected_tag:
        refuse(f"asset belongs to release {tag}, expected {expected_tag}")
    if not _RAW_FILE_SEGMENT_RE.match(raw_file):
        refuse("unexpected characters or escapes in the file name")
    if urllib.parse.unquote(raw_file) != asset_name:
        refuse(f"file name does not match the requested asset {asset_name!r}")
    return tag


# --------------------------------------------------------------------------- commands

def _env():
    env = dict(os.environ)
    env.update(LC_ALL="C", LANG="C", DEBIAN_FRONTEND="noninteractive")
    return env


def run(args, check=True):
    result = subprocess.run(list(args), env=_env(), capture_output=True, text=True)
    if check and result.returncode != 0:
        raise InstallError(
            EXIT_APT_FAILED,
            f"{' '.join(args[:2])} failed with exit code {result.returncode}",
            (result.stderr or result.stdout).strip().splitlines()[-10:],
        )
    return result


_COMPARE_CACHE = {}


def version_satisfies(version, op, wanted):
    if op is None:
        return True
    key = (version, op, wanted)
    if key not in _COMPARE_CACHE:
        result = subprocess.run(["dpkg", "--compare-versions", version, _DPKG_OPS[op], wanted], env=_env())
        _COMPARE_CACHE[key] = result.returncode == 0
    return _COMPARE_CACHE[key]


def strip_epoch(version):
    head, sep, tail = version.partition(":")
    return tail if sep and head.isdigit() else version


# --------------------------------------------------------------------------- relations

class Relation:
    def __init__(self, name, op=None, version=None):
        self.name, self.op, self.version = name, op, version

    def satisfied_by(self, version):
        return version is not None and version_satisfies(version, self.op, self.version)

    def __str__(self):
        return f"{self.name} ({self.op} {self.version})" if self.op else self.name


def parse_relations(text):
    """Depends-style field -> list of alternative groups (lists of Relation)."""
    groups = []
    for raw_group in (text or "").replace("\n", " ").split(","):
        raw_group = raw_group.strip()
        if not raw_group:
            continue
        group = []
        for raw_alt in raw_group.split("|"):
            # Drop architecture restrictions [arm64] and build profiles <!nocheck>,
            # but not version operators such as (<< 2).
            alt = re.sub(r"\[[^\]]*\]|<\s*!?[a-z][^<>]*>", "", raw_alt).strip()
            match = _RELATION_RE.match(alt)
            if not match:
                raise InstallError(EXIT_INVALID_PACKAGE, f"Cannot parse package relation {raw_alt.strip()!r}")
            op = match["op"]
            group.append(Relation(match["name"], _DEPRECATED_OPS.get(op, op), match["version"]))
        groups.append(group)
    return groups


def format_group(group):
    return " | ".join(str(rel) for rel in group)


def parse_provides(text):
    """Provides field -> [(virtual name, version or None)]."""
    provided = []
    for group in parse_relations(text):
        for rel in group:
            provided.append((rel.name, rel.version if rel.op == "=" else None))
    return provided


def provides_satisfy(provides, relation):
    for name, version in provides:
        if name != relation.name:
            continue
        if relation.op is None or (version is not None and relation.satisfied_by(version)):
            return True
    return False


# --------------------------------------------------------------------------- package files

class DebPackage:
    def __init__(self, path, asset, control):
        self.path = path
        self.asset = asset
        self.name = control.get("Package", "")
        self.version = control.get("Version", "")
        self.architecture = control.get("Architecture", "")
        self.depends = parse_relations(control.get("Pre-Depends", "")) + parse_relations(control.get("Depends", ""))
        self.provides = parse_provides(control.get("Provides", ""))

    def satisfies(self, relation):
        if relation.name == self.name and relation.satisfied_by(self.version):
            return True
        return provides_satisfy(self.provides, relation)

    def summary(self):
        return {"name": self.name, "version": self.version, "architecture": self.architecture,
                "asset": self.asset["name"]}


def parse_control(text):
    fields, key = {}, None
    for line in text.splitlines():
        if line[:1] in (" ", "\t") and key:
            fields[key] += "\n" + line.strip()
        elif ":" in line:
            key, value = line.split(":", 1)
            key = key.strip()
            fields[key] = value.strip()
    return fields


def inspect_package(path, asset, host_arch):
    result = run(["dpkg-deb", "--field", path, "Package", "Version", "Architecture",
                  "Pre-Depends", "Depends", "Provides"], check=False)
    if result.returncode != 0:
        raise InstallError(EXIT_INVALID_PACKAGE, f"{asset['name']} is not a valid Debian package",
                           result.stderr.strip().splitlines()[-5:])
    package = DebPackage(path, asset, parse_control(result.stdout))
    name, version, arch = parse_deb_filename(asset["name"])
    problems = []
    if package.name != name:
        problems.append(f"package name {package.name!r} differs from the file name ({name!r})")
    if strip_epoch(package.version) != version:
        problems.append(f"version {package.version!r} differs from the file name ({version!r})")
    if package.architecture != arch:
        problems.append(f"architecture {package.architecture!r} differs from the file name ({arch!r})")
    if package.architecture not in (host_arch, "all"):
        problems.append(f"architecture {package.architecture!r} does not run on this system ({host_arch})")
    if problems:
        raise InstallError(EXIT_INVALID_PACKAGE, f"Refusing {asset['name']}: " + "; ".join(problems))
    return package


# --------------------------------------------------------------------------- release assets

class Release:
    def __init__(self, tag, assets):
        self.tag = tag
        self.assets = assets  # name -> asset dict
        self.by_package = {}
        for asset in assets.values():
            self.by_package.setdefault(asset["package"], []).append(asset)

    def candidates(self, relation, host_arch):
        """Assets that satisfy the relation, best (highest version) first."""
        matches = [
            asset for asset in self.by_package.get(relation.name, [])
            if asset["arch"] in (host_arch, "all") and relation.satisfied_by(asset["version"])
        ]
        ordered = []
        for asset in matches:  # insertion sort with dpkg's version order
            index = 0
            while index < len(ordered) and version_satisfies(ordered[index]["version"], ">=", asset["version"]):
                index += 1
            ordered.insert(index, asset)
        return ordered


def _mirror_dir():
    # Test hook: sudo resets the environment, so pinsdaemon cannot set this.
    return os.environ.get("PINS_INDI_RELEASE_MIRROR") or None


def _open_url(url, accept=None):
    headers = {"User-Agent": USER_AGENT}
    if accept:
        headers["Accept"] = accept
    return urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=NETWORK_TIMEOUT)


def load_release(tag):
    mirror = _mirror_dir()
    try:
        if mirror:
            with open(os.path.join(mirror, "release.json"), encoding="utf-8") as f:
                payload = json.load(f)
        else:
            with _open_url(RELEASE_API_URL.format(tag=tag), "application/vnd.github+json") as resp:
                payload = json.loads(resp.read().decode("utf-8", errors="replace"))
    except (OSError, urllib.error.URLError, ValueError) as exc:
        raise InstallError(EXIT_DOWNLOAD_FAILED, f"Cannot read the asset list of release {tag}: {exc}")
    if not isinstance(payload, dict) or payload.get("tag_name") != tag:
        raise InstallError(EXIT_DOWNLOAD_FAILED, f"Release metadata does not describe release {tag}")
    assets = {}
    for raw in payload.get("assets") or []:
        if not isinstance(raw, dict):
            continue
        name, url = raw.get("name"), raw.get("browser_download_url")
        parsed = parse_deb_filename(name)
        if parsed is None or is_debug_package(name) or not isinstance(url, str):
            continue
        try:
            validate_asset_url(url, name, expected_tag=tag)
        except InstallError as exc:
            print(f"Ignoring release asset {name}: {exc.message}", file=sys.stderr)
            continue
        size = raw.get("size")
        digest = raw.get("digest")
        assets[name] = {
            "name": name, "url": url, "package": parsed[0], "version": parsed[1], "arch": parsed[2],
            "size": size if isinstance(size, int) and size >= 0 else None,
            "digest": digest if isinstance(digest, str) else None,
        }
    return Release(tag, assets)


def download_asset(asset, directory):
    target = os.path.join(directory, asset["name"])
    expected_size = asset.get("size")
    if expected_size is not None and expected_size > MAX_PACKAGE_BYTES:
        raise InstallError(EXIT_DOWNLOAD_FAILED, f"{asset['name']} is larger than {MAX_PACKAGE_BYTES} bytes")
    last_error = None
    for attempt in range(1, DOWNLOAD_ATTEMPTS + 1):
        try:
            _fetch(asset, target)
            break
        except (OSError, urllib.error.URLError) as exc:
            last_error = exc
            print(f"Download of {asset['name']} failed (attempt {attempt}/{DOWNLOAD_ATTEMPTS}): {exc}")
            if attempt < DOWNLOAD_ATTEMPTS:
                time.sleep(2)
    else:
        raise InstallError(EXIT_DOWNLOAD_FAILED, f"Download of {asset['name']} failed: {last_error}")
    size = os.path.getsize(target)
    if size == 0:
        raise InstallError(EXIT_DOWNLOAD_FAILED, f"Download of {asset['name']} produced an empty file")
    if expected_size is not None and size != expected_size:
        raise InstallError(EXIT_DOWNLOAD_FAILED,
                           f"{asset['name']} has {size} bytes, the release lists {expected_size}")
    digest = asset.get("digest")
    if digest and digest.startswith("sha256:"):
        with open(target, "rb") as f:
            actual = hashlib.sha256(f.read()).hexdigest()
        if actual != digest.split(":", 1)[1].lower():
            raise InstallError(EXIT_DOWNLOAD_FAILED, f"{asset['name']} does not match the SHA-256 digest of the release")
    else:
        print(f"Warning: the release lists no SHA-256 digest for {asset['name']}; checked the size only.")
    return target


def _fetch(asset, target):
    mirror = _mirror_dir()
    if mirror:
        source = os.path.join(mirror, "assets", asset["name"])
        if not os.path.isfile(source):
            raise urllib.error.URLError(f"HTTP Error 404: Not Found ({asset['name']})")
        shutil.copyfile(source, target)
        return
    received = 0
    with _open_url(asset["url"]) as resp, open(target, "wb") as out:
        while True:
            chunk = resp.read(1024 * 1024)
            if not chunk:
                break
            received += len(chunk)
            if received > MAX_PACKAGE_BYTES:
                raise urllib.error.URLError(f"response larger than {MAX_PACKAGE_BYTES} bytes")
            out.write(chunk)


# --------------------------------------------------------------------------- system state

class SystemState:
    """Installed packages (dpkg) and repository candidates (APT)."""

    def __init__(self, host_arch):
        self.host_arch = host_arch
        self.status = {}     # name -> (version, Status-Abbrev)
        self.installed = {}  # name -> version, fully installed only
        self.provides = []   # (provider, virtual, version) of installed packages
        self._candidates = {}
        self._virtual = {}

    def load(self):
        result = run(["dpkg-query", "-W", "-f=${Package}\t${Architecture}\t${Version}\t${db:Status-Abbrev}\t${Provides}\n"],
                     check=False)
        for line in result.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) < 5:
                continue
            name, arch, version, abbrev, provides = parts[:5]
            if arch not in (self.host_arch, "all", ""):
                continue
            self.status[name] = (version, abbrev)
            if abbrev[1:2] == "i":
                self.installed[name] = version
                try:
                    for virtual, provided_version in parse_provides(provides):
                        self.provides.append((name, virtual, provided_version))
                except InstallError:
                    pass
        return self

    def installed_satisfies(self, relation):
        if relation.satisfied_by(self.installed.get(relation.name)):
            return True
        return provides_satisfy([(v, ver) for _, v, ver in self.provides], relation)

    def prefetch_candidates(self, names):
        missing = sorted({n for n in names if n not in self._candidates})
        if not missing:
            return
        result = run(["apt-cache", "policy", *missing], check=False)
        for name in missing:
            self._candidates[name] = None
        current = None
        for line in result.stdout.splitlines():
            header = re.match(r"^(\S+):$", line)
            if header:
                current = header[1].split(":", 1)[0]
                continue
            field = re.match(r"^\s+Candidate: (\S+)", line)
            if field and current in self._candidates:
                self._candidates[current] = None if field[1] == "(none)" else field[1]

    def candidate(self, name):
        self.prefetch_candidates([name])
        return self._candidates.get(name)

    def apt_satisfies(self, relation):
        if relation.satisfied_by(self.candidate(relation.name)):
            return True
        if relation.op is None and self.candidate(relation.name) is None:
            # A virtual package: APT can satisfy an unversioned relation through Provides.
            if relation.name not in self._virtual:
                result = run(["apt-cache", "showpkg", relation.name], check=False)
                text = result.stdout.split("Reverse Provides:", 1)
                self._virtual[relation.name] = len(text) == 2 and bool(text[1].strip())
            return self._virtual[relation.name]
        return False


# --------------------------------------------------------------------------- resolution

def resolve(selected, release, system, download):
    """Collect the release packages needed next to `selected`.

    Returns (packages, apt_relations, unresolved). Every relation is tried in
    this order: already in the transaction, already installed, satisfiable by
    APT (left to APT), satisfiable by a release asset (added and resolved too).
    """
    packages = {selected.name: selected}
    queue = [selected]
    apt_relations, unresolved = [], []
    while queue:
        package = queue.pop(0)
        system.prefetch_candidates(rel.name for group in package.depends for rel in group)
        for group in package.depends:
            text = format_group(group)
            if any(p.satisfies(rel) for rel in group for p in packages.values()):
                continue
            if any(system.installed_satisfies(rel) for rel in group):
                continue
            if any(system.apt_satisfies(rel) for rel in group):
                apt_relations.append({"package": package.name, "relation": text})
                continue
            chosen = None
            for rel in group:
                for asset in release.candidates(rel, system.host_arch):
                    if asset["package"] in packages:
                        continue  # a different version of it is already chosen
                    chosen = (rel, asset)
                    break
                if chosen:
                    break
            if not chosen:
                unresolved.append({"package": package.name, "relation": text})
                continue
            if len(packages) >= MAX_RELEASE_PACKAGES:
                raise InstallError(EXIT_DEPENDENCY_PROBLEM,
                                   f"More than {MAX_RELEASE_PACKAGES} release packages would be needed; refusing.")
            rel, asset = chosen
            print(f"  {package.name} needs {text}: using release asset {asset['name']}")
            dependency = download(asset)
            if not dependency.satisfies(rel):
                raise InstallError(EXIT_INVALID_PACKAGE,
                                   f"{asset['name']} does not provide {rel} as its file name says")
            packages[dependency.name] = dependency
            queue.append(dependency)
    return packages, apt_relations, unresolved


def is_protected(name):
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in PROTECTED_PATTERNS)


def check_simulation(text, rc, unresolved):
    """(code, message, diagnostics) for an `apt-get -s install` of the transaction."""
    diagnostics = REPORT.diagnostics(text)
    if rc != 0:
        missing = [f"{item['package']} depends on {item['relation']}" for item in unresolved]
        if missing:
            message = ("Dependencies are available neither from the configured APT repositories nor from "
                       "the driver's release: " + "; ".join(missing))
        else:
            message = "APT cannot resolve the installation: " + (
                "; ".join(line.strip() for line in diagnostics) or f"apt-get exited with {rc}")
        return EXIT_DEPENDENCY_PROBLEM, message, diagnostics
    plan = REPORT.parse_simulation(text)
    if plan["remove"]:
        names = ", ".join(item["name"] for item in plan["remove"])
        return EXIT_UNSAFE_PLAN, f"The installation would remove packages ({names}); nothing was changed.", diagnostics
    protected = sorted({item["name"] for item in plan["upgrade"] + plan["install"] if is_protected(item["name"])})
    if protected:
        return (EXIT_UNSAFE_PLAN,
                f"The installation would change protected packages ({', '.join(protected)}); nothing was changed.",
                diagnostics)
    downgraded = sorted(item["name"] for item in plan["upgrade"]
                        if version_satisfies(item["to"], "<<", item["from"]))
    if downgraded:
        return (EXIT_UNSAFE_PLAN,
                f"The installation would downgrade packages ({', '.join(downgraded)}); nothing was changed.",
                diagnostics)
    return EXIT_OK, "ok", diagnostics


# --------------------------------------------------------------------------- file conflicts

def deb_control(path):
    result = run(["dpkg-deb", "--field", path, "Package", "Version", "Replaces"], check=False)
    if result.returncode != 0:
        raise InstallError(EXIT_INVALID_PACKAGE, f"{os.path.basename(path)} is not a valid Debian package")
    return parse_control(result.stdout)


def deb_paths(path):
    """Non-directory paths a package installs (files and symlinks), as dpkg records them."""
    result = subprocess.run(["dpkg-deb", "--fsys-tarfile", path], capture_output=True)
    if result.returncode != 0:
        raise InstallError(EXIT_INVALID_PACKAGE, f"Cannot read the contents of {os.path.basename(path)}")
    paths = []
    with tarfile.open(fileobj=io.BytesIO(result.stdout)) as archive:
        for member in archive.getmembers():
            if member.isdir():
                continue
            name = member.name[2:] if member.name.startswith("./") else member.name.lstrip("/")
            if name:
                paths.append("/" + name)
    return paths


def installed_file_owners(paths):
    """{path: {package}} for the given paths, from dpkg's file lists."""
    wanted = set(paths)
    owners = {}
    info = os.path.join(os.environ.get("DPKG_ADMINDIR") or "/var/lib/dpkg", "info")
    for entry in os.listdir(info):
        if not entry.endswith(".list"):
            continue
        package = entry[:-5].split(":", 1)[0]
        with open(os.path.join(info, entry), encoding="utf-8", errors="surrogateescape") as f:
            for line in f:
                path = line.rstrip("\n")
                if path in wanted:
                    owners.setdefault(path, set()).add(package)
    return owners


def find_file_conflicts(debs, system):
    """Files dpkg would refuse to overwrite: [(new package, path, owner)].

    APT's simulation checks package relations only; dpkg refuses at unpack
    time when a new package ships a path another package owns, unless it
    Replaces that package. Packages of this transaction may replace each other's
    files (an upgrade replaces its own).
    """
    new = []
    for path in debs:
        control = deb_control(path)
        replaces = parse_relations(control.get("Replaces", ""))
        new.append((control.get("Package", ""), [rel for group in replaces for rel in group], deb_paths(path)))
    in_transaction = {name for name, _, _ in new}

    def replaced(relations, owner, owner_version):
        return any(rel.name == owner and (rel.op is None or rel.satisfied_by(owner_version)) for rel in relations)

    owners = installed_file_owners(path for _, _, paths in new for path in paths)
    conflicts = []
    shipped = {}
    for name, replaces, paths in new:
        for path in paths:
            for owner in sorted(owners.get(path, ())):
                if owner in in_transaction:
                    continue
                if replaced(replaces, owner, system.status.get(owner, (None, ""))[0]):
                    continue
                conflicts.append((name, path, owner))
            other = shipped.get(path)
            if other and other[0] != name and not replaced(replaces, other[0], None) \
                    and not replaced(other[1], name, None):
                conflicts.append((name, path, other[0]))
            shipped[path] = (name, replaces)
    return conflicts


def fetch_apt_debs(apt_args, work):
    """Paths of the package files an `apt-get <apt_args>` transaction would unpack.

    Nothing is installed: APT lists the URIs, local (file:) packages are used in
    place and remote ones are downloaded into a private cache below `work`.
    """
    archives = os.path.join(work, "archives")
    os.makedirs(os.path.join(archives, "partial"), exist_ok=True)
    base = ["apt-get", "-o", f"Dir::Cache::archives={archives}", "-y"]
    listed = run([*base, "--print-uris", *apt_args], check=False)
    if listed.returncode != 0:
        raise InstallError(EXIT_DOWNLOAD_FAILED, "APT cannot list the packages of the plan",
                           REPORT.diagnostics(listed.stdout + listed.stderr))
    paths, remote = [], []
    for uri, filename in re.findall(r"^'([^']+)' (\S+) \d+", listed.stdout, flags=re.M):
        if uri.startswith("file:"):
            paths.append(urllib.parse.unquote(urllib.parse.urlsplit(uri).path))
        else:
            remote.append(os.path.join(archives, filename))
    if remote:
        fetched = run([*base, "--download-only", *apt_args], check=False)
        if fetched.returncode != 0:
            raise InstallError(EXIT_DOWNLOAD_FAILED, "Cannot download the repository packages of the plan",
                               REPORT.diagnostics(fetched.stdout + fetched.stderr))
        missing = [path for path in remote if not os.path.isfile(path)]
        if missing:
            raise InstallError(EXIT_DOWNLOAD_FAILED, f"APT did not download {', '.join(map(os.path.basename, missing))}")
        paths += remote
    return paths


def describe_conflicts(conflicts):
    by_pair = {}
    for name, path, owner in conflicts:
        by_pair.setdefault((name, owner), []).append(path)
    parts = []
    for (name, owner), paths in sorted(by_pair.items()):
        more = f" and {len(paths) - 1} more" if len(paths) > 1 else ""
        parts.append(f"{name} would overwrite {paths[0]}{more} from {owner}")
    return "; ".join(parts)


def package_states(names):
    states = {}
    if not names:
        return states
    result = run(["dpkg-query", "-W", "-f=${Package}\t${Version}\t${db:Status-Abbrev}\n", *sorted(names)], check=False)
    for line in result.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) >= 3:
            states[parts[0]] = {"version": parts[1], "status": parts[2].strip()}
    return states


def not_configured(states, names):
    """Names whose dpkg state is not 'installed' (Status-Abbrev ii/hi)."""
    bad = []
    for name in sorted(names):
        state = states.get(name)
        if not state or state["status"][1:2] != "i" or state["status"][2:3].strip():
            bad.append(f"{name} ({state['status'] if state else 'not installed'})")
    return bad


# --------------------------------------------------------------------------- main flow

class Run:
    def __init__(self, url, asset, log_dir, dry_run, update):
        self.url, self.asset_name = url, asset
        self.log_dir, self.dry_run, self.update = log_dir, dry_run, update
        self.report = {"outcome": None, "errorCode": None, "exitCode": EXIT_OK, "message": None,
                       "asset": asset, "releaseTag": None, "selected": None, "releasePackages": [],
                       "aptDependencies": [], "unresolved": [], "plannedChanges": None,
                       "notConfigured": [], "fileConflicts": [], "dpkgAuditBefore": [], "diagnostics": []}

    def log_path(self, name):
        return os.path.join(self.log_dir, name)

    def write_log(self, name, text):
        with open(self.log_path(name), "w", encoding="utf-8") as f:
            f.write(text)

    def finish(self, outcome, code, message, diagnostics=()):
        self.report.update(outcome=outcome, exitCode=code, errorCode=CODES.get(code), message=message,
                           diagnostics=list(diagnostics)[: REPORT.MAX_DIAGNOSTIC_LINES])
        with open(self.log_path("report.json"), "w", encoding="utf-8") as f:
            json.dump(self.report, f, indent=2)
            f.write("\n")
        print(message)
        for line in self.report["diagnostics"]:
            print(f"  {line}")
        print(f"PINS_INDI_INSTALL_RESULT outcome={outcome} code={CODES.get(code) or 'SUCCESS'}")
        return code

    def execute(self):
        shutil.rmtree(self.log_dir, ignore_errors=True)
        os.makedirs(self.log_dir, exist_ok=True)
        os.chmod(self.log_dir, 0o755)
        work = tempfile.mkdtemp(prefix="pins-indi3rdparty-")
        # APT reads local packages as its unprivileged _apt user.
        os.chmod(work, 0o755)
        try:
            return self._execute(work)
        except InstallError as exc:
            return self.finish("failed", exc.code, exc.message, exc.diagnostics)
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def _execute(self, work):
        tag = validate_asset_url(self.url, self.asset_name)
        self.report["releaseTag"] = tag
        host_arch = run(["dpkg", "--print-architecture"]).stdout.strip()

        audit = run(["dpkg", "--audit"], check=False).stdout.strip()
        if audit:
            self.report["dpkgAuditBefore"] = audit.splitlines()[:REPORT.MAX_DIAGNOSTIC_LINES]
            print("Packages that are not fully installed before this installation:")
            print(audit)

        print(f"Reading the asset list of release {tag}...")
        release = load_release(tag)
        selected_asset = release.assets.get(self.asset_name)
        if selected_asset is None or selected_asset["url"] != self.url:
            raise InstallError(EXIT_INVALID_REQUEST, f"{self.asset_name} is not an asset of release {tag}")

        if self.update:
            print("Refreshing APT package lists...")
            result = run(["apt-get", "-o", "DPkg::Lock::Timeout=120", "update"], check=False)
            if result.returncode != 0:
                print("Warning: apt-get update failed; resolving with the existing package lists.")
                for line in REPORT.diagnostics(result.stdout + result.stderr)[:5]:
                    print(f"  {line}")

        system = SystemState(host_arch).load()

        def download(asset):
            print(f"Downloading {asset['name']}...")
            return inspect_package(download_asset(asset, work), asset, host_arch)

        selected = download(selected_asset)
        self.report["selected"] = selected.summary()
        print(f"Resolving dependencies of {selected.name} {selected.version}...")
        packages, apt_relations, unresolved = resolve(selected, release, system, download)
        extra = [p for name, p in packages.items() if name != selected.name]
        self.report["releasePackages"] = [p.summary() for p in extra]
        self.report["aptDependencies"] = apt_relations
        self.report["unresolved"] = unresolved
        if extra:
            print("Release packages added to the installation: "
                  + ", ".join(f"{p.name} {p.version}" for p in extra))
        else:
            print("No additional release packages needed.")

        paths = [selected.path] + [p.path for p in extra]
        print("Simulating the installation...")
        # APT refuses any install while a package is left unconfigured (for
        # example this driver, unpacked by an earlier failed install), even when
        # the requested packages fix it, unless --fix-broken is given. The
        # simulation still has to pass every check below, and the real run
        # keeps --no-remove, so this can only add or upgrade packages.
        fix_broken = ["--fix-broken"] if audit else []
        if fix_broken:
            print("Completing the unconfigured packages listed above in the same transaction (--fix-broken, no removals).")
        sim = run(["apt-get", "-s", *APT_SIMULATE_ARGS, *fix_broken, *paths], check=False)
        sim_text = sim.stdout + sim.stderr
        self.write_log("simulation.txt", sim_text)
        self.report["plannedChanges"] = REPORT.parse_simulation(sim_text)
        code, message, diagnostics = check_simulation(sim_text, sim.returncode, unresolved)
        if code != EXIT_OK:
            raise InstallError(code, message, diagnostics)
        if unresolved:
            print("Note: APT resolves relations the pre-check could not: "
                  + "; ".join(f"{u['package']} -> {u['relation']}" for u in unresolved))
        planned = self.report["plannedChanges"]
        for kind in ("install", "upgrade"):
            for item in planned[kind]:
                print(f"  will {kind} {item['name']} {item['to']}")

        # Packages APT takes from repositories are fetched into a private cache
        # (nothing is installed) so that their files are checked too.
        debs = {os.path.realpath(path) for path in paths}
        if any(item["name"] not in packages for item in planned["install"] + planned["upgrade"]):
            print("Fetching the repository packages of the plan for the file check...")
            debs |= {os.path.realpath(path) for path in fetch_apt_debs([*APT_SIMULATE_ARGS, *fix_broken, *paths], work)}
        debs = sorted(debs)
        print("Checking that no package overwrites files of installed packages...")
        conflicts = find_file_conflicts(debs, system)
        if conflicts:
            self.report["fileConflicts"] = [{"package": n, "path": p, "owner": o} for n, p, o in conflicts]
            raise InstallError(
                EXIT_FILE_CONFLICT,
                f"Nothing was changed: {describe_conflicts(conflicts)}. dpkg would refuse this installation and leave "
                "the driver half-installed. The driver release has to declare these files (Replaces/Conflicts) or "
                "stop shipping them.",
                [f"{n}: {p} (owned by {o})" for n, p, o in conflicts],
            )

        if self.dry_run:
            return self.finish("planned", EXIT_OK, "Dry run: the installation is possible; nothing was changed.")

        print("Installing...")
        install_log = []
        proc = subprocess.Popen(["apt-get", "-o", "DPkg::Lock::Timeout=120", "-y", *APT_INSTALL_ARGS, *fix_broken, *paths],
                                env=_env(), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        for line in proc.stdout:
            sys.stdout.write(line)
            sys.stdout.flush()
            install_log.append(line)
        rc = proc.wait()
        self.write_log("install.log", "".join(install_log))

        touched = set(packages) | {item["name"] for item in planned["install"] + planned["upgrade"]}
        states = package_states(touched)
        bad = not_configured(states, touched)
        self.report["notConfigured"] = bad
        audit_after = run(["dpkg", "--audit"], check=False).stdout.strip()
        self.write_log("dpkg-audit-after.txt", audit_after + "\n" if audit_after else "")
        if rc != 0:
            raise InstallError(
                EXIT_APT_FAILED,
                f"apt-get install failed with exit code {rc}; it was not retried. "
                + (f"Not fully installed: {', '.join(bad)}. " if bad else "")
                + "Run the system upgrade, which completes interrupted installations, or reinstall the driver.",
                REPORT.diagnostics("".join(install_log)) + audit_after.splitlines(),
            )
        if bad:
            raise InstallError(EXIT_NOT_CONFIGURED,
                               f"Installation finished, but packages are not fully configured: {', '.join(bad)}",
                               audit_after.splitlines())

        # Dependencies pulled from the release are automatic like APT's own, so
        # removing the driver can remove them again; existing marks are kept.
        newly = sorted(p.name for p in extra if p.name not in system.installed)
        if newly:
            result = run(["apt-mark", "auto", *newly], check=False)
            if result.returncode != 0:
                print(f"Warning: could not mark {', '.join(newly)} as automatically installed.")

        versions = ", ".join(f"{name} {states[name]['version']}" for name in sorted(packages) if name in states)
        return self.finish("installed", EXIT_OK, f"Installed and configured: {versions}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("install", help="download, resolve, simulate and install an asset")
    p.add_argument("--url", required=True)
    p.add_argument("--asset", required=True)
    p.add_argument("--dry-run", action="store_true", help="stop after the simulation")
    p.add_argument("--no-update", action="store_true", help="skip apt-get update")
    p = sub.add_parser("check-apt-files",
                       help="refuse an apt-get transaction whose packages overwrite files of installed packages")
    p.add_argument("apt_args", nargs=argparse.REMAINDER, help="apt-get arguments, e.g. install -f --no-remove")
    p = sub.add_parser("validate-url", help="check a release asset URL")
    p.add_argument("--url", required=True)
    p.add_argument("--asset", required=True)
    args = parser.parse_args(argv)

    if args.command == "check-apt-files":
        apt_args = [a for a in args.apt_args if a != "--"]
        work = tempfile.mkdtemp(prefix="pins-file-check-")
        try:
            host_arch = run(["dpkg", "--print-architecture"]).stdout.strip()
            debs = fetch_apt_debs(apt_args, work)
            conflicts = find_file_conflicts(debs, SystemState(host_arch).load()) if debs else []
        except InstallError as exc:
            print(exc.message)
            return exc.code
        finally:
            shutil.rmtree(work, ignore_errors=True)
        if conflicts:
            print(describe_conflicts(conflicts))
            return EXIT_FILE_CONFLICT
        return EXIT_OK

    if args.command == "validate-url":
        try:
            print(validate_asset_url(args.url, args.asset))
        except InstallError as exc:
            print(exc.message)
            return exc.code
        return EXIT_OK

    log_dir = os.environ.get("PINS_INDI_INSTALL_LOG_DIR", "/var/log/pins-indi-install")
    return Run(args.url, args.asset, log_dir, args.dry_run, not args.no_update).execute()


if __name__ == "__main__":
    sys.exit(main())
