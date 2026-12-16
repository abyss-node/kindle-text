"""Extract plain text from DRM-free MOBI, AZW and AZW3 (KF8) ebooks.

Standard library only. Handles PalmDOC-compressed and uncompressed books,
including KF8 sections inside combination files. Refuses DRM-protected books
and HUFF/CDIC-compressed books rather than emitting garbage.
"""
from __future__ import annotations

import argparse
import html
import re
import struct
import sys
from pathlib import Path

__version__ = "0.1.0"

PALMDOC = 2
UNCOMPRESSED = 1
HUFF_CDIC = 17480
KF8_BOUNDARY_EXTH = 121


class UnsupportedBook(Exception):
    """The book is DRM-protected or uses a compression this tool does not read."""


def palmdoc_decompress(data: bytes) -> bytes:
    out = bytearray()
    i, n = 0, len(data)
    while i < n:
        c = data[i]
        i += 1
        if c == 0 or 0x09 <= c <= 0x7F:
            out.append(c)
        elif 0x01 <= c <= 0x08:
            out += data[i:i + c]
            i += c
        elif c >= 0xC0:
            out += b" "
            out.append(c ^ 0x80)
        else:
            if i >= n:
                break
            pair = (c << 8) | data[i]
            i += 1
            distance = (pair >> 3) & 0x7FF
            length = (pair & 0x07) + 3
            if distance == 0 or distance > len(out):
                continue
            for _ in range(length):
                out.append(out[-distance])
    return bytes(out)


def _strip_trailing_entries(record: bytes, flags: int) -> bytes:
    size = 0
    for bit in range(1, 16):
        if not flags & (1 << bit):
            continue
        pos = len(record) - size
        tail = []
        while pos > 0 and len(tail) < 4:
            pos -= 1
            tail.append(record[pos])
            if record[pos] & 0x80:
                break
        value = 0
        for byte in reversed(tail):
            value = (value << 7) | (byte & 0x7F)
        size += value
    if flags & 1 and len(record) - size - 1 >= 0:
        size += (record[len(record) - size - 1] & 0x03) + 1
    return record[:len(record) - size] if size else record


class _Pdb:
    def __init__(self, data: bytes):
        if len(data) < 78:
            raise UnsupportedBook("not a MOBI/PDB file (too short)")
        self.data = data
        count = struct.unpack(">H", data[76:78])[0]
        self.offsets = [struct.unpack(">I", data[78 + 8 * i:82 + 8 * i])[0] for i in range(count)]
        self.offsets.append(len(data))

    def __len__(self) -> int:
        return len(self.offsets) - 1

    def record(self, i: int) -> bytes:
        return self.data[self.offsets[i]:self.offsets[i + 1]]


def _read_section(pdb: _Pdb, first: int) -> tuple[str, bytes]:
    header = pdb.record(first)
    compression = struct.unpack(">H", header[0:2])[0]
    text_records = struct.unpack(">H", header[8:10])[0]
    if struct.unpack(">H", header[12:14])[0] != 0:
        raise UnsupportedBook("DRM-protected; this tool only reads DRM-free books")
    if compression == HUFF_CDIC:
        raise UnsupportedBook("HUFF/CDIC compression is not supported")
    if compression not in (PALMDOC, UNCOMPRESSED):
        raise UnsupportedBook(f"unknown compression type {compression}")
    flags = 0
    codepage = 1252
    if header[16:20] == b"MOBI":
        header_len = struct.unpack(">I", header[20:24])[0]
        codepage = struct.unpack(">I", header[28:32])[0]
        if header_len >= 0xE4 and len(header) >= 0xF4:
            flags = struct.unpack(">H", header[0xF2:0xF4])[0]
    raw = bytearray()
    for i in range(1, text_records + 1):
        rec = _strip_trailing_entries(pdb.record(first + i), flags)
        raw += palmdoc_decompress(rec) if compression == PALMDOC else rec
    encoding = "utf-8" if codepage == 65001 else "cp1252"
    return bytes(raw).decode(encoding, "replace"), header


def _kf8_boundary(header: bytes) -> int | None:
    start = header.find(b"EXTH")
    if start < 0:
        return None
    count = struct.unpack(">I", header[start + 8:start + 12])[0]
    pos = start + 12
    for _ in range(count):
        kind, length = struct.unpack(">II", header[pos:pos + 8])
        if kind == KF8_BOUNDARY_EXTH:
            value = struct.unpack(">I", header[pos + 8:pos + 12])[0]
            return None if value == 0xFFFFFFFF else value
        pos += length
    return None


def html_to_text(markup: str) -> str:
    text = re.sub(r"<(script|style)\b[^>]*>.*?</\1>", " ", markup, flags=re.S | re.I)
    text = re.sub(r"<(?:p|br|div|h[1-6]|li|tr)\b[^>]*>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    return re.sub(r"\n\s*\n+", "\n\n", text).strip() + "\n"


def extract_text(data: bytes) -> str:
    """Return the plain text of a DRM-free MOBI/AZW/AZW3 book given as bytes."""
    pdb = _Pdb(data)
    markup, header = _read_section(pdb, 0)
    boundary = _kf8_boundary(header)
    if boundary is not None and boundary + 1 < len(pdb):
        kf8_markup, _ = _read_section(pdb, boundary)
        if len(kf8_markup) > len(markup):
            markup = kf8_markup
    return html_to_text(markup)


def extract_file(path: str | Path) -> str:
    return extract_text(Path(path).read_bytes())


BOOK_SUFFIXES = {".mobi", ".azw", ".azw3", ".prc"}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("inputs", nargs="+", help="book files or directories of books")
    parser.add_argument("-o", "--out", help="output file (one input) or directory (several)")
    parser.add_argument("--version", action="version", version=__version__)
    args = parser.parse_args(argv)

    books: list[Path] = []
    for item in map(Path, args.inputs):
        if item.is_dir():
            books += sorted(p for p in item.iterdir() if p.suffix.lower() in BOOK_SUFFIXES)
        else:
            books.append(item)

    out = Path(args.out) if args.out else None
    to_dir = out is not None and (len(books) > 1 or out.is_dir())
    if to_dir:
        out.mkdir(parents=True, exist_ok=True)

    failures = 0
    for book in books:
        try:
            text = extract_file(book)
        except (UnsupportedBook, OSError, struct.error) as exc:
            print(f"{book}: skipped: {exc}", file=sys.stderr)
            failures += 1
            continue
        if to_dir:
            (out / (book.stem + ".txt")).write_text(text, encoding="utf-8")
        elif out:
            out.write_text(text, encoding="utf-8")
        else:
            sys.stdout.reconfigure(encoding="utf-8")
            sys.stdout.write(text)
    return 1 if failures and failures == len(books) else 0


if __name__ == "__main__":
    sys.exit(main())
