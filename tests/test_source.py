import gzip
import hashlib
import io
import os
from pathlib import Path
import struct
import subprocess
import tarfile
import tempfile
import unittest
from unittest import mock
import zipfile

from testlap import source
from testlap.common import Refuse, read_json, write_json

COMMIT, OTHER, BASE = "a" * 40, "b" * 40, "c" * 40
RELEASE = "7.4.0-aurora-ci"
REPO = "aurora-silicon/linux"


def entry(name, data=b"x", mode=0o644, **fields):
    info = tarfile.TarInfo(name)
    info.size, info.mode = len(data), mode
    for key, value in fields.items():
        setattr(info, key, value)
    return info, data


def tar_zst(entries):
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as tar:
        for info, data in entries:
            tar.addfile(info, io.BytesIO(data) if info.isreg() else None)
    return subprocess.run(["zstd", "-qc"], input=raw.getvalue(), stdout=subprocess.PIPE, check=True).stdout


def dtb(compatible, **children):
    """A device tree with a root compatible and one property-only child node for each keyword."""
    strings, struct_block = b"", b""

    def prop(name, value):
        nonlocal strings
        at = len(strings)
        strings += name.encode() + b"\0"
        return struct.pack(">3I", 3, len(value), at) + value + bytes(-len(value) % 4)

    struct_block += struct.pack(">2I", 1, 0) + prop("model", b"A Mac\0")
    struct_block += prop("compatible", b"".join(c.encode() + b"\0" for c in compatible))
    for name, props in children.items():
        label = name.encode() + b"\0"
        struct_block += struct.pack(">I", 1) + label + bytes(-len(label) % 4)
        struct_block += b"".join(prop(k, v) for k, v in props.items()) + struct.pack(">I", 2)
    struct_block += struct.pack(">2I", 2, 9)
    size = 40 + len(struct_block) + len(strings)
    return struct.pack(">10I", 0xD00DFEED, size, 40, 40 + len(struct_block), 40, 17, 16, 0, len(strings),
                       len(struct_block)) + struct_block + strings


def artifact(commit=COMMIT, image=RELEASE, modules=RELEASE, version="7.4.0", suffix="", module_entries=(),
             dtb_entries=(), damage=None):
    files = {
        f"Image-{RELEASE}.gz": gzip.compress(
            bytes(56) + b"ARM\x64" + f"\0Linux version {image} (aurora@github) (clang)\0".encode()),
        f"modules-{RELEASE}.tar.zst": tar_zst(
            [entry(f"lib/modules/{modules}/kernel/a.ko"), entry(f"lib/modules/{modules}/modules.dep"),
             *module_entries]),
        f"dtbs-{RELEASE}.tar.zst": tar_zst([entry("./apple/one.dtb", dtb(["apple,x1"])), *dtb_entries]),
        f"config-{RELEASE}":
            f'#\n# Linux/arm64 {version} Kernel Configuration\n#\nCONFIG_LOCALVERSION="{suffix}"\n'.encode(),
        "kernel.release": RELEASE.encode() + b"\n",
        "source.commit": commit.encode() + b"\n",
    }
    sums = "".join(f"{hashlib.sha256(data).hexdigest()}  {name}\n" for name, data in files.items())
    if damage:
        files[damage] += b" "
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("SHA256SUMS", sums)
        for name, data in files.items():
            z.writestr(name, data)
    return out.getvalue()


def ci_run(head=COMMIT, **fields):
    return {"id": 1, "head_sha": head, "repository": {"full_name": REPO}, "conclusion": "success",
            "status": "completed", "html_url": "https://example/run/1", **fields}


def ci_artifact(name, expired=False, created="2026-01-01"):
    return {"id": 7, "name": name, "expired": expired, "digest": None, "size_in_bytes": 10, "created_at": created,
            "expires_at": "2026-01-08"}


class Temp(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.lap = Path(folder.name) / "pr1-aaaaaaaa"


class LocalRevision(Temp):
    def setUp(self):
        super().setUp()
        self.checkout = self.lap.parent / "kernel"
        self.checkout.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Testlap")
        self.git("config", "user.email", "testlap@example.org")
        self.git("config", "commit.gpgSign", "false")
        self.root = self.commit("base.c", "Initial commit")

    def git(self, *args, where=None):
        return subprocess.run(["git", "-C", where or self.checkout, *args], check=True,
                              capture_output=True, text=True).stdout.strip()

    def commit(self, name, title):
        (self.checkout / name).write_text(title)
        self.git("add", "--", name)
        self.git("commit", "-qm", title)
        return self.git("rev-parse", "HEAD")

    def test_root_from_linked_worktree(self):
        self.commit("later.c", "Later")
        linked = self.lap.parent / "linked"
        self.git("worktree", "add", "-q", "--detach", linked, self.root)
        with mock.patch.dict(os.environ, GIT_DIR=str(self.checkout / ".git")):
            found = source.resolve_local(linked, "HEAD")
        self.assertEqual(found,
                         {"commit": self.root, "base": None, "title": "Initial commit", "files": ["base.c"],
                          "pr": None, "repo": None})

    def test_merge_compares_to_first_parent_only(self):
        self.git("switch", "-qc", "fix")
        self.commit("display\nfix.c", "Fix display")
        self.git("switch", "-q", "main")
        first = self.commit("unrelated.c", "Other work")
        self.git("merge", "-q", "--no-ff", "-m", "Merge display fix", "fix")
        found = source.resolve_local(self.checkout, "main")
        self.assertEqual(found["base"], first)
        self.assertEqual(found["files"], ["display\nfix.c"])
        self.assertEqual(found["title"], "Merge display fix")

    def test_only_approved_commit_is_copied(self):
        approved = self.commit("fix.c", "Approved")
        self.git("rm", "-q", "base.c")
        (self.checkout / "fix.c").write_text("Unstaged")
        (self.checkout / "extra.c").write_text("Untracked")
        found = source.resolve_local(self.checkout, "HEAD")
        self.assertEqual(found["files"], ["fix.c"])
        self.commit("later.c", "Moved HEAD after approval")
        tree = self.lap.parent / "cache"
        source.get_source(tree, found["commit"], self.checkout, None, lambda _: None)
        self.assertEqual(self.git("rev-parse", "HEAD", where=tree), approved)
        self.assertEqual((tree / "fix.c").read_text(), "Approved")
        self.assertEqual({p.name for p in tree.glob("*.c")}, {"base.c", "fix.c"})
        self.assertEqual((self.checkout / "fix.c").read_text(), "Unstaged")

    def test_fast_on_an_older_tree_does_not_use_host_or_ci_settings(self):
        cache = self.lap.parent / "cache-root"
        cache.mkdir()
        with mock.patch.object(source, "cache_dir", return_value=cache):
            broad = source.object_dir(False)
            broad.mkdir()
            previous = broad / ".config"
            previous.write_text("keep this build")
            with self.assertRaisesRegex(Refuse, "without --fast"):
                source.configure("rev-dist-" + self.root[:8], self.root, self.checkout, repo=None,
                                 progress=lambda _: None, fast=True)
            self.assertEqual(previous.read_text(), "keep this build")

    def test_missing_compiler_cache_fails_before_changing_the_build_tree(self):
        with mock.patch.dict(os.environ, PATH=""), self.assertRaisesRegex(Refuse, "Install sccache"):
            source.configure(self.lap.name, self.root, self.checkout, repo=None, compiler_cache="sccache")

    def test_never_clean_the_checkout_given_as_source(self):
        extra = self.checkout / "unsaved.c"
        extra.write_text("work")
        with self.assertRaisesRegex(Refuse, "outside Testlap"):
            source.get_source(self.checkout, self.root, self.checkout, None, lambda _: None)
        self.assertEqual(extra.read_text(), "work")

    def test_refuses_shallow_boundary_not_a_root(self):
        self.commit("fix.c", "Fix")
        shallow = self.lap.parent / "shallow"
        self.git("init", "-q", shallow)
        self.git("fetch", "-q", "--depth=1", self.checkout, "main", where=shallow)
        with self.assertRaisesRegex(Refuse, "first parent"):
            source.resolve_local(shallow, "FETCH_HEAD")

    def test_bad_revisions_and_ambiguous_names(self):
        self.git("tag", "main")
        for rev in ("", "--help", "--all", "missing", "HEAD:base.c", "main"):
            with self.subTest(rev=rev), self.assertRaises(Refuse):
                source.resolve_local(self.checkout, rev)

    def test_missing_source_never_falls_back_to_github_or_cache(self):
        tree = self.lap.parent / "cache"
        messages = []
        with mock.patch.dict(os.environ, GIT_ALLOW_PROTOCOL="file"):
            for checkout in (None, self.lap, self.checkout):
                with self.subTest(checkout=checkout), self.assertRaisesRegex(Refuse, "not available"):
                    source.get_source(tree, OTHER, checkout, None, messages.append)
            self.assertFalse(messages)
            source.get_source(tree, self.root, self.checkout, None, messages.append)
            with self.assertRaisesRegex(Refuse, "not available"):
                source.get_source(tree, self.root, self.lap, None, messages.append)


class FindBuild(unittest.TestCase):
    def find(self, artifacts, run=None, **kwargs):
        def api(path):
            if "kernel-xbuild.yml" in path:
                return {"workflow_runs": []}
            if "/workflows/" in path:
                return {"workflow_runs": [run or ci_run()]}
            if path.endswith(f"/git/commits/{OTHER}"):
                return {"parents": [{"sha": BASE}, {"sha": COMMIT}]}
            return {"artifacts": artifacts}
        with mock.patch.object(source, "api", api):
            return source.find_build(REPO, COMMIT, **kwargs)

    def test_takes_the_newest_full_kernel(self):
        found = self.find([ci_artifact(f"kernel-dist-{COMMIT}", created="2026-01-09"),
                           ci_artifact(f"smoke-none-{COMMIT}", created="2026-01-09"),
                           ci_artifact(f"kernel-none-{COMMIT}"),
                           ci_artifact(f"kernel-edge-{COMMIT}", created="2026-01-02")])
        self.assertEqual((found["artifact_name"], found["built_commit"]), (f"kernel-edge-{COMMIT}", COMMIT))

    def test_ignores_an_expired_build(self):
        self.assertIsNone(self.find([ci_artifact(f"kernel-none-{COMMIT}", expired=True)]))

    def test_ignores_a_build_of_another_commit(self):
        self.assertIsNone(self.find([ci_artifact(f"kernel-none-{OTHER}")]))
        named_right = [ci_artifact(f"kernel-none-{COMMIT}")]
        self.assertIsNone(self.find(named_right, ci_run(head=OTHER)))
        self.assertIsNone(self.find(named_right, ci_run(repository={"full_name": "someone/linux"})))

    def test_a_merge_build_is_used_only_when_asked_and_is_named(self):
        merge = [ci_artifact(f"kernel-xbuild-{OTHER}")]
        self.assertIsNone(self.find(merge))
        found = self.find(merge, allow_merge=True)
        self.assertEqual((found["commit"], found["built_commit"], found["merged_with"]), (COMMIT, OTHER, BASE))


class Fetch(Temp):
    def fetch(self, data):
        build = {"repo": REPO, "commit": COMMIT, "built_commit": COMMIT, "merged_with": None, "artifact": 7,
                 "artifact_name": "kernel-none", "digest": "sha256:" + hashlib.sha256(data).hexdigest(),
                 "size": len(data), "run_url": "https://example/run/1", "run_result": "success"}
        with mock.patch.object(source, "gh", lambda *args, output: output.write(data)), \
                mock.patch.object(source, "need_space"), \
                mock.patch.object(source, "MODULES", self.lap / "installed"):
            return source.fetch(self.lap, build, progress=lambda text: None)

    def refuses(self, data, words):
        with self.assertRaisesRegex(Refuse, words):
            self.fetch(data)
        self.assertEqual(list(self.lap.iterdir()), [], "a refused build left files behind")

    def test_a_good_build(self):
        (self.lap / "installed" / RELEASE).mkdir(parents=True)
        done = self.fetch(artifact())
        self.assertTrue(done["release_installed"])
        build = self.lap / "build"
        self.assertEqual({p.name for p in build.iterdir()}, {"Image", "modules.tar.zst", "config", "dtbs", "build.json"})
        saved = read_json(build / "build.json")
        self.assertEqual((saved["origin"], saved["commit"], saved["release"]), ("ci", COMMIT, RELEASE))
        names = [str(path) for path, _, _ in source.members(build / "modules.tar.zst")]
        self.assertEqual(names, [f"lib/modules/{RELEASE}/kernel/a.ko", f"lib/modules/{RELEASE}/modules.dep"])

    def test_parts_of_different_kernels(self):
        self.refuses(artifact(image="7.4.0-other"), "don't belong together")
        self.refuses(artifact(modules="7.4.0-other"), "don't belong together")
        self.refuses(artifact(version="7.3.0"), "don't belong together")
        self.refuses(artifact(suffix="-mine"), "don't belong together")
        self.refuses(artifact(module_entries=[entry("lib/modules/7.3.0/b.ko")]), "two kernels")

    def test_built_from_another_commit(self):
        self.refuses(artifact(commit=OTHER), f"not from {COMMIT}")

    def test_a_file_that_does_not_match_its_checksum(self):
        self.refuses(artifact(damage=f"config-{RELEASE}"), "checksum")

    def test_not_an_archive(self):
        self.refuses(b"<html>Sorry</html>", "damaged")

    def test_hostile_members(self):
        inside = f"lib/modules/{RELEASE}/"
        hostile = {
            "climbs out": entry(inside + "../../../etc/passwd"),
            "absolute": entry("/etc/passwd"),
            "symlink": entry(inside + "link", b"", type=tarfile.SYMTYPE, linkname="/etc"),
            "hard link": entry(inside + "link", b"", type=tarfile.LNKTYPE, linkname="/etc/passwd"),
            "device": entry(inside + "sda", b"", type=tarfile.BLKTYPE, devmajor=8),
            "setuid": entry(inside + "tool", mode=0o4755),
        }
        for name, bad in hostile.items():
            with self.subTest(name, archive="modules"):
                self.refuses(artifact(module_entries=[bad]), "not safe to unpack")
            with self.subTest(name, archive="device trees"):
                self.refuses(artifact(dtb_entries=[bad]), "not safe to unpack")
        self.refuses(artifact(module_entries=[entry("etc/passwd")]), "something else")


class PickDtb(Temp):
    def pick(self, trees, board="apple,x1", firmware="13.5"):
        folder = self.lap / "build/dtbs/apple"
        folder.mkdir(parents=True, exist_ok=True)
        for old in folder.iterdir():
            old.unlink()
        for name, blob in trees.items():
            (folder / name).write_bytes(blob)
        write_json(self.lap / "build/build.json", {"release": RELEASE})
        source.pick_dtb(self.lap, board, firmware)
        self.assertEqual((self.lap / "build/board.dtb").read_bytes(),
                         trees[Path(read_json(self.lap / "build/build.json")["dtb"]).name])
        return read_json(self.lap / "build/build.json")["dtb"]

    def test_goes_by_the_first_compatible_and_not_the_name(self):
        trees = {"soc-x1.dtb": dtb(["apple,x2", "apple,x1"], child={"compatible": b"apple,x1\0"}),
                 "misnamed.dtb": dtb(["apple,x1", "apple,soc"]), "junk.dtb": b"apple,x1"}
        self.assertEqual(self.pick(trees), "apple/misnamed.dtb")
        with self.assertRaisesRegex(Refuse, "no device tree for this Mac"):
            self.pick(trees, board="apple,soc")

    def test_firmware_variants(self):
        plain = dtb(["apple,x1"], mtp={"compatible": b"apple,t8112-mtp\0"})
        newer = dtb(["apple,x1"], mtp={"compatible": b"apple,t8112-mtp\0", "apple,rtkit-keep-running": b""})
        trees = {"x1.dtb": plain, "x1-fw27.dtb": newer}
        self.assertEqual(self.pick(trees, firmware="13.5"), "apple/x1.dtb")
        self.assertEqual(self.pick(trees, firmware="27.2"), "apple/x1-fw27.dtb")
        with self.assertRaisesRegex(Refuse, "with firmware 13.5"):
            self.pick({"x1-fw27.dtb": newer}, firmware="13.5")

    def test_refuses_to_guess(self):
        same = dtb(["apple,x1"])
        self.assertEqual(self.pick({"a.dtb": same, "b.dtb": same}), "apple/a.dtb")
        with self.assertRaisesRegex(Refuse, "several different"):
            self.pick({"a.dtb": same, "b.dtb": dtb(["apple,x1"], extra={"status": b"okay\0"})})


class GitHub(Temp):
    def with_gh(self, script):
        self.lap.mkdir()
        if script:
            (self.lap / "gh").write_text("#!/bin/sh\n" + script)
            (self.lap / "gh").chmod(0o755)
        return mock.patch.dict(os.environ, {"PATH": str(self.lap)})

    def test_gh_is_missing(self):
        with self.with_gh(None), self.assertRaisesRegex(Refuse, "Install it"):
            source.resolve(1)

    def test_logged_out(self):
        with self.with_gh("echo 'To get started, run: gh auth login' >&2; exit 4\n"), \
                self.assertRaisesRegex(Refuse, "not logged in"):
            source.resolve(1)

    def test_no_such_pull_request(self):
        with self.with_gh("echo 'gh: Not Found (HTTP 404)' >&2; exit 1\n"), \
                self.assertRaisesRegex(Refuse, "no pull request 1"):
            source.resolve(1)

    def test_build_expired_before_the_download(self):
        with self.with_gh("echo 'gh: Artifact has expired (HTTP 410)' >&2; echo 'hint: more' >&2; exit 1\n"), \
                self.assertRaisesRegex(Refuse, "expired"):
            source.gh("api", "x")


if __name__ == "__main__":
    unittest.main()
