"""tools/setup_game.py --game: a .nup and a folder give the same files, and a wrong or interrupted one is handled.

The packages are made here from made-up bytes; only the build IDs are the ones tools/gamebuild.py knows.
"""
import hashlib
import io
import os
import shutil
import struct
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import gamebuild
import nup_reader
import setup_game

GAME = gamebuild.SM3DW_PROGRAM_ID
V100 = "9F7EFC2FB9653E5CDE03030478F23EDA7D18EF44"
V122 = "635FE25C7CB69847F41B49F19CD9AA8942BF1B50"
ROMFS = {"ShaderData/a.szs": b"shaders" * 5000, "SystemData/b.szs": b"system", "SystemData/z/c.bin": b"",
         "top.bin": b"base"}


def exefs(build_id, title=GAME):
    nso = b"NSO0" + bytes(0x3C) + bytes.fromhex(build_id) + bytes(0x40)
    return {"main": nso, "sdk": b"NSO0" + bytes(0x80), "main.npdm": b"ACI0" + bytes(12) + struct.pack("<Q", title),
            "rtld": b"not needed"}


def write_nup(path, packages, zstd=False):
    """packages: [(title id, kind, version, {"exefs": {...}, "romfs": {...}})]"""
    pool, blob, dirs, files, tops = bytearray(), bytearray(), [], [], []

    def name(text):
        pool.extend(text.encode())
        return len(pool) - len(text.encode()), len(text.encode())

    def folder(label, tree):
        index = len(dirs)
        dirs.append(None)
        kids, subs = [], {}
        for key, data in tree.items():
            head, _, rest = key.partition("/")
            if rest:
                subs.setdefault(head, {})[rest] = data
            else:
                stored, codec = data, 0
                if zstd and data:
                    import zstandard
                    stored, codec = zstandard.ZstdCompressor().compress(data), 1
                blob.extend(bytes(-len(blob) % 16))
                kids.append(("file", len(files)))
                files.append((*name(head), len(data), len(blob), len(stored), hashlib.sha256(data).digest(), codec))
                blob.extend(stored)
        kids += [("dir", folder(head, sub)) for head, sub in subs.items()]
        dirs[index] = (*name(label), kids)
        return index

    for title, kind, version, trees in packages:
        parts = {part: folder(part, tree) for part, tree in trees.items()}
        tops.append((title, 0, parts.get("exefs", nup_reader.NO_DIR), parts.get("romfs", nup_reader.NO_DIR), version,
                     kind))
    children, dir_records = [], b""
    for off, ln, kids in dirs:
        dir_records += nup_reader.DIR.pack(off, ln, len(children), len(kids), 0)
        children += [i if what == "dir" else len(dirs) + i for what, i in kids]
    fixed = nup_reader.TOC_HEAD.size + len(tops) * 0x40 + len(dirs) * 0x18 + len(files) * 0x50 + len(children) * 4
    start = (0x80 + fixed + len(pool) + 15) // 16 * 16
    toc = nup_reader.TOC_HEAD.pack(b"TOC\x01", len(tops), len(dirs), len(files), fixed, len(pool), 0)
    toc += b"".join(nup_reader.PACKAGE.pack(*t, 0, 0, 0, 0, 0, bytes(20)) for t in tops) + dir_records
    toc += b"".join(nup_reader.FILE.pack(o, n, size, start + at, stored, sha, codec, 0, 0, bytes(12))
                    for o, n, size, at, stored, sha, codec in files)
    toc += struct.pack(f"<{len(children)}I", *children) + pool
    head = nup_reader.SUPER.pack(b"NUP\x01", 0x80, 1, 0x80, len(toc), hashlib.sha256(toc).digest(), start,
                                 start + len(blob), len(tops), 0, bytes(16), bytes(32))
    Path(path).write_bytes((head + toc).ljust(start, b"\0") + blob)


def write_folder(path, trees):
    for part, tree in trees.items():
        for name, data in tree.items():
            f = Path(path, part, name)
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(data)


class NupSetup(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.nup, self.data = self.root / "game.nup", self.root / "data"
        self.ran = []
        for step, _ in setup_game.STEPS:  # the steps that need the real game
            if step != "romfs":
                p = patch.object(setup_game.Setup, "step_" + step, lambda s, at, share, step=step: self.ran.append(step))
                p.start()
                self.addCleanup(p.stop)
        p = patch.object(setup_game.Setup, "run", lambda *a, **k: None)  # (the ultrawide layouts)
        p.start()
        self.addCleanup(p.stop)

    def setup_with(self, game=None, exefs=None, romfs=None):
        """(exit code, what it printed)"""
        out, self.ran = io.StringIO(), []
        a = SimpleNamespace(game=game and str(game), exefs=exefs, romfs=romfs, data_root=str(self.data))
        try:
            with redirect_stdout(out):
                code = setup_game.Setup(a).setup()
        except SystemExit as e:
            code = e.code
        return code, out.getvalue()

    def unpacked(self, part="romfs"):
        top = self.data / "extract" / part
        return {p.relative_to(top).as_posix(): p.read_bytes() for p in top.rglob("*") if p.is_file()}

    def state(self):
        return dict(line.split(" ", 1) for line in (self.data / "setup-state.txt").read_text().splitlines())

    def refused(self, packages, words):
        write_nup(self.nup, packages)
        code, out = self.setup_with(self.nup)
        self.assertEqual(code, 1)
        line = [x for x in out.splitlines() if x.startswith("wrong-input game ")]
        self.assertEqual(len(line), 1, out)
        self.assertIn(words, line[0])
        self.assertNotIn(str(self.root), line[0])
        self.assertEqual(self.unpacked(), {})
        self.assertFalse((self.data / "extract" / "exefs.new").exists())

    def test_base_and_update_in_one_nup(self):
        for zstd in (False, True):
            write_nup(self.nup, [(GAME + 0x800, 1, 0x50000, {"exefs": exefs(V122), "romfs": {"top.bin": b"updated"}}),
                                 (0x0100000000010000, 0, 0, {"exefs": {"main": b"x"}, "romfs": {"other.bin": b"x"}}),
                                 (GAME, 0, 0, {"exefs": exefs(V100), "romfs": ROMFS})], zstd)
            code, out = self.setup_with(self.nup)
            self.assertEqual(code, 0, out)
            self.assertEqual(self.unpacked(), {**ROMFS, "top.bin": b"updated"})
            kept = exefs(V122)
            del kept["rtld"]
            self.assertEqual(self.unpacked("exefs"), kept)
            self.assertNotIn("without the update", out)

    def test_base_game_alone_is_said(self):
        write_nup(self.nup, [(GAME, 0, 0, {"exefs": exefs(V100), "romfs": ROMFS})])
        code, out = self.setup_with(self.nup)
        self.assertEqual(code, 0, out)
        self.assertIn("version 1.0.0, without the update", out)

    def test_nup_and_folder_are_the_same_game(self):
        trees = {"exefs": exefs(V122), "romfs": ROMFS}
        write_nup(self.nup, [(GAME, 0, 0, trees)])
        write_folder(self.root / "dump", trees)
        self.assertEqual(self.setup_with(self.nup)[0], 0)
        first = self.state()
        code, out = self.setup_with(self.root / "dump")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.state(), first)
        self.assertNotIn("analysis", self.ran)

    def test_again_without_the_copy(self):
        trees = {"exefs": exefs(V122), "romfs": ROMFS}
        write_nup(self.nup, [(GAME, 0, 0, trees)])
        write_folder(self.root / "dump", trees)
        for game in (self.nup, self.root / "dump"):
            self.assertEqual(self.setup_with(game)[0], 0)
            code, out = self.setup_with()
            self.assertEqual(code, 0, out)
            self.assertIn("code", self.ran)  # (what a new release may build again)
            self.assertNotIn("analysis", self.ran)
        (self.data / "extract" / "romfs" / "top.bin").unlink()
        self.assertIn("Choose your game again", str(self.setup_with()[0]))

    def test_deleted_files_come_back(self):
        trees = {"exefs": exefs(V122), "romfs": ROMFS}
        write_nup(self.nup, [(GAME, 0, 0, trees)])
        write_folder(self.root / "dump", trees)
        extract = self.data / "extract"
        for game in (self.nup, self.root / "dump"):
            for delete in ((extract / "romfs" / "top.bin").unlink, lambda: shutil.rmtree(extract)):
                with self.subTest(game=game.name, delete=delete):
                    self.assertEqual(self.setup_with(game)[0], 0)
                    delete()
                    self.assertIn("Choose your game again", str(self.setup_with()[0]))
                    code, out = self.setup_with(game)
                    self.assertEqual(code, 0, out)
                    self.assertEqual(self.unpacked(), ROMFS)
                    self.assertEqual(sorted(self.unpacked("exefs")), ["main", "main.npdm", "sdk"])
                    self.assertNotIn("shaders", self.ran)
                    self.assertEqual(self.setup_with()[0], 0)

    def test_folder_after_a_killed_nup(self):
        trees = {"exefs": exefs(V122), "romfs": ROMFS}
        write_folder(self.root / "dump", trees)
        left = self.data / "extract" / "romfs" / "ShaderData" / "a.szs.part"
        left.parent.mkdir(parents=True)
        left.write_bytes(b"half")
        code, out = self.setup_with(self.root / "dump")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.unpacked(), ROMFS)
        self.assertEqual(self.setup_with()[0], 0)
        write_folder(self.root / "dump", {"romfs": {"mine.bin": b"the player's"}})
        self.assertEqual(self.setup_with(self.root / "dump")[0], 0)
        self.assertTrue((self.root / "dump/romfs/mine.bin").is_file())

    def test_nothing_kept(self):
        self.assertIn("Choose your game again", str(self.setup_with()[0]))

    def test_folder_as_before(self):
        trees = {"exefs": exefs(V122), "romfs": ROMFS}
        write_folder(self.root / "dump", trees)
        code, out = self.setup_with(exefs=str(self.root / "dump/exefs"), romfs=str(self.root / "dump/romfs"))
        self.assertEqual(code, 0, out)
        self.assertEqual(self.unpacked(), ROMFS)
        self.assertFalse((self.data / "extract" / "exefs").exists())
        self.assertNotIn("kept", self.state())

    def test_interrupted_setup_goes_on(self):
        write_nup(self.nup, [(GAME, 0, 0, {"exefs": exefs(V122), "romfs": ROMFS})])
        write, count = nup_reader.Member.write, []

        def cut(member, path, progress=None):
            if "romfs" in Path(path).parts and count:
                Path(path).parent.mkdir(parents=True, exist_ok=True)
                Path(path + ".part").write_bytes(b"half")
                raise KeyboardInterrupt
            if "romfs" in Path(path).parts:
                count.append(path)
            write(member, path, progress)
        with patch.object(nup_reader.Member, "write", cut), self.assertRaises(KeyboardInterrupt):
            self.setup_with(self.nup)
        self.assertNotIn("romfs", self.state())
        self.assertIn("Choose your game again", str(self.setup_with()[0]))
        code, out = self.setup_with(self.nup)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.unpacked(), ROMFS)

    def test_another_version_of_the_same_size(self):
        write_nup(self.nup, [(GAME, 0, 0, {"exefs": exefs(V100), "romfs": {**ROMFS, "old.bin": b"old"}})])
        self.assertEqual(self.setup_with(self.nup)[0], 0)
        new = {**ROMFS, "top.bin": b"BASE"}
        write_nup(self.nup, [(GAME, 0, 0, {"exefs": exefs(V122), "romfs": new})])
        self.assertEqual(self.setup_with(self.nup)[0], 0)
        self.assertEqual(self.unpacked(), new)

    def test_refused(self):
        whole = {"exefs": exefs(V122), "romfs": ROMFS}
        self.refused([(0x0100000000010000, 0, 0, whole)], "different game")
        self.refused([(GAME + 0x800, 1, 0x50000, whole)], "only the game's update")
        self.refused([(GAME, 0, 0, {"exefs": exefs(V122)})], "doesn't hold the whole game")
        self.refused([(GAME, 0, 0, {"exefs": exefs("AB" * 20), "romfs": ROMFS})], "1.0.0 and 1.2.2")

    def test_not_a_nup(self):
        self.nup.write_bytes(b"something else" * 100)
        code, out = self.setup_with(self.nup)
        self.assertEqual(code, 1)
        self.assertIn("wrong-input game This file can't be read as a .nup", out)

    def test_damaged(self):
        write_nup(self.nup, [(GAME, 0, 0, {"exefs": exefs(V122), "romfs": ROMFS})])
        data = bytearray(self.nup.read_bytes())
        data[data.index(b"shaders")] ^= 1
        self.nup.write_bytes(data)
        code, out = self.setup_with(self.nup)
        self.assertEqual(code, 1)
        self.assertIn("wrong-input game This .nup is damaged", out)
        self.assertEqual(self.unpacked(), {})

    def test_not_enough_space(self):
        write_nup(self.nup, [(GAME, 0, 0, {"exefs": exefs(V122), "romfs": ROMFS})])
        with patch.object(setup_game.shutil, "disk_usage", return_value=SimpleNamespace(free=1 << 30)):
            code, _ = self.setup_with(self.nup)
        self.assertRegex(code, r"not enough free space: the setup needs about 2\.1 GB on this drive, and 1\.1 GB is free")
        self.assertEqual(self.unpacked(), {})


if __name__ == "__main__":
    unittest.main()
