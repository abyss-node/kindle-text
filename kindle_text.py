"""Extract plain text from DRM-free MOBI, AZW and AZW3 (KF8) ebooks.

Standard library only. Reads PalmDOC, HUFF/CDIC and uncompressed books,
including the KF8 section of combination files. Refuses DRM-protected books
and KFX files: it never removes DRM.
"""
from __future__ import annotations

import argparse
import errno
import html
import os
import re
import struct
import sys
from pathlib import Path

__version__ = "0.2.0"

UNCOMPRESSED = 1
PALMDOC = 2
HUFF_CDIC = 17480
EXTH_KF8_HEADER = 121
NO_INDEX = 0xFFFFFFFF
PDB_TYPES = (b"BOOKMOBI", b"TEXtREAd")
KFX_MAGICS = (b"\xeaDRMION", b"CONT")
BOOK_SUFFIXES = (".mobi", ".azw", ".azw3", ".prc")
KFX_SUFFIX = ".kfx"
HUFF_MAX_DEPTH = 32
HUFF_MAX_OUTPUT = 1 << 20


class UnsupportedBook(Exception):
    """The book cannot be read: DRM, an unsupported format, no text, or a damaged file."""


# What parsing a damaged book can raise; extract_text reports these as
# UnsupportedBook.
PARSE_ERRORS = (IndexError, struct.error, ValueError)
# Everything one book can raise. The CLI reports these as a skipped book
# instead of aborting a folder run.
BOOK_ERRORS = (UnsupportedBook, OSError) + PARSE_ERRORS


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


class HuffCdic:
    """HUFF/CDIC decompressor: a canonical Huffman code over a phrase dictionary.

    `huff` is the HUFF record and `cdics` the CDIC records that follow it.
    A phrase whose flag bit is clear is itself compressed and is expanded on
    first use.
    """

    def __init__(self, huff: bytes, cdics: list[bytes]):
        if huff[:4] != b"HUFF":
            raise UnsupportedBook("bad HUFF record")
        off1, off2 = struct.unpack_from(">II", huff, 8)
        self.dict1 = []
        for v in struct.unpack_from(">256I", huff, off1):
            codelen, term, maxcode = v & 0x1F, v & 0x80, v >> 8
            if codelen == 0:
                raise UnsupportedBook("bad HUFF code length")
            self.dict1.append((codelen, term, ((maxcode + 1) << (32 - codelen)) - 1))
        dict2 = struct.unpack_from(">64I", huff, off2)
        self.mincode = [0] + [lo << (32 - n) for n, lo in enumerate(dict2[0::2], 1)]
        self.maxcode = [0] + [((hi + 1) << (32 - n)) - 1 for n, hi in enumerate(dict2[1::2], 1)]
        self.phrases: list[list] = []
        for cdic in cdics:
            if cdic[:4] != b"CDIC":
                raise UnsupportedBook("bad CDIC record")
            hlen, total, bits = struct.unpack_from(">III", cdic, 4)
            count = min(1 << min(bits, 32), total - len(self.phrases), (len(cdic) - hlen) // 2)
            for off in struct.unpack_from(f">{max(count, 0)}H", cdic, hlen):
                blen = struct.unpack_from(">H", cdic, hlen + off)[0]
                start = hlen + off + 2
                self.phrases.append([cdic[start:start + (blen & 0x7FFF)], bool(blen & 0x8000)])

    def unpack(self, data: bytes, depth: int = 0) -> bytes:
        if depth > HUFF_MAX_DEPTH:
            raise UnsupportedBook("corrupt HUFF data (phrases nest too deep)")
        bits_left = len(data) * 8
        data = bytes(data) + b"\0" * 8
        pos = 0
        x = struct.unpack_from(">Q", data, 0)[0]
        n = 32
        out = bytearray()
        while True:
            if n <= 0:
                pos += 4
                x = struct.unpack_from(">Q", data, pos)[0]
                n += 32
            code = (x >> n) & 0xFFFFFFFF
            codelen, term, maxcode = self.dict1[code >> 24]
            if not term:
                while codelen < 32 and code < self.mincode[codelen]:
                    codelen += 1
                maxcode = self.maxcode[codelen]
            n -= codelen
            bits_left -= codelen
            if bits_left < 0:
                break
            index = (maxcode - code) >> (32 - codelen)
            if index < 0:
                raise UnsupportedBook("corrupt HUFF data (bad code)")
            entry = self.phrases[index]
            if not entry[1]:
                entry[0] = self.unpack(entry[0], depth + 1)
                entry[1] = True
            out += entry[0]
            if len(out) > HUFF_MAX_OUTPUT:
                raise UnsupportedBook("corrupt HUFF data (record expands too far)")
        return bytes(out)


def _strip_trailing_entries(record: bytes, flags: int) -> bytes:
    """Drop the extra data MOBI appends to each text record (header field 0xF2).

    Bits 1-15 each mark one trailing entry, sized by a backward varint at the
    end of the record. Bit 0 marks multibyte-character overlap bytes, which sit
    before those entries.
    """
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
    if size >= len(record):
        return b""
    return record[:len(record) - size] if size else record


class _Pdb:
    def __init__(self, data: bytes):
        if len(data) < 78 or data[60:68] not in PDB_TYPES:
            raise UnsupportedBook("not a MOBI/AZW file")
        self.data = data
        self.kind = data[60:68]
        count = struct.unpack_from(">H", data, 76)[0]
        if len(data) < 78 + 8 * count:
            raise UnsupportedBook("damaged file (truncated record table)")
        self.offsets = [struct.unpack_from(">I", data, 78 + 8 * i)[0] for i in range(count)]
        self.offsets.append(len(data))

    def __len__(self) -> int:
        return len(self.offsets) - 1

    def record(self, i: int) -> bytes:
        if not 0 <= i < len(self):
            raise IndexError(f"record {i} is missing")
        if max(self.offsets[i], self.offsets[i + 1]) > len(self.data):
            raise UnsupportedBook(f"damaged file (record {i} runs past the end; truncated?)")
        return self.data[self.offsets[i]:self.offsets[i + 1]]


def _u16(data: bytes, offset: int) -> int:
    return struct.unpack_from(">H", data, offset)[0]


def _u32(data: bytes, offset: int) -> int:
    return struct.unpack_from(">I", data, offset)[0]


def _section_markup(pdb: _Pdb, first: int) -> str:
    """Decode the text of the book section whose header is record `first`.

    Record indexes stored in a header (HUFF, FDST) count from that header.
    """
    header = pdb.record(first)
    compression = _u16(header, 0)
    text_records = _u16(header, 8)
    # Offset 12 is the encryption type in a MOBI book; a plain PalmDOC
    # (TEXtREAd) file keeps its reading position there and has no DRM.
    if pdb.kind == b"BOOKMOBI" and _u16(header, 12) != 0:
        raise UnsupportedBook("DRM-protected; this tool only reads DRM-free books")
    flags, codepage, version = 0, 1252, 0
    if header[16:20] == b"MOBI":
        header_len = _u32(header, 20)
        codepage = _u32(header, 28)
        version = _u32(header, 36)
        if header_len >= 0xE4 and len(header) >= 0xF4:
            flags = _u16(header, 0xF2)
    if compression == PALMDOC:
        decode = palmdoc_decompress
    elif compression == UNCOMPRESSED:
        decode = bytes
    elif compression == HUFF_CDIC:
        huff_index, huff_count = struct.unpack_from(">II", header, 0x70)
        start = first + huff_index
        cdics = [pdb.record(start + k) for k in range(1, huff_count)]
        decode = HuffCdic(pdb.record(start), cdics).unpack
    else:
        raise UnsupportedBook(f"unknown compression type {compression}")
    raw = b"".join(
        decode(_strip_trailing_entries(pdb.record(first + i), flags))
        for i in range(1, text_records + 1)
    )
    if version >= 8:
        raw = _first_flow(pdb, first, header, raw)
    encoding = "utf-8" if codepage == 65001 else "cp1252"
    return raw.decode(encoding, "replace")


def _first_flow(pdb: _Pdb, first: int, header: bytes, raw: bytes) -> bytes:
    """Keep only flow 0 (the HTML) of a KF8 text; later flows hold CSS and SVG.

    Without a usable FDST record the whole text is kept.
    """
    if len(header) < 0xC4:
        return raw
    index = _u32(header, 0xC0)
    if index == NO_INDEX or not 0 < first + index < len(pdb):
        return raw
    fdst = pdb.record(first + index)
    if fdst[:4] != b"FDST":
        return raw
    try:
        table, count = struct.unpack_from(">II", fdst, 4)
        start, end = struct.unpack_from(">II", fdst, table) if count else (0, 0)
    except struct.error:
        return raw
    if not start < end or start >= len(raw):
        return raw
    return raw[start:end]


def _exth(header: bytes) -> dict[int, bytes]:
    if header[16:20] != b"MOBI":
        return {}
    pos = 16 + _u32(header, 20)
    if header[pos:pos + 4] != b"EXTH":
        return {}
    count = _u32(header, pos + 8)
    pos += 12
    records: dict[int, bytes] = {}
    for _ in range(count):
        if pos + 8 > len(header):
            break
        kind, length = struct.unpack_from(">II", header, pos)
        if length < 8:
            break
        records.setdefault(kind, header[pos + 8:pos + length])
        pos += length
    return records


def _kf8_header_index(pdb: _Pdb, header: bytes) -> int | None:
    """Index of the KF8 header in a combination (MOBI6 + KF8) file, else None.

    EXTH 121 names the record; it counts only when a BOUNDARY record sits just
    before it and it carries a MOBI header. Standalone AZW3 files reuse EXTH
    121 for other purposes, so the value alone proves nothing.
    """
    value = _exth(header).get(EXTH_KF8_HEADER)
    if value is None or len(value) < 4:
        return None
    index = _u32(value, 0)
    if index == NO_INDEX or not 1 <= index < len(pdb):
        return None
    if pdb.record(index - 1) != b"BOUNDARY" or pdb.record(index)[16:20] != b"MOBI":
        return None
    return index


def _drop_css_tail(markup: str) -> str:
    """Drop anything after the last </html> that holds no markup (CSS flows)."""
    match = None
    for match in re.finditer(r"</html\s*>", markup, flags=re.I):
        pass
    if match is None or "<" in markup[match.end():]:
        return markup
    return markup[:match.end()]


_BLOCK_TAGS = re.compile(r"<(?:p|br|div|h[1-6]|li|tr|blockquote|pre|mbp:pagebreak)\b[^>]*>", re.I)
_PRE_BLOCKS = re.compile(r"(<pre\b[^>]*>.*?</pre\s*>)", re.S | re.I)


def _tidy(text: str) -> str:
    """Unix line ends, no trailing spaces, at most one blank line in a row."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n\s*\n+", "\n\n", text).strip()
    return text + "\n" if text else ""


def html_to_text(markup: str) -> str:
    text = _drop_css_tail(markup)
    text = re.sub(r"<!--.*?-->", " ", text, flags=re.S)
    text = re.sub(r"<head\b[^>]*>.*?</head\s*>", " ", text, flags=re.S | re.I)
    text = re.sub(r"<(script|style)\b[^>]*>.*?</\1\s*>", " ", text, flags=re.S | re.I)
    parts = _PRE_BLOCKS.split(text)
    for i, part in enumerate(parts):
        if i % 2:
            # A <pre> block keeps its own spacing and line breaks.
            parts[i] = re.sub(r"<[^>]+>", "", _BLOCK_TAGS.sub("\n", part)) + "\n"
            continue
        # Elsewhere a line break in the markup is only a space, as in a
        # browser; block tags make the line breaks.
        part = re.sub(r"[ \t\n\r\f]+", " ", part)
        part = re.sub(r"<[^>]+>", "", _BLOCK_TAGS.sub("\n", part))
        part = re.sub(r" *\n *", "\n", re.sub(r" {2,}", " ", part))
        parts[i] = part.lstrip(" ") if i else part
    return _tidy(html.unescape("".join(parts)))


def _extract_text(data: bytes) -> str:
    if data.startswith(KFX_MAGICS):
        raise UnsupportedBook("KFX format is not supported")
    pdb = _Pdb(data)
    if pdb.kind == b"TEXtREAd":
        # A plain PalmDOC file holds plain text, not HTML.
        text = _tidy(_section_markup(pdb, 0))
    else:
        text = html_to_text(_section_markup(pdb, 0))
        # A broken KF8 section never costs the book: record 0's text stands.
        try:
            kf8 = _kf8_header_index(pdb, pdb.record(0))
            kf8_text = "" if kf8 is None else html_to_text(_section_markup(pdb, kf8))
        except (UnsupportedBook,) + PARSE_ERRORS:
            kf8_text = ""
        if len(kf8_text) > len(text):
            text = kf8_text
    if not text:
        raise UnsupportedBook("no text (image-only book?)")
    return text


def extract_text(data: bytes) -> str:
    """Return the plain text of a DRM-free MOBI/AZW/AZW3 book given as bytes.

    Raises UnsupportedBook for any book it cannot read: DRM, KFX, no text, or
    a damaged file.
    """
    try:
        return _extract_text(data)
    except PARSE_ERRORS as exc:
        name = "struct.error" if isinstance(exc, struct.error) else type(exc).__name__
        raise UnsupportedBook(f"damaged file ({name}: {exc})") from exc


def extract_file(path: str | Path) -> str:
    """Return the plain text of the book file at `path`.

    Raises UnsupportedBook as extract_text does, and OSError if the file
    cannot be read.
    """
    path = Path(path)
    if path.suffix.lower() == KFX_SUFFIX:
        raise UnsupportedBook("KFX format is not supported")
    return extract_text(path.read_bytes())


class UsageError(Exception):
    pass


def _collect(inputs: list[Path], recursive: bool) -> list[Path]:
    wanted = BOOK_SUFFIXES + (KFX_SUFFIX,)
    books: list[Path] = []
    for item in inputs:
        if item.is_dir():
            found = item.rglob("*") if recursive else item.iterdir()
            books += sorted((p for p in found if p.suffix.lower() in wanted and p.is_file()),
                            key=lambda p: (str(p).casefold(), str(p)))
        elif item.is_file():
            books.append(item)
        else:
            raise UsageError(f"{item}: no such file or directory")
    return books


def _output_name(book: Path, used: set[str]) -> str:
    """stem.txt, or the full file name plus .txt when that is already taken."""
    candidates = [book.stem + ".txt", book.name + ".txt"]
    n = 2
    while all(c.casefold() in used for c in candidates):
        candidates.append(f"{book.name}.{n}.txt")
        n += 1
    return next(c for c in candidates if c.casefold() not in used)


def _write_stdout(text: str) -> None:
    stream = sys.stdout
    if hasattr(stream, "reconfigure"):
        stream.reconfigure(encoding="utf-8")
    stream.write(text)
    stream.flush()


def _reader_gone(exc: OSError) -> bool:
    """True when a stdout write failed because the reader closed the pipe.

    POSIX raises BrokenPipeError (EPIPE). Windows raises it only for a write
    already waiting when the reader closes; a write that starts afterwards
    fails with EINVAL.
    """
    return isinstance(exc, BrokenPipeError) or exc.errno in (errno.EPIPE, errno.EINVAL)


def _silence_stdout() -> None:
    """After a failed write, point stdout at devnull so the exit flush is quiet."""
    try:
        fd = sys.stdout.fileno()
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, fd)
        os.close(devnull)
    except (OSError, ValueError, AttributeError):
        pass


def _one_line(exc: BaseException) -> str:
    message = str(exc) if isinstance(exc, UnsupportedBook) else f"unreadable ({type(exc).__name__}: {exc})"
    return " ".join(message.split())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("inputs", nargs="+", help="book files or folders of books")
    parser.add_argument("-o", "--out", help="output file for one book, or output folder")
    parser.add_argument("-r", "--recursive", action="store_true", help="also read books in subfolders")
    parser.add_argument("--version", action="version", version=__version__)
    args = parser.parse_args(argv)

    inputs = [Path(p) for p in args.inputs]
    try:
        books = _collect(inputs, args.recursive)
    except (UsageError, OSError) as exc:
        print(f"kindle_text: error: {exc}", file=sys.stderr)
        return 2
    if not books:
        print("kindle_text: error: no books found", file=sys.stderr)
        return 2

    out = Path(args.out) if args.out else None
    to_dir = out is not None and (
        len(inputs) > 1
        or any(p.is_dir() for p in inputs)
        or out.is_dir()
        or args.out.endswith(("/", "\\"))
    )
    if to_dir:
        if out.exists() and not out.is_dir():
            print(f"kindle_text: error: -o {out} is a file; with a folder or several "
                  f"inputs -o must be a folder", file=sys.stderr)
            return 2
        try:
            out.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            print(f"kindle_text: error: cannot create {out}: {exc}", file=sys.stderr)
            return 2

    used: set[str] = set()
    converted = skipped = 0
    for book in books:
        try:
            text = extract_file(book)
        except BOOK_ERRORS as exc:
            print(f"{book}: skipped: {_one_line(exc)}", file=sys.stderr)
            skipped += 1
            continue
        if out is None:
            try:
                _write_stdout(text)
            except OSError as exc:
                _silence_stdout()
                if _reader_gone(exc):
                    return 1 if skipped else 0
                print(f"kindle_text: error: cannot write to stdout: {exc}", file=sys.stderr)
                return 1
        else:
            target = out / _output_name(book, used) if to_dir else out
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(text, encoding="utf-8")
            except OSError as exc:
                print(f"{book}: skipped: cannot write {target}: {exc.strerror or exc}", file=sys.stderr)
                skipped += 1
                continue
            used.add(target.name.casefold())
        converted += 1
    if len(books) > 1:
        print(f"{converted} converted, {skipped} skipped", file=sys.stderr)
    return 1 if skipped else 0


if __name__ == "__main__":
    sys.exit(main())
