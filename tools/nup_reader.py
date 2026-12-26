"""Reads a .nup, one unencrypted file holding the game's exefs/ and romfs/ files, for tools/setup_game.py --game.

Format: github.com/a55uka/nup, SPEC.md. A package (the base game, an update) is a tree of files, each stored as it is
or as one zstd frame, with the SHA-256 of its content. The game is the newest update's ExeFS (else the base game's)
and the base game's RomFS with each update's files laid over it (SPEC.md, Appendix A, "Update layering").

Package, its tree and the layering are adapted from XCX Recomp's installer/nup.py (github.com/jmars125/xcx-recomp):

MIT License

Copyright (c) 2026 Valiantsin Dzerakh

Permission is hereby granted, free of charge, to any person obtaining a copy of this software and associated
documentation files (the "Software"), to deal in the Software without restriction, including without limitation the
rights to use, copy, modify, merge, publish, distribute, sublicense, and/or sell copies of the Software, and to permit
persons to whom the Software is furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all copies or substantial portions of the
Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE
WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR
COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR
OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.
"""
import hashlib
import os
import struct

HEADER = 0x80
SUPER = struct.Struct("<4sHHQQ32sQQII16s32s")  # the superblock, 0x80 bytes
TOC_HEAD = struct.Struct("<4sIQQQQQ")          # 0x30
PACKAGE = struct.Struct("<QIIIIBBHIQI20s")     # 0x40
DIR = struct.Struct("<IIIIQ")                  # 0x18
FILE = struct.Struct("<IIQQQ32sBBH12s")        # 0x50
NO_DIR = 0xFFFFFFFF
BASE, UPDATE = 0, 1  # package kinds; add-on content and the reserved ones are left unread
RAW, ZSTD = 0, 1
CHUNK = 1 << 22
MAX_DEPTH = 64


class NupError(ValueError):
    pass


def require(ok, message):
    if not ok:
        raise NupError(message)


class Extent:
    """The bytes of one stored file inside the .nup, as a stream."""

    def __init__(self, f, size):
        self.f, self.left = f, size

    def read(self, n=-1):
        data = self.f.read(self.left if n < 0 else min(n, self.left))
        self.left -= len(data)
        return data


class Member:
    """One file of the game in the package."""

    def __init__(self, nup, size, offset, stored, digest, codec):
        self.nup, self.size, self.offset, self.stored = nup, size, offset, stored
        self.sha256, self.codec = digest, codec  # (the SHA-256 of the unpacked content)

    def chunks(self):
        with open(self.nup, "rb") as f:
            f.seek(self.offset)
            stream = Extent(f, self.stored)
            if self.codec == ZSTD and self.size:
                import zstandard  # (in the release's Python: tools/pack_release.py, PY_MODULES)
                stream = zstandard.ZstdDecompressor().stream_reader(stream)
                try:
                    while data := stream.read(CHUNK):
                        yield data
                except zstandard.ZstdError as e:
                    raise NupError(f"zstd: {e}") from None
                return
            while data := stream.read(CHUNK):
                yield data

    def write(self, path, progress=None):
        """Unpacks to path, whole or not at all: a .part file beside it takes its name once the SHA-256 is right."""
        os.makedirs(os.path.dirname(path), exist_ok=True)
        h, part = hashlib.sha256(), path + ".part"
        with open(part, "wb") as out:
            for data in self.chunks():
                out.write(data)
                h.update(data)
                if progress:
                    progress(len(data))
        if h.digest() != self.sha256:
            os.remove(part)
            raise NupError("a file fails its SHA-256")
        os.replace(part, path)

    def is_at(self, path):
        """Whether path already holds this file (an interrupted setup goes on where it stopped)."""
        if not os.path.isfile(path) or os.path.getsize(path) != self.size:
            return False
        h = hashlib.sha256()
        with open(path, "rb") as f:
            while data := f.read(CHUNK):
                h.update(data)
        return h.digest() == self.sha256


def safe_name(raw):
    """A name as text, refused when it could lead out of the folder it is unpacked to."""
    name = raw.decode("utf-8", "replace")
    require(name not in ("", ".", "..") and not any(c in name for c in "/\\:\0"), f"bad name {name!r}")
    return name


class Package:
    """The table of contents: the packages, and the tree of files of each."""

    def __init__(self, path):
        self.path = path
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            head = f.read(HEADER)
            require(len(head) == HEADER, "shorter than its header")
            (magic, header_size, _, toc_offset, toc_size, toc_sha, blob_offset, file_size, count, flags, _,
             _) = SUPER.unpack(head)
            require(magic == b"NUP\x01", "not a .nup of format 1")
            require(flags == 0, f"unknown flags {flags:#x}")
            require(file_size == size, f"the file is {size} bytes, its header says {file_size}")
            require(header_size >= HEADER and toc_offset == header_size
                    and toc_offset + toc_size <= blob_offset <= file_size, "bad table of contents bounds")
            f.seek(toc_offset)
            toc = f.read(toc_size)
        require(len(toc) >= TOC_HEAD.size and hashlib.sha256(toc).digest() == toc_sha,
                "its table of contents fails its SHA-256")
        magic, toc_count, dirs, files, pool_off, pool_size, _ = TOC_HEAD.unpack_from(toc, 0)
        pos = TOC_HEAD.size
        end = pos + count * PACKAGE.size + dirs * DIR.size + files * FILE.size
        require(magic == b"TOC\x01" and toc_count == count and end <= pool_off
                and pool_off + pool_size <= toc_size and (pool_off - end) % 4 == 0, "bad table of contents")
        pool = toc[pool_off:pool_off + pool_size]
        self.packages = []
        for _ in range(count):
            title_id, _, exefs, romfs, version, kind = PACKAGE.unpack_from(toc, pos)[:6]
            pos += PACKAGE.size
            require(all(d == NO_DIR or d < dirs for d in (exefs, romfs)), "a package names a folder that is not there")
            self.packages.append({"title_id": title_id, "kind": kind, "version": version, "exefs": exefs,
                                  "romfs": romfs})
        self.dirs = []
        for _ in range(dirs):
            off, ln, first, n, _ = DIR.unpack_from(toc, pos)
            pos += DIR.size
            self.dirs.append((pool[off:off + ln], first, n))
        self.files = []
        for _ in range(files):
            off, ln, fsize, offset, stored, digest, codec = FILE.unpack_from(toc, pos)[:7]
            pos += FILE.size
            require(codec in (RAW, ZSTD), f"unknown codec {codec}")
            require(not fsize or blob_offset <= offset and offset + stored <= file_size,
                    "a file's data lies outside the package")
            self.files.append((pool[off:off + ln], fsize, offset, stored, digest, codec))
        self.children = struct.unpack_from(f"<{(pool_off - pos) // 4}I", toc, pos)

    def tree(self, index, prefix="", depth=0):
        """{path: Member} of every file under the folder at index, the paths relative to it with '/'."""
        require(depth < MAX_DEPTH, "folders nested too deep")
        out = {}
        _, first, n = self.dirs[index]
        require(first + n <= len(self.children), "a folder runs past the table")
        for node in self.children[first:first + n]:
            if node < len(self.dirs):
                out.update(self.tree(node, prefix + safe_name(self.dirs[node][0]) + "/", depth + 1))
            else:
                require(node - len(self.dirs) < len(self.files), "a folder names a file that is not there")
                name, *member = self.files[node - len(self.dirs)]
                out[prefix + safe_name(name)] = Member(self.path, *member)
        return out


def game(path, title_id):
    """({name: Member} of the ExeFS, {path: Member} of the RomFS, whether the base game is in it) of the game title_id
    in the .nup at path; an update's own ID is the game's + 0x800. Other titles are left out: ({}, {}, False) when it
    holds nothing else."""
    pkg = Package(path)
    program = [p for p in pkg.packages if p["kind"] in (BASE, UPDATE) and p["title_id"] & ~0xFFF == title_id]
    program.sort(key=lambda p: (p["kind"], p["version"]))  # the base game first, then the updates, oldest first
    exefs, romfs = {}, {}
    for p in program:
        if p["exefs"] != NO_DIR:
            exefs = pkg.tree(p["exefs"])
        if p["romfs"] != NO_DIR:
            romfs.update(pkg.tree(p["romfs"]))
    return exefs, romfs, any(p["kind"] == BASE for p in program)
