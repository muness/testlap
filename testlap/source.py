"""Pin a pull request or local revision to a commit, then download CI's build of it or build it here."""
import contextlib
import fcntl
import gzip
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import struct
import subprocess
import tarfile
import time
import zipfile
import zlib

from .common import Refuse, read_json, require, run, sha256, write_json

REPO = "aurora-silicon/linux"
COMMIT = re.compile(r"[0-9a-f]{40}")
RELEASE = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+[A-Za-z0-9._+-]*")
MODULES = Path("/usr/lib/modules")
OS_FIRMWARE = Path("/proc/device-tree/chosen/asahi,os-fw-version")
GIB = 1 << 30

# These two workflows upload the output of the project's kernel-release-build.sh with its checksums.
# kernel-dist artifacts are left out: they have no checksums, keep the device trees in a nested archive, and are
# started by hand on main, so GitHub records main's commit for them and not the one that was built.
WORKFLOWS = ("kernel-release.yml", "kernel-xbuild.yml")
ARTIFACT = re.compile(r"kernel-(?:none|edge|nightly|stable|xbuild)-([0-9a-f]{40})")

TOOLS = ("bc", "bindgen", "bison", "clang", "cpio", "depmod", "flex", "git", "ld.lld", "llvm-objcopy", "make",
         "openssl", "pahole", "perl", "rustc", "zstd")
TOOLS_HINT = ("On Omarchy: sudo pacman -S --needed base-devel bc clang cpio lld llvm pahole rust rust-bindgen "
              "rust-src")
# The project measured 23 GB of objects for its configuration; the rest is the source and the packed result.
BUILD_SPACE = 40 * GIB


# GitHub

class Missing(Refuse):
    """GitHub has no such thing."""


def gh(*args, output=subprocess.PIPE):
    try:
        done = subprocess.run(["gh", *args], stdout=output, stderr=subprocess.PIPE)
    except FileNotFoundError:
        raise Refuse("Testlap needs GitHub's command line tool, gh. Install it (the package is called github-cli on "
                     "Omarchy, gh on Fedora), then run: gh auth login") from None
    words = done.stderr.decode(errors="replace").strip().splitlines()
    if done.returncode == 0:
        return done.stdout
    said = next((w for w in words if "HTTP " in w), words[-1] if words else f"exit {done.returncode}")
    if done.returncode == 4 or "HTTP 401" in said:
        raise Refuse("You are not logged in to GitHub. Run: gh auth login")
    if "HTTP 404" in said:
        raise Missing(f"GitHub did not find it: {args[-1]}")
    if "HTTP 410" in said:
        raise Refuse("GitHub has deleted this build because it expired. Build the kernel on this Mac instead.")
    raise Refuse(f"GitHub did not answer as expected: {said}")


def api(path):
    return json.loads(gh("api", path))


def resolve(pr, repo=REPO):
    """What the pull request is right now. `commit` is the exact head to approve."""
    path = f"repos/{repo}/pulls/{int(pr)}"
    try:
        data = api(path)
        # GitHub works out whether it merges only after someone asks.
        for _ in range(4):
            if data["state"] != "open" or data["mergeable"] is not None:
                break
            time.sleep(2)
            data = api(path)
    except Missing:
        raise Refuse(f"There is no pull request {pr} in {repo}, or you can't see it.") from None
    files = gh("api", "--paginate", "--jq", ".[].filename | @json", f"{path}/files?per_page=100")
    return {
        "repo": repo, "pr": data["number"], "title": data["title"], "author": data["user"]["login"],
        "commit": data["head"]["sha"], "base": data["base"]["sha"],
        "state": "MERGED" if data["merged"] else data["state"].upper(),
        "files": [json.loads(line) for line in files.decode().splitlines()],
        "merges_cleanly": data["mergeable"]}   # None: GitHub has not said


def merged_with(repo, built, commit):
    """The other parent if `built` is GitHub's merge of `commit` into its base branch, else None."""
    try:
        parents = [p["sha"] for p in api(f"repos/{repo}/git/commits/{built}")["parents"]]
    except Missing:
        return None
    return parents[0] if len(parents) == 2 and parents[1] == commit else None


def find_build(repo, commit, allow_merge=False):
    """CI's kernel for exactly this commit, or None.

    kernel-xbuild builds a pull request merged into main, which holds code besides the approved commit. Such a build
    is returned only with allow_merge; then `built_commit` differs from `commit`.
    """
    require(COMMIT.fullmatch(commit), f"Not a full commit: {commit}")
    found = []
    for workflow in WORKFLOWS:
        try:
            runs = api(f"repos/{repo}/actions/workflows/{workflow}/runs?head_sha={commit}&per_page=100")
        except Missing:
            continue
        for ci in runs["workflow_runs"]:
            if (ci["head_sha"] != commit or ci["repository"]["full_name"].lower() != repo.lower()
                    or ci["conclusion"] == "skipped"):
                continue
            for item in api(f"repos/{repo}/actions/runs/{ci['id']}/artifacts?per_page=100")["artifacts"]:
                name = ARTIFACT.fullmatch(item["name"])
                if not name or item["expired"]:
                    continue
                built, base = name[1], None
                if built != commit:
                    base = merged_with(repo, built, commit) if allow_merge else None
                    if not base:
                        continue
                found.append({
                    "repo": repo, "commit": commit, "built_commit": built, "merged_with": base,
                    "artifact": item["id"], "artifact_name": item["name"], "digest": item.get("digest"),
                    "size": item["size_in_bytes"], "created": item["created_at"], "expires": item["expires_at"],
                    "run_url": ci["html_url"], "run_result": ci["conclusion"] or ci["status"]})
    return max(found, key=lambda b: (b["built_commit"] == commit, b["created"]), default=None)


# Checking and unpacking a build

def need_space(folder, size, what):
    free = shutil.disk_usage(folder).free
    require(free >= size, f"{what} needs {size / GIB:.0f} GiB free, but {folder} has {free / GIB:.0f} GiB. "
                          "Free some space and try again.")


@contextlib.contextmanager
def new_build(lap_dir):
    """A folder that becomes build/ only once everything in it is complete."""
    part, final = Path(lap_dir) / "build.part", Path(lap_dir) / "build"
    shutil.rmtree(part, ignore_errors=True)
    part.mkdir(parents=True)
    try:
        yield part
        shutil.rmtree(final, ignore_errors=True)
        part.rename(final)
    except OSError as why:
        raise Refuse(f"Could not write the build to {part}: {why.strerror}.") from why
    finally:
        shutil.rmtree(part, ignore_errors=True)


def members(archive):
    """Yield (path, entry, tar) for the files and folders of a .tar.zst; refuse one that holds anything else."""
    with subprocess.Popen(["zstd", "-dcq", "--", archive], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as unzstd:
        with tarfile.open(fileobj=unzstd.stdout, mode="r|") as tar:
            for entry in tar:
                path = PurePosixPath(entry.name)
                why = None
                if path.is_absolute() or ".." in path.parts:
                    why = "points outside its folder"
                elif not (entry.isreg() or entry.isdir()):
                    why = "is a link or a device, not a file"
                elif entry.mode & 0o6000:
                    why = "would run with another user's rights"
                require(not why, f"The build is not safe to unpack: {entry.name!r} {why}.")
                yield path, entry, tar
        # Read the padding too, or zstd reports a broken pipe instead of its real result.
        while unzstd.stdout.read(1 << 20):
            pass
    require(unzstd.returncode == 0, f"{Path(archive).name} is damaged.")


def pack_modules(archive, target):
    """Write the module tree again with only what we checked, owned by root. Return its kernel release."""
    release, modules = None, 0
    with subprocess.Popen(["zstd", "-q", "-T0", "-f", "-o", target], stdin=subprocess.PIPE) as pack:
        with tarfile.open(fileobj=pack.stdin, mode="w|") as out:
            for path, entry, tar in members(archive):
                parts = path.parts
                if entry.isdir() and parts in ((), ("lib",), ("lib", "modules")):
                    continue
                require(parts[:2] == ("lib", "modules") and len(parts) > 2,
                        f"The build's module archive holds something else: {entry.name!r}.")
                release = release or parts[2]
                require(parts[2] == release, f"The build holds modules for two kernels: {release} and {parts[2]}.")
                clean = tarfile.TarInfo(str(path))
                clean.mtime = entry.mtime
                if entry.isdir():
                    clean.type, clean.mode = tarfile.DIRTYPE, 0o755
                    out.addfile(clean)
                else:
                    clean.size, clean.mode = entry.size, 0o644
                    out.addfile(clean, tar.extractfile(entry))
                    modules += ".ko" in path.suffixes
    require(pack.returncode == 0, "Packing the modules failed. Is the disk full?")
    require(modules, "The build has no kernel modules.")
    return release


def unpack_dtbs(archive, folder):
    folder.mkdir()
    for path, entry, tar in members(archive):
        if entry.isreg() and path.suffix == ".dtb":
            target = folder / path
            target.parent.mkdir(parents=True, exist_ok=True)
            with open(target, "wb") as f:
                shutil.copyfileobj(tar.extractfile(entry), f)


def image_release(path):
    data = Path(path).read_bytes()
    require(data[56:60] == b"ARM\x64", "The build's Image is not an uncompressed arm64 kernel.")
    found = set(re.findall(rb"Linux version (\S+) \(\S+@\S+\) \(", data))
    require(len(found) == 1, "Can't tell which kernel release the build's Image is.")
    return found.pop().decode(errors="replace")


def check_config(path, release):
    """A configuration names only the version and its own suffix, so check that the release is built from them."""
    text = Path(path).read_text(encoding="utf-8")
    version = re.search(r"^# Linux/arm64 (\S+) Kernel Configuration$", text, re.M)
    suffix = re.search(r'^CONFIG_LOCALVERSION="(.*)"$', text, re.M)
    rest = release.removeprefix(version[1]) if version else release
    require(version and rest != release and not re.match(r"[0-9.]", rest) and (not suffix or suffix[1] in rest),
            f"The build's parts don't belong together: the kernel is {release}, the configuration is for "
            f"{version[1] if version else 'something else'}{suffix[1] if suffix else ''}.")


def finish(part, modules_release, record):
    """Check that the kernel, its modules and its configuration belong together, and write build.json."""
    release = image_release(part / "Image")
    require(release == modules_release,
            f"The build's parts don't belong together: the kernel is {release}, the modules are for {modules_release}.")
    require(RELEASE.fullmatch(release) and len(release) <= 64, f"Not a usable kernel release: {release!r}")
    check_config(part / "config", release)
    record = {"schema": 1, **record, "release": release,
              "files": {name: sha256(part / name) for name in ("Image", "modules.tar.zst", "config")}}
    write_json(part / "build.json", record)
    return record


def release_installed(release):
    """CI gives every test build of one version the same release, so two laps can clash."""
    return (MODULES / release).exists()


def unpack(archive, part, commit):
    """Take the kernel out of a downloaded artifact into part. Return the release of its modules."""
    raw = part / "raw"
    raw.mkdir(exist_ok=True)
    sums = {}

    def take(name):
        found = [i for i in z.infolist() if i.filename == name]
        require(len(found) == 1, f"The downloaded build has no {name}.")
        with z.open(found[0]) as src, open(raw / name, "wb") as dst:
            shutil.copyfileobj(src, dst, 1 << 20)
        require(name == "SHA256SUMS" or sums.get(name) == sha256(raw / name),
                f"{name} in the downloaded build does not match its checksum. Try again.")
        return raw / name

    try:
        with zipfile.ZipFile(archive) as z:
            for line in take("SHA256SUMS").read_text().splitlines():
                digest, _, name = line.partition(" ")
                sums[name.lstrip(" *")] = digest
            built = take("source.commit").read_text().strip()
            require(built == commit, f"This build was made from {built[:40]!r}, not from {commit}.")
            release = take("kernel.release").read_text().strip()
            require(RELEASE.fullmatch(release), f"Not a usable kernel release: {release!r}")
            with gzip.open(take(f"Image-{release}.gz")) as src, open(part / "Image", "wb") as dst:
                shutil.copyfileobj(src, dst, 1 << 20)
            take(f"config-{release}").rename(part / "config")
            unpack_dtbs(take(f"dtbs-{release}.tar.zst"), part / "dtbs")
            found = pack_modules(take(f"modules-{release}.tar.zst"), part / "modules.tar.zst")
    except (zipfile.BadZipFile, tarfile.TarError, gzip.BadGzipFile, zlib.error, EOFError, UnicodeDecodeError):
        raise Refuse("The downloaded build is damaged. Try again.") from None
    shutil.rmtree(raw)
    return found


def fetch(lap_dir, build, progress=print):
    """Download what find_build found and write build/. The result also says if its release is already installed."""
    with new_build(lap_dir) as part:
        need_space(part, 4 * build["size"] + GIB, "Downloading this build")
        progress(f"Downloading CI's kernel ({build['size'] / 1e6:.0f} MB)")
        if build["run_result"] not in ("success", "in_progress"):
            progress(f"CI's own run ended as {build['run_result']}: {build['run_url']}")
        (part / "raw").mkdir()
        archive = part / "raw/artifact.zip"
        with open(archive, "wb") as f:
            gh("api", f"repos/{build['repo']}/actions/artifacts/{build['artifact']}/zip", output=f)
        require(build["digest"] in (None, "sha256:" + sha256(archive)),
                "The download does not match the checksum GitHub recorded. Try again.")
        progress("Checking and unpacking it")
        modules_release = unpack(archive, part, build["built_commit"])
        record = finish(part, modules_release, {
            "origin": "ci", "config_from": "the CI build",
            **{k: build[k] for k in ("repo", "commit", "built_commit", "merged_with", "artifact", "artifact_name",
                                     "digest", "run_url", "run_result")}})
    return {**record, "release_installed": release_installed(record["release"])}


# Device trees

def properties(blob):
    """Yield (node number, name, value) from a device tree blob, the root's (node 0) first."""
    magic, _, at, strings = struct.unpack_from(">4I", blob)
    if magic != 0xD00DFEED:
        raise ValueError("not a device tree")
    count, inside = 0, []
    while True:
        token, = struct.unpack_from(">I", blob, at)
        at += 4
        if token == 1:      # a node starts
            at = (blob.index(b"\0", at) + 4) & ~3
            inside.append(count)
            count += 1
        elif token == 2:    # a node ends
            inside.pop()
        elif token == 3:    # a property
            size, name = struct.unpack_from(">2I", blob, at)
            name = blob[strings + name:blob.index(b"\0", strings + name)].decode("ascii")
            yield inside[-1], name, blob[at + 8:at + 8 + size]
            at = (at + 8 + size + 3) & ~3
        elif token == 9:    # the tree ends
            return
        elif token != 4:
            raise ValueError("damaged device tree")


def first_compatible(blob):
    try:
        for node, name, value in properties(blob):
            if node:
                break       # a node's own properties come before its children
            if name == "compatible":
                return value.split(b"\0")[0].decode()
    except (struct.error, ValueError, IndexError):
        pass
    return None


def firmware_rank(blob, firmware):
    """How well a tree suits the Mac's OS firmware: 0 not at all, 1 general, 2 made for it.

    Some boards have a second tree for newer firmware under the same compatible string. These are the rules Aura,
    the boot loader, chooses by (src/payload_profile.h).
    """
    version = tuple(int(n) for n in re.findall(r"[0-9]+", firmware)[:3])
    nodes = {}
    for node, name, value in properties(blob):
        nodes.setdefault(node, {})[name] = value
    for node in nodes.values():
        if "apple,rtkit-keep-running" in node and b"apple,t8112-mtp" in node.get("compatible", b"").split(b"\0"):
            return 2 if version >= (27,) else 0
        if "apple,j613-25g83-profile" in node:
            return 2 if version == (26, 6, 2) else 0
    return 1


def pick_dtb(lap_dir, board, os_firmware=None):
    """Write build/board.dtb, the device tree for this Mac. os_firmware defaults to the running Mac's."""
    build = Path(lap_dir) / "build"
    if os_firmware is None:
        os_firmware = OS_FIRMWARE.read_bytes().split(b"\0")[0].decode() if OS_FIRMWARE.exists() else ""
    ranked = {}
    for path in sorted((build / "dtbs").rglob("*.dtb")):
        blob = path.read_bytes()
        if first_compatible(blob) == board:
            ranked.setdefault(firmware_rank(blob, os_firmware), {}).setdefault(blob, path)
    require(ranked, f"This build has no device tree for this Mac ({board}), so it can't start here.")
    best = ranked.get(max(ranked)) if max(ranked) else None
    require(best, f"This build has no device tree for this Mac ({board}) with firmware {os_firmware or 'unknown'}.")
    require(len(best) == 1, f"This build has several different device trees for this Mac ({board}): "
                            f"{', '.join(p.name for p in best.values())}. Testlap can't tell which one is right.")
    (blob, path), = best.items()
    (build / "board.dtb").write_bytes(blob)
    write_json(build / "build.json", {**read_json(build / "build.json"), "board": board,
                                      "dtb": str(path.relative_to(build / "dtbs"))})
    return build / "board.dtb"


# Local revisions

def _local_env():
    # Don't let a partial clone fetch missing objects or replacement refs change what an approved SHA means.
    env = dict(os.environ, GIT_ALLOW_PROTOCOL="file", GIT_NO_LAZY_FETCH="1", GIT_NO_REPLACE_OBJECTS="1")
    # Inherited Git overrides would redirect even `git -C cache clean` to the caller's worktree.
    for key in ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY"):
        env.pop(key, None)
    return env


def resolve_local(checkout, revision):
    """Resolve the name once. Only committed changes relative to the first parent select checks."""
    checkout = Path(checkout).expanduser() if checkout else None
    require(checkout and (checkout / ".git").exists(), "Choose a local Git checkout.")
    require(revision and not revision.startswith("-") and "\0" not in revision, "Choose a Git revision, not an option.")
    env = _local_env()

    def git(*args):
        try:
            done = subprocess.run(["git", "-C", checkout, *args], capture_output=True, env=env)
        except FileNotFoundError:
            raise Refuse("Install git to prepare a local commit.") from None
        if done.returncode:
            raise Refuse(done.stderr.decode(errors="replace").strip() or "Git could not read the local checkout.")
        # rev-parse can succeed with a warning when a branch and a tag have the same name.
        if args[0] == "rev-parse" and done.stderr:
            raise Refuse(f"Git could not unambiguously resolve {revision!r}. Use the full commit instead.")
        return done.stdout

    commit = git("rev-parse", "--verify", "--end-of-options", revision + "^{commit}").decode().strip()
    require(COMMIT.fullmatch(commit), f"Not a full commit: {commit}")
    # Git's history walkers hide parents at a shallow boundary. The object itself never does.
    headers = git("cat-file", "commit", commit).partition(b"\n\n")[0]
    parent = re.search(rb"^parent (.+)$", headers, re.M)
    base = parent[1].decode() if parent else None
    if base:
        require(COMMIT.fullmatch(base), f"Invalid parent for {commit}.")
        try:
            paths = git("diff-tree", "-r", "-z", "--name-only", "--no-renames", base, commit, "--")
        except Refuse as err:
            raise Refuse(f"Cannot compare {commit} with its first parent {base}. "
                         f"Make sure both are available locally (check for a shallow checkout).\n{err}") from None
    else:
        paths = git("ls-tree", "-r", "-z", "--name-only", commit)
    title = git("show", "-s", "--no-show-signature", "--format=%s", "--encoding=UTF-8", commit, "--")
    try:
        return {"repo": None, "pr": None, "commit": commit, "base": base, "title": title.decode().rstrip("\n"),
                "files": paths.decode().split("\0")[:-1]}
    except UnicodeDecodeError:
        raise Refuse("The commit subject or a changed file name is not UTF-8.") from None


# Building here

def cache_dir():
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "testlap"


def get_source(tree, commit, source, repo, progress):
    """Put exactly this commit in Testlap's own checkout. The user's checkout is only read."""
    env = _local_env() if repo is None else None

    def has(where):
        obj = subprocess.run(["git", "-C", where, "cat-file", "-t", commit], capture_output=True, env=env)
        return obj.returncode == 0 and obj.stdout == b"commit\n"

    checkout = Path(source).expanduser().resolve() if source else None
    if checkout:
        require(not checkout.is_relative_to(tree.resolve()),
                "Choose a source checkout outside Testlap's disposable build tree.")
    if repo is None:
        require(COMMIT.fullmatch(commit), f"Not a full commit: {commit}")
        require(checkout and (checkout / ".git").exists() and has(checkout),
                f"The approved commit {commit} is not available in the local checkout.")

    if not (tree / ".git").is_dir():
        tree.mkdir(parents=True, exist_ok=True)
        run("git", "init", "-q", tree, env=env)
    if not has(tree):
        if repo is None or (checkout and has(checkout)):
            progress(f"Copying the source from {source}")
            # A commit that is not the tip of a branch is only handed out when asked this way.
            where = ["--upload-pack=git -c uploadpack.allowAnySHA1InWant=true upload-pack",
                     checkout]
        else:
            progress(f"Downloading the source from github.com/{repo} (about 300 MB)")
            where = [f"https://github.com/{repo}"]
        run("git", "-C", tree, "fetch", "-q", "--no-tags", "--depth=1", *where, commit, env=env)
    run("git", "-C", tree, "checkout", "-q", "--force", "--detach", commit, env=env)
    run("git", "-C", tree, "clean", "-qffdx", env=env)
    require(run("git", "-C", tree, "rev-parse", "HEAD", env=env).strip() == commit, f"Could not check out {commit}.")


def options(text):
    """CONFIG_ options that are set, with their values."""
    return dict(re.findall(r"^(CONFIG_\w+)=(.*)$", text, re.M))


def object_dir(fast):
    # Switching profiles in one output tree invalidates most of the previous build.
    return cache_dir() / ("objects-dist" if fast else "objects")


def distribution_config(configs, make):
    """Use the approved tree's distribution recipe, not the host's currently loaded modules."""
    targets = ("aurora_dist_defconfig", "asahi.config", "aurora-dist.config")
    missing = [name for name in targets if not (configs / name).is_file()]
    require(not missing, f"This commit lacks {', '.join(missing)}. Try again without --fast.")
    make(*targets)
    # As in Aurora's distribution check, the last fragment wins, including explicit exclusions.
    wanted = {}
    for name in targets[1:]:
        text = (configs / name).read_text()
        wanted.update(options(text))
        wanted.update(dict.fromkeys(re.findall(r"^# (CONFIG_\w+) is not set$", text, re.M), "n"))
    return wanted


def configure(lap_id, commit, source=None, jobs=None, progress=print, repo=REPO, log=None, *,
              fast=False, compiler_cache=None):
    """Get the source and configure it. Return (make, object folder, release, where the configuration came from)."""
    if compiler_cache is not None:
        require(compiler_cache in ("ccache", "sccache") and shutil.which(compiler_cache),
                f"Install {compiler_cache} or omit --compiler-cache.")
    tree, out = cache_dir() / "linux", object_dir(fast)
    get_source(tree, commit, source, repo, progress)
    out.mkdir(exist_ok=True)
    suffix = f"-testlap-{lap_id}"
    # Compiling needs up to 2 GiB for each job.
    jobs = jobs or max(1, min(os.cpu_count(), os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") // (2 * GIB)))
    argv = ["nice", "-n", "10", "make", "-C", tree, f"O={out}", "ARCH=arm64", "LLVM=1", f"LOCALVERSION={suffix}",
            # The kernel says who built it, and its log ends up in public reports.
            "KBUILD_BUILD_USER=testlap", "KBUILD_BUILD_HOST=testlap", f"-j{jobs}"]
    if compiler_cache:
        argv.append(f"CC={compiler_cache} clang")
        progress(f"Using {compiler_cache} for the kernel's C compiler.")

    def make(*args):
        with open(log or os.devnull, "a", encoding="utf-8") as f:
            done = subprocess.run([*argv, *args], stdout=f, stderr=subprocess.STDOUT)
        require(done.returncode == 0, f"Building the kernel failed at: make {' '.join(map(str, args))}. "
                                      f"The reason is near the end of {log}")

    configs, running = tree / "arch/arm64/configs", Path("/proc/config.gz")
    if fast:
        config_from = "Aurora distribution configuration (aurora_dist_defconfig, asahi.config, aurora-dist.config)"
        progress(f"Building with the {config_from}.")
        wanted = distribution_config(configs, make)
    elif (configs / "aurora_defconfig").is_file() and (configs / "asahi.config").is_file():
        make("aurora_defconfig", "asahi.config")
        config_from = "the project's configuration in this commit (aurora_defconfig and asahi.config), as in CI"
        wanted = options((configs / "asahi.config").read_text())
    else:
        require(running.exists(), "This commit has no Aurora configuration, and the running kernel does not show its own.")
        text = gzip.decompress(running.read_bytes()).decode()
        (out / ".config").write_text(text)
        config_from = f"the running kernel's configuration ({os.uname().release})"
        # Another version lacks some options. Losing Rust would silently lose the graphics driver.
        wanted = {k: v for k, v in options(text).items() if k == "CONFIG_RUST"}
    # Only LOCALVERSION above may name this kernel, and a distribution's key files are not here.
    run(tree / "scripts/config", "--file", out / ".config", "--set-str", "LOCALVERSION", "",
        "--disable", "LOCALVERSION_AUTO", "--set-str", "MODULE_SIG_KEY", "certs/signing_key.pem",
        "--set-str", "SYSTEM_TRUSTED_KEYS", "")
    make("olddefconfig")
    have = options((out / ".config").read_text())
    lost = sorted(k for k, v in wanted.items() if have.get(k, '""' if v == '""' else "n") != v)
    if "CONFIG_RUST" in {*have, *lost}:
        # Kconfig accepts broken Rust tools; without this the build stops much later.
        check = subprocess.run([*argv, "rustavailable"], capture_output=True, text=True)
        why = [line.strip("* ") for line in check.stderr.splitlines() if line.startswith("***")]
        require(check.returncode == 0, "The Rust tools here can't build this kernel: "
                                       f"{' '.join(w for w in why if w).split(' Please see')[0]}\n{TOOLS_HINT}"
                                       "\nIf you installed Rust with rustup: rustup component add rust-src")
    require(not lost, f"The build tools here can't build parts this Mac needs: {', '.join(lost)}")
    release = run(*argv, "-s", "--no-print-directory", "kernelrelease").strip()
    require(release.endswith(suffix) and RELEASE.fullmatch(release) and len(release) <= 64,
            f"Unexpected kernel release: {release!r}")
    return make, out, release, config_from


def build_local(lap_dir, commit, source=None, jobs=None, progress=print, repo=REPO, *,
                fast=False, compiler_cache=None):
    """Build in Testlap's cache. With repo=None, the approved commit must be available in `source` locally."""
    lap_dir, cache = Path(lap_dir), cache_dir()
    require(COMMIT.fullmatch(commit), f"Not a full commit: {commit}")
    missing = [tool for tool in TOOLS if not shutil.which(tool)]
    require(not missing, f"Building a kernel here needs tools that are missing: {', '.join(missing)}.\n{TOOLS_HINT}")
    cache.mkdir(parents=True, exist_ok=True)
    with open(cache / "lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refuse("Testlap is already building a kernel. Wait for it to finish.") from None
        # The objects of an earlier build are used again, so they need no new space.
        if not (object_dir(fast) / "vmlinux").exists():
            need_space(cache, BUILD_SPACE, "Building a kernel")
        with new_build(lap_dir) as part:
            log = lap_dir / "build.log"
            log.write_text("")
            progress("Building runs this commit's own build scripts on this Mac, as you.")
            make, out, release, config_from = configure(lap_dir.name, commit, source, jobs, progress, repo, log,
                                                       fast=fast, compiler_cache=compiler_cache)
            progress(f"Compiling {release}. This can take hours on a small Mac. Log: {log}")
            start = time.monotonic()
            make("Image", "modules", "dtbs")
            compiled = time.monotonic()
            progress(f"Compiled in {compiled - start:.0f}s. Packing it.")
            stage = part / "raw"
            make(f"INSTALL_MOD_PATH={stage}", "INSTALL_MOD_STRIP=1", "modules_install")
            make(f"INSTALL_DTBS_PATH={part / 'dtbs'}", "dtbs_install")
            for link in ("build", "source"):
                (stage / "lib/modules" / release / link).unlink(missing_ok=True)
            run("tar", "-C", stage, "--zstd", "-cf", stage / "modules.tar.zst", "lib/modules")
            modules_release = pack_modules(stage / "modules.tar.zst", part / "modules.tar.zst")
            shutil.rmtree(stage)
            shutil.copyfile(out / "arch/arm64/boot/Image", part / "Image")
            shutil.copyfile(out / ".config", part / "config")
            record = finish(part, modules_release, {
                "origin": "local", "repo": repo, "commit": commit, "built_commit": commit, "merged_with": None,
                "run_url": None, "config_from": config_from, "fast": fast, "compiler_cache": compiler_cache,
                "compile_seconds": round(compiled - start), "pack_seconds": round(time.monotonic() - compiled)})
            require(record["release"] == release, f"Built {record['release']} instead of {release}.")
    return {**record, "release_installed": release_installed(record["release"])}
