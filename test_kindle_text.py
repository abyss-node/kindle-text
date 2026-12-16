import errno
import io
import random
import struct
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

# `python -P test_kindle_text.py` leaves this folder off sys.path.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import kindle_text as kt  # noqa: E402

SCRIPT = str(Path(kt.__file__).resolve())
NO_INDEX = 0xFFFFFFFF


# ---------------------------------------------------------------- fixtures

def build_pdb(records, kind=b"BOOKMOBI"):
    """A Palm database: 78-byte header, record table, then the records."""
    header = bytearray(78)
    header[60:68] = kind
    struct.pack_into(">H", header, 76, len(records))
    offset = 78 + 8 * len(records) + 2
    table = bytearray()
    for uid, rec in enumerate(records):
        table += struct.pack(">II", offset, uid)
        offset += len(rec)
    return bytes(header) + bytes(table) + b"\0\0" + b"".join(records)


def exth_block(items):
    body = b"".join(struct.pack(">II", kind, 8 + len(value)) + value for kind, value in items.items())
    return b"EXTH" + struct.pack(">II", 12 + len(body), len(items)) + body


def mobi_header(text_records, compression=1, encrypted=0, codepage=65001, extra_flags=0,
                version=6, exth=None, huff=(0, 0), fdst=NO_INDEX):
    """Record 0 of a MOBI section: PalmDOC header, MOBI header, optional EXTH."""
    total = sum(len(r) for r in text_records)
    palm = struct.pack(">HHIHHHH", compression, 0, total, len(text_records), 4096, encrypted, 0)
    mobi = bytearray(0xE8)
    mobi[0:4] = b"MOBI"
    struct.pack_into(">I", mobi, 0x14 - 16, 0xE8)
    struct.pack_into(">I", mobi, 0x1C - 16, codepage)
    struct.pack_into(">I", mobi, 0x24 - 16, version)
    struct.pack_into(">II", mobi, 0x70 - 16, *huff)
    struct.pack_into(">I", mobi, 0x80 - 16, 0x40 if exth else 0)
    struct.pack_into(">I", mobi, 0xC0 - 16, fdst)
    struct.pack_into(">H", mobi, 0xF2 - 16, extra_flags)
    return palm + bytes(mobi) + (exth_block(exth) if exth else b"")


def build_mobi(text_records, extra_records=(), **header):
    """A one-section book: header, text records, then any extra records (HUFF, FDST)."""
    return build_pdb([mobi_header(text_records, **header)] + list(text_records) + list(extra_records))


def fdst_record(flows):
    return b"FDST" + struct.pack(">II", 12, len(flows)) + b"".join(struct.pack(">II", s, e) for s, e in flows)


def flows_of(*parts):
    """The raw KF8 text and its FDST record for the given flows."""
    bounds, pos = [], 0
    for part in parts:
        bounds.append((pos, pos + len(part)))
        pos += len(part)
    return b"".join(parts), fdst_record(bounds)


def build_combination(mobi6_records, kf8_records, kf8_extra=(), kf8_header=None, boundary=b"BOUNDARY",
                      record0=None, edit_kf8_header=None):
    """A MOBI6 + KF8 file: MOBI6 section, BOUNDARY, KF8 header, KF8 text, KF8 extras.

    EXTH 121 in record 0 names the KF8 header record. `edit_kf8_header`, if
    given, rewrites the KF8 header's bytes.
    """
    kf8_index = 1 + len(mobi6_records) + 1
    record0 = dict(record0 or {})
    record0.setdefault("exth", {121: struct.pack(">I", kf8_index)})
    header8 = mobi_header(kf8_records, version=8, **(kf8_header or {}))
    if edit_kf8_header:
        header8 = edit_kf8_header(header8)
    records = [mobi_header(mobi6_records, **record0), *mobi6_records, boundary, header8, *kf8_records,
               *kf8_extra]
    return build_pdb(records)


def chunks(data, size=4096):
    return [data[i:i + size] for i in range(0, len(data), size)] or [b""]


# HUFF/CDIC fixtures. A HUFF record is a 24-byte header, then dict1 (256
# u32 entries indexed by the code's top byte: code length in bits 0-4,
# "terminal" in bit 7, max code above bit 8), then dict2 (32 pairs of
# min/max code per code length). A CDIC record holds phrases; a phrase
# whose top length bit is clear is itself HUFF-compressed.

def huff_record(dict1, pairs):
    head = b"HUFF" + struct.pack(">IIIII", 24, 24, 24 + 1024, 0, 0)
    return (head + b"".join(struct.pack(">I", v) for v in dict1)
            + b"".join(struct.pack(">II", lo, hi) for lo, hi in pairs))


def cdic_records(phrases, bits):
    per = 1 << bits
    out = []
    for i in range(0, len(phrases), per):
        chunk = phrases[i:i + per]
        table, body = b"", b""
        for data, flagged in chunk:
            table += struct.pack(">H", 2 * len(chunk) + len(body))
            body += struct.pack(">H", len(data) | (0x8000 if flagged else 0)) + data
        out.append(b"CDIC" + struct.pack(">III", 16, len(phrases), bits) + table + body)
    return out


# Byte code: every dict1 entry is an 8-bit terminal code with max code 255,
# so byte b decodes to phrase 255 - b. Phrase c (c >= 1) is the literal byte
# c; phrase 0 is a non-flagged phrase that must be decompressed recursively.
BYTE_HUFF = huff_record([(255 << 8) | 0x80 | 8] * 256, [(0, 0)] * 32)
NESTED = b"nested "


def byte_encode(indexes):
    return bytes(255 - i for i in indexes)


BYTE_PHRASES = [(byte_encode(NESTED), False)] + [(bytes([c]), True) for c in range(1, 256)]
BYTE_CDICS = cdic_records(BYTE_PHRASES, bits=7)  # two CDIC records of 128 phrases


def byte_huff_text(text, nested_at=()):
    """Encode `text`, inserting the nested phrase before each index in `nested_at`."""
    indexes = []
    for i, ch in enumerate(text.encode()):
        if i in nested_at:
            indexes.append(0)
        indexes.append(ch)
    return byte_encode(indexes)


def build_huff_book(records, **header):
    """records are byte-code-compressed; HUFF and CDICs follow the text."""
    huff = (1 + len(records), 1 + len(BYTE_CDICS))
    return build_mobi(records, extra_records=[BYTE_HUFF] + BYTE_CDICS, compression=kt.HUFF_CDIC,
                      huff=huff, **header)


# Variable-length canonical code: "1" is phrase 0; 9-bit codes 01xxxxxxx are
# phrases 1-128 (256 - value); 10-bit codes 00xxxxxxxx are phrases 129-384
# (384 - value). Top bytes below 128 are non-terminal, so the decoder must
# search dict2 for the code length.
def multi_length_huff():
    dict1 = [(1 << 8) | 0x80 | 1 if b >= 128 else 9 for b in range(256)]
    pairs = [(0, 0)] * 32
    pairs[8] = (128, 256)
    pairs[9] = (0, 384)
    return huff_record(dict1, pairs)


def multi_length_bits(phrase):
    if phrase == 0:
        return "1"
    if phrase <= 128:
        return format(256 - phrase, "09b")
    return format(384 - phrase, "010b")


def pack_bits(bits):
    bits += "0" * (-len(bits) % 8)
    return int(bits, 2).to_bytes(len(bits) // 8, "big") if bits else b""


def multi_length_encode(data, nested_at=()):
    bits = ""
    for i, byte in enumerate(data):
        if i in nested_at:
            bits += multi_length_bits(0)
        # vowels take the 10-bit codes, everything else the 9-bit ones
        phrase = 129 + byte if chr(byte) in "aeiou" else 1 + byte
        bits += multi_length_bits(phrase)
    return pack_bits(bits)


def multi_length_phrases():
    nested = (multi_length_encode(NESTED), False)
    return [nested] + [(bytes([b]), True) for b in range(128)] + [(bytes([b]), True) for b in range(256)]


def run_cli(*args):
    return subprocess.run([sys.executable, SCRIPT, *map(str, args)], capture_output=True, text=True,
                          encoding="utf-8")


# ------------------------------------------------------------------- tests

class PalmDocTest(unittest.TestCase):
    def test_literals_and_backreference(self):
        # 'abc' then a back-reference of distance 3, length 6
        self.assertEqual(kt.palmdoc_decompress(b"abc\x80\x1b"), b"abcabcabc")

    def test_space_plus_char(self):
        self.assertEqual(kt.palmdoc_decompress(b"x\xe1"), b"x a")

    def test_literal_run(self):
        self.assertEqual(kt.palmdoc_decompress(b"\x03\xc3\xa9!"), b"\xc3\xa9!")

    def test_bad_distance_does_not_crash(self):
        self.assertEqual(kt.palmdoc_decompress(b"a\x80\xff"), b"a")

    def test_distance_uses_all_eleven_bits(self):
        rng = random.Random(7)
        literal = bytes(rng.choice(b"abcdefghijklmnopqrstuvwxyz") for _ in range(1100))
        distance, length = 1050, 10
        pair = 0x8000 | (distance << 3) | (length - 3)
        out = kt.palmdoc_decompress(literal + struct.pack(">H", pair))
        self.assertEqual(out, literal + literal[-distance:][:length])


class TrailingEntriesTest(unittest.TestCase):
    def test_multibyte_overlap_is_stripped(self):
        # flag bit 0: the last byte's low two bits + 1 = bytes to drop, itself included
        book = build_mobi([b"<p>kept</p>JUN\x03"], extra_flags=1)
        self.assertEqual(kt.extract_text(book), "kept\n")

    def test_varint_entry_over_127_bytes(self):
        # flag bit 1: one trailing entry of 200 bytes whose size is the backward
        # varint 0x81 0x48 = (1 << 7) | 0x48; the high bit marks the first byte.
        entry = b"Z" * 198 + b"\x81\x48"
        book = build_mobi([b"<p>kept</p>" + entry], extra_flags=0b10)
        self.assertEqual(kt.extract_text(book), "kept\n")

    def test_entries_then_multibyte(self):
        # bits 1 and 2 set: two entries at the end, the multibyte byte before them
        record = b"<p>kept</p>" + b"\xe2\x80" + b"\x02" + b"Y" * 129 + b"\x81\x03" + b"X\x82"
        book = build_mobi([record], extra_flags=0b111)
        self.assertEqual(kt.extract_text(book), "kept\n")


class HuffCdicTest(unittest.TestCase):
    def test_huff_book_with_nested_phrase(self):
        records = [byte_huff_text("<p>Hello, world</p>", nested_at={10}),
                   byte_huff_text("<p>second record</p>", nested_at={3, 10})]
        self.assertEqual(kt.extract_text(build_huff_book(records)),
                         "Hello, nested world\nnested second nested record\n")

    def test_huff_records_strip_trailing_entries(self):
        record = byte_huff_text("<p>kept</p>") + b"Q\x82"
        self.assertEqual(kt.extract_text(build_huff_book([record], extra_flags=0b10)), "kept\n")

    def test_variable_length_codes(self):
        cdics = cdic_records(multi_length_phrases(), bits=8)
        decoder = kt.HuffCdic(multi_length_huff(), cdics)
        data = b"A quiet evening, unusual audio."
        self.assertEqual(decoder.unpack(multi_length_encode(data, nested_at={2, 8})),
                         b"A nested quiet nested evening, unusual audio.")

    def test_bad_huff_record_is_refused(self):
        with self.assertRaises(kt.UnsupportedBook):
            kt.HuffCdic(b"JUNK" + BYTE_HUFF[4:], BYTE_CDICS)


class EncodingTest(unittest.TestCase):
    def test_utf8_text(self):
        book = build_mobi(["<p>Café — naïve</p>".encode()])
        self.assertEqual(kt.extract_text(book), "Café — naïve\n")

    def test_cp1252_text(self):
        book = build_mobi([b"<p>caf\xe9 \x93quoted\x94 \x96 dash</p>"], codepage=1252)
        self.assertEqual(kt.extract_text(book), "café “quoted” – dash\n")

    def test_plain_palmdoc_file_is_plain_text(self):
        # A TEXtREAd record 0 is only the 16-byte PalmDOC header; offset 12
        # holds the reading position (here 70000), not an encryption type.
        text = b"Line one\r\nLine two & <three>\n\n\n\nPara two"
        record0 = struct.pack(">HHIHHI", 1, 0, len(text), 1, 4096, 70000)
        book = build_pdb([record0, text], kind=b"TEXtREAd")
        self.assertEqual(kt.extract_text(book), "Line one\nLine two & <three>\n\nPara two\n")


class HtmlTest(unittest.TestCase):
    def test_uncompressed_book_html_is_stripped(self):
        book = build_mobi([b"<html><body><p>Hello &amp; welcome.</p>", b"<p>Second record.</p></body></html>"])
        self.assertEqual(kt.extract_text(book), "Hello & welcome.\nSecond record.\n")

    def test_palmdoc_book(self):
        book = build_mobi([b"<p>abc\x80\x1b</p>"], compression=2)
        self.assertEqual(kt.extract_text(book), "abcabcabc\n")

    def test_head_title_style_link_are_dropped(self):
        markup = ('<html><head><title>Running Title</title><link rel="stylesheet" href="a.css"/>'
                  '<style type="text/css">p { margin: 0 }</style></head>'
                  '<body><style>.x { color: red }</style><p>Body only.</p><!-- a note --></body></html>')
        self.assertEqual(kt.html_to_text(markup), "Body only.\n")

    def test_every_head_of_a_multi_part_text_is_dropped(self):
        part = "<html><head><title>Part {0}</title></head><body><p>Chapter {0}</p></body></html>"
        self.assertEqual(kt.html_to_text(part.format(1) + part.format(2)), "Chapter 1\nChapter 2\n")

    def test_header_element_is_not_head(self):
        self.assertEqual(kt.html_to_text("<body><header>Masthead</header><p>Text</p></body>"),
                         "Masthead\nText\n")

    def test_css_only_tail_is_dropped(self):
        markup = "<html><body><p>Words</p></body></html>p.calibre { margin: 0; }\n.c2 { font-weight: bold }"
        self.assertEqual(kt.html_to_text(markup), "Words\n")

    def test_line_breaks_in_markup_are_spaces(self):
        # As in a browser: only block tags break lines; source line breaks are spaces.
        markup = ('<p>See <a href="#n1">the note</a>\n, then\n   read\ton.</p>\n'
                  '<p>\n  Next\r\nparagraph &amp;\u00a0more.</p><p>Tags <i> </i> between.</p>')
        self.assertEqual(kt.html_to_text(markup),
                         "See the note , then read on.\nNext paragraph &\u00a0more.\nTags between.\n")

    def test_pre_keeps_its_lines(self):
        markup = "<p>Code:</p><pre>def f():\n    return  1</pre>\nthen <p>After.</p>"
        self.assertEqual(kt.html_to_text(markup), "Code:\ndef f():\n    return  1\nthen\nAfter.\n")


class Kf8Test(unittest.TestCase):
    HTML = (b'<html><head><title>Book Title</title></head>'
            b'<body><p>The KF8 text is the longer one.</p></body></html>')
    SVG = b'<svg xmlns="http://www.w3.org/2000/svg"><text>SVG flow</text></svg>'
    CSS = b"p { margin: 0 }"

    def test_standalone_azw3_keeps_flow_zero(self):
        raw, fdst = flows_of(self.HTML, self.SVG, self.CSS)
        texts = chunks(raw, 40)
        book = build_mobi(texts, extra_records=[fdst], version=8, fdst=1 + len(texts))
        self.assertEqual(kt.extract_text(book), "The KF8 text is the longer one.\n")

    def test_unusable_fdst_keeps_every_flow(self):
        raw = self.HTML + self.SVG
        for fdst in (b"FDST" + struct.pack(">II", 9999, 1), b"FDST" + struct.pack(">II", 12, 0)):
            book = build_mobi([raw], extra_records=[fdst], version=8, fdst=2)
            self.assertEqual(kt.extract_text(book), "The KF8 text is the longer one.SVG flow\n")

    def test_mobi6_section_ignores_fdst(self):
        # In a MOBI6 header the field at 0xC0 holds content record numbers, not an FDST index.
        text = b"<p>First part.</p><p>Second part of a MOBI6 book.</p>"
        fdst = fdst_record([(0, 18), (18, len(text))])
        book = build_mobi([text], extra_records=[fdst], version=6, fdst=2)
        self.assertEqual(kt.extract_text(book), "First part.\nSecond part of a MOBI6 book.\n")

    def test_kf8_without_fdst_keeps_all_but_css_tail(self):
        book = build_mobi([self.HTML + self.CSS], version=8)
        self.assertEqual(kt.extract_text(book), "The KF8 text is the longer one.\n")

    def test_combination_file_uses_kf8_section(self):
        raw, fdst = flows_of(self.HTML, self.SVG, self.CSS)
        texts = chunks(raw, 50)
        book = build_combination([b"<p>Old text.</p>"], texts, kf8_extra=[fdst],
                                 kf8_header={"fdst": 1 + len(texts)})
        self.assertEqual(kt.extract_text(book), "The KF8 text is the longer one.\n")

    def test_combination_file_with_huff_kf8_section(self):
        text = "<html><body><p>Compressed KF8 section.</p></body></html>"
        records = [byte_huff_text(text[:30]), byte_huff_text(text[30:])]
        huff = (1 + len(records), 1 + len(BYTE_CDICS))
        book = build_combination([b"<p>Old.</p>"], records, kf8_extra=[BYTE_HUFF] + BYTE_CDICS,
                                 kf8_header={"compression": kt.HUFF_CDIC, "huff": huff})
        self.assertEqual(kt.extract_text(book), "Compressed KF8 section.\n")

    def test_section_choice_compares_text_not_markup(self):
        heavy = b'<p class="' + b"c" * 400 + b'">MOBI6 short.</p>'
        light = b"<p>KF8 has the longer text.</p>"
        self.assertEqual(kt.extract_text(build_combination([heavy], [light])), "KF8 has the longer text.\n")
        kf8_heavy = b"<html><head><style>" + b"p{}" * 200 + b"</style></head><body><p>KF8.</p></body></html>"
        mobi6 = b"<p>The MOBI6 text wins here.</p>"
        self.assertEqual(kt.extract_text(build_combination([mobi6], [kf8_heavy])), "The MOBI6 text wins here.\n")

    def test_exth_121_without_boundary_is_ignored(self):
        # Standalone files reuse EXTH 121; only a BOUNDARY record makes it a KF8 header.
        decoy = b"<p>A decoy section that has much more text than record 0.</p>"
        book = build_combination([b"<p>Record 0 text.</p>"], [decoy], boundary=b"NOTBOUND")
        self.assertEqual(kt.extract_text(book), "Record 0 text.\n")

    def test_boundary_without_mobi_header_is_ignored(self):
        book = build_combination([b"<p>Record 0 text.</p>"], [b"<p>A longer KF8 text than record 0.</p>"])
        header = book.index(b"BOUNDARY") + 8  # the KF8 header follows; spoil its MOBI magic
        broken = book[:header + 16] + b"JUNK" + book[header + 20:]
        self.assertEqual(kt.extract_text(broken), "Record 0 text.\n")

    def test_unreadable_kf8_section_falls_back_to_record_0(self):
        for bad in ({"compression": 18766}, {"encrypted": 2}):
            book = build_combination([b"<p>Record 0 text.</p>"], [b"<p>Longer KF8 text here.</p>"],
                                     kf8_header=bad)
            self.assertEqual(kt.extract_text(book), "Record 0 text.\n")

    def test_kf8_section_that_raises_falls_back_to_record_0(self):
        edits = {
            # claims 40 text records where the file holds 1: IndexError
            "too many records": lambda h: h[:8] + struct.pack(">H", 40) + h[10:],
            # cut off inside the MOBI header: struct.error
            "cut short": lambda h: h[:24],
        }
        for name, edit in edits.items():
            book = build_combination([b"<p>Record 0 text.</p>"], [b"<p>A longer KF8 text than record 0.</p>"],
                                     edit_kf8_header=edit)
            with self.subTest(name):
                self.assertEqual(kt.extract_text(book), "Record 0 text.\n")

    def test_kf8_index_past_the_end_falls_back(self):
        book = build_combination([b"<p>Record 0 text.</p>"], [b"<p>x</p>"],
                                 record0={"exth": {121: struct.pack(">I", 999)}})
        self.assertEqual(kt.extract_text(book), "Record 0 text.\n")


class RefusalTest(unittest.TestCase):
    def assertRefused(self, data, reason):
        with self.assertRaises(kt.UnsupportedBook) as ctx:
            kt.extract_text(data)
        self.assertIn(reason, str(ctx.exception))

    def test_drm_is_refused(self):
        self.assertRefused(build_mobi([b"<p>x</p>"], encrypted=2), "DRM")

    def test_drm_in_record_0_is_refused_even_with_kf8(self):
        book = build_combination([b"<p>x</p>"], [b"<p>longer text</p>"], record0={
            "encrypted": 2, "exth": {121: struct.pack(">I", 3)}})
        self.assertRefused(book, "DRM")

    def test_kfx_is_refused(self):
        self.assertRefused(b"\xeaDRMION\xee" + bytes(100), "KFX")
        self.assertRefused(b"CONT\x02\x00" + bytes(100), "KFX")

    def test_image_only_book_is_refused(self):
        self.assertRefused(build_mobi([b'<html><body><img src="kindle:embed:0001"/></body></html>']),
                           "no text")
        self.assertRefused(build_mobi([]), "no text")

    def test_not_a_book(self):
        self.assertRefused(b"short", "not a MOBI")
        self.assertRefused(b"%PDF-1.5" + bytes(200), "not a MOBI")

    def test_unknown_compression_is_refused(self):
        self.assertRefused(build_mobi([b"<p>x</p>"], compression=99), "unknown compression")

    def test_truncated_file_is_refused_as_damaged(self):
        # The README promises UnsupportedBook, not a parser error, for a damaged file.
        book = build_mobi([b"<p>hello there</p>"])
        with tempfile.TemporaryDirectory() as tmp:
            for cut, reason in ((80, "truncated record table"), (100, "runs past the end"),
                                (200, "runs past the end")):
                path = Path(tmp) / f"cut{cut}.azw3"
                path.write_bytes(book[:cut])
                with self.subTest(cut=cut), self.assertRaises(kt.UnsupportedBook) as ctx:
                    kt.extract_file(path)
                self.assertIn(reason, str(ctx.exception))

    def test_parse_error_becomes_unsupported_book(self):
        # Record 0 says two text records; the file has one.
        book = build_pdb([mobi_header([b"<p>a</p>", b"<p>b</p>"]), b"<p>a</p>"])
        self.assertRefused(book, "damaged file (IndexError: record 2 is missing)")
        # Record 0 too short to hold the PalmDOC header.
        self.assertRefused(build_pdb([b"\0\x01\0\0", b"<p>x</p>"]), "damaged file (struct.error:")

    def test_damaged_books_raise_only_unsupported_book(self):
        rng = random.Random(1)
        raw, fdst = flows_of(Kf8Test.HTML, Kf8Test.SVG)
        books = [
            build_huff_book([byte_huff_text("<p>Hello, world</p>", nested_at={7})], extra_flags=0b11),
            build_combination([b"<p>Old.</p>"], chunks(raw, 30), kf8_extra=[fdst],
                              kf8_header={"fdst": 1 + len(chunks(raw, 30)), "compression": 1}),
        ]
        for book in books:
            cases = [book[:n] for n in range(0, len(book), 13)]
            for _ in range(300):
                damaged = bytearray(book)
                for _ in range(rng.randint(1, 8)):
                    damaged[rng.randrange(len(damaged))] = rng.randrange(256)
                cases.append(bytes(damaged))
            for case in cases:
                try:
                    kt.extract_text(case)
                except kt.UnsupportedBook:
                    pass


class CliTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def book(self, rel, text=None, **header):
        path = self.tmp / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        body = text if text is not None else f"<p>{path.name}</p>"
        path.write_bytes(build_mobi([body.encode()], **header))
        return path

    def test_folder_to_folder(self):
        self.book("in/a.mobi", "<p>alpha</p>")
        self.book("in/b.azw3", "<p>beta</p>")
        run = run_cli(self.tmp / "in", "-o", self.tmp / "out")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual((self.tmp / "out" / "a.txt").read_text(encoding="utf-8"), "alpha\n")
        self.assertEqual((self.tmp / "out" / "b.txt").read_text(encoding="utf-8"), "beta\n")

    def test_skipped_book_gives_exit_1_and_one_line(self):
        self.book("in/a.mobi", "<p>alpha</p>")
        self.book("in/c.azw", encrypted=1)
        (self.tmp / "in" / "d.mobi").write_bytes(b"BOOKMOBI garbage")
        (self.tmp / "in" / "e.kfx").write_bytes(b"\xeaDRMION\xee" + bytes(50))
        (self.tmp / "in" / "f.KFX").write_bytes(b"PK\x03\x04" + bytes(100))
        run = run_cli(self.tmp / "in", "-o", self.tmp / "out")
        self.assertEqual(run.returncode, 1, run.stderr)
        self.assertEqual(sorted(p.name for p in (self.tmp / "out").iterdir()), ["a.txt"])
        lines = run.stderr.splitlines()
        self.assertTrue(any("c.azw: skipped: DRM" in line for line in lines), run.stderr)
        self.assertTrue(any("d.mobi: skipped:" in line for line in lines), run.stderr)
        self.assertTrue(any("e.kfx: skipped: KFX format is not supported" in line for line in lines), run.stderr)
        self.assertTrue(any("f.KFX: skipped: KFX format is not supported" in line for line in lines), run.stderr)
        self.assertNotIn("Traceback", run.stderr)

    def test_unexpected_errors_are_skips(self):
        self.book("in/a.mobi", "<p>alpha</p>")
        self.book("in/b.mobi", "<p>beta</p>")
        self.book("in/c.mobi", "<p>gamma</p>")
        real = kt.extract_text

        def flaky(data):
            if b"beta" in data:
                raise IndexError("record 9 is missing")
            if b"gamma" in data:
                raise PermissionError(errno.EACCES, "Permission denied")
            return real(data)

        with mock.patch.object(kt, "extract_text", flaky), redirect_stderr(io.StringIO()) as err:
            code = kt.main([str(self.tmp / "in"), "-o", str(self.tmp / "out")])
        self.assertEqual(code, 1)
        self.assertIn("b.mobi: skipped: unreadable (IndexError: record 9 is missing)", err.getvalue())
        self.assertIn("c.mobi: skipped: unreadable (PermissionError: [Errno 13] Permission denied)",
                      err.getvalue())
        self.assertTrue((self.tmp / "out" / "a.txt").exists())

    def test_output_that_cannot_be_written_is_a_skip(self):
        self.book("in/a.mobi", "<p>alpha</p>")
        self.book("in/b.mobi", "<p>beta</p>")
        (self.tmp / "out" / "a.txt").mkdir(parents=True)  # a folder where a.txt should go
        run = run_cli(self.tmp / "in", "-o", self.tmp / "out")
        self.assertEqual(run.returncode, 1, run.stderr)
        self.assertIn("a.mobi: skipped: cannot write ", run.stderr)
        self.assertNotIn("Traceback", run.stderr)
        self.assertEqual((self.tmp / "out" / "b.txt").read_text(encoding="utf-8"), "beta\n")

    def test_no_books_found_is_exit_2(self):
        (self.tmp / "empty").mkdir()
        run = run_cli(self.tmp / "empty")
        self.assertEqual(run.returncode, 2)
        self.assertIn("no books found", run.stderr)

    def test_missing_input_is_exit_2(self):
        run = run_cli(self.tmp / "nope.mobi")
        self.assertEqual(run.returncode, 2)
        self.assertNotIn("Traceback", run.stderr)

    def test_missing_input_among_books_converts_nothing(self):
        book = self.book("in/a.mobi", "<p>alpha</p>")
        run = run_cli(book, self.tmp / "nope.mobi", "-o", self.tmp / "out")
        self.assertEqual(run.returncode, 2)
        self.assertIn("nope.mobi: no such file or directory", run.stderr)
        self.assertFalse((self.tmp / "out").exists())

    def test_single_book_to_named_file(self):
        book = self.book("in/a.mobi", "<p>alpha</p>")
        run = run_cli(book, "-o", self.tmp / "new" / "named.txt")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual((self.tmp / "new" / "named.txt").read_text(encoding="utf-8"), "alpha\n")

    def test_single_book_into_existing_folder(self):
        book = self.book("in/a.mobi", "<p>alpha</p>")
        (self.tmp / "out").mkdir()
        run = run_cli(book, "-o", self.tmp / "out")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual((self.tmp / "out" / "a.txt").read_text(encoding="utf-8"), "alpha\n")

    def test_several_files_make_o_a_folder(self):
        a = self.book("in/a.mobi", "<p>alpha</p>")
        b = self.book("in/b.mobi", "<p>beta</p>")
        run = run_cli(a, b, "-o", self.tmp / "new" / "out.txt")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertTrue((self.tmp / "new" / "out.txt").is_dir())
        self.assertEqual((self.tmp / "new" / "out.txt" / "b.txt").read_text(encoding="utf-8"), "beta\n")

    def test_folder_input_with_o_an_existing_file_is_exit_2(self):
        self.book("in/a.mobi")
        (self.tmp / "taken.txt").write_text("keep me", encoding="utf-8")
        run = run_cli(self.tmp / "in", "-o", self.tmp / "taken.txt")
        self.assertEqual(run.returncode, 2)
        self.assertIn("is a file", run.stderr)
        self.assertNotIn("Traceback", run.stderr)
        self.assertEqual((self.tmp / "taken.txt").read_text(encoding="utf-8"), "keep me")

    def test_name_collisions_use_full_file_name(self):
        self.book("in/book.azw3", "<p>from azw3</p>")
        self.book("in/book.mobi", "<p>from mobi</p>")
        self.book("in/Book.prc", "<p>from prc</p>")
        run = run_cli(self.tmp / "in", "-o", self.tmp / "out")
        self.assertEqual(run.returncode, 0, run.stderr)
        out = self.tmp / "out"
        names = sorted(p.name for p in out.iterdir())
        # books are taken in case-insensitive name order: azw3, mobi, prc
        self.assertEqual(names, ["Book.prc.txt", "book.mobi.txt", "book.txt"])
        self.assertEqual((out / "book.txt").read_text(encoding="utf-8"), "from azw3\n")
        texts = sorted(p.read_text(encoding="utf-8") for p in out.iterdir())
        self.assertEqual(texts, ["from azw3\n", "from mobi\n", "from prc\n"])

    def test_same_file_name_in_two_folders(self):
        self.book("one/book.mobi", "<p>first</p>")
        self.book("two/book.mobi", "<p>second</p>")
        run = run_cli(self.tmp / "one", self.tmp / "two", "-o", self.tmp / "out")
        self.assertEqual(run.returncode, 0, run.stderr)
        texts = {p.name: p.read_text(encoding="utf-8") for p in (self.tmp / "out").iterdir()}
        self.assertEqual(texts, {"book.txt": "first\n", "book.mobi.txt": "second\n"})

    def test_recursive_is_opt_in(self):
        self.book("in/top.mobi", "<p>top</p>")
        self.book("in/sub/deep.azw3", "<p>deep</p>")
        flat = run_cli(self.tmp / "in", "-o", self.tmp / "flat")
        self.assertEqual(flat.returncode, 0, flat.stderr)
        self.assertEqual(sorted(p.name for p in (self.tmp / "flat").iterdir()), ["top.txt"])
        deep = run_cli(self.tmp / "in", "--recursive", "-o", self.tmp / "deep")
        self.assertEqual(deep.returncode, 0, deep.stderr)
        self.assertEqual(sorted(p.name for p in (self.tmp / "deep").iterdir()), ["deep.txt", "top.txt"])

    def test_stdout(self):
        run = run_cli(self.book("a.mobi", "<p>Café</p>"))
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout.strip(), "Café")

    def test_closed_stdout_is_quiet(self):
        big = b"<p>" + b"Filler words for a long book. " * 100_000 + b"</p>"
        path = self.tmp / "big.mobi"
        path.write_bytes(build_mobi(chunks(big)))
        proc = subprocess.Popen([sys.executable, SCRIPT, str(path)], stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE)
        proc.stdout.read(100)
        proc.stdout.close()
        err = proc.stderr.read().decode("utf-8", "replace")
        proc.stderr.close()
        self.assertEqual(proc.wait(timeout=60), 0, err)
        self.assertNotIn("Traceback", err)

    def test_reader_closing_between_books_is_quiet(self):
        # The second book takes a moment to decompress (one Python step per
        # byte), so the reader has closed the pipe before its text is written.
        # On Windows that write fails with EINVAL, not BrokenPipeError.
        self.book("in/a.mobi", "<p>alpha</p>")
        slow = build_mobi([b"<p>beta</p>" + b" " * 3_000_000], compression=2)
        (self.tmp / "in" / "b.mobi").write_bytes(slow)
        self.book("in/c.mobi", "<p>gamma</p>")
        proc = subprocess.Popen([sys.executable, SCRIPT, str(self.tmp / "in")], stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE)
        self.assertEqual(proc.stdout.read(5), b"alpha")
        proc.stdout.close()
        err = proc.stderr.read().decode("utf-8", "replace")
        proc.stderr.close()
        self.assertEqual(proc.wait(timeout=60), 0, err)
        self.assertEqual(err, "")

    def test_closed_pipe_errors_return_0(self):
        # BrokenPipeError, and the EINVAL Windows raises for a write that
        # starts after the reader has gone.
        class GoneAfterFirstBook(io.StringIO):
            def __init__(self, exc):
                super().__init__()
                self.exc = exc

            def write(self, text):
                if self.getvalue():
                    raise self.exc
                return super().write(text)

        self.book("in/a.mobi", "<p>alpha</p>")
        self.book("in/b.mobi", "<p>beta</p>")
        for exc in (BrokenPipeError(errno.EPIPE, "Broken pipe"), OSError(errno.EINVAL, "Invalid argument")):
            stdout = GoneAfterFirstBook(exc)
            with self.subTest(exc=exc), mock.patch.object(sys, "stdout", stdout), \
                    redirect_stderr(io.StringIO()) as err:
                self.assertEqual(kt.main([str(self.tmp / "in")]), 0)
                self.assertEqual(stdout.getvalue(), "alpha\n")
                self.assertEqual(err.getvalue(), "")

    def test_other_stdout_error_is_one_line_and_exit_1(self):
        class DiskFull(io.StringIO):
            def write(self, text):
                raise OSError(errno.ENOSPC, "No space left on device")

        with mock.patch.object(sys, "stdout", DiskFull()), redirect_stderr(io.StringIO()) as err:
            self.assertEqual(kt.main([str(self.book("a.mobi"))]), 1)
        self.assertEqual(err.getvalue(),
                         "kindle_text: error: cannot write to stdout: [Errno 28] No space left on device\n")


if __name__ == "__main__":
    unittest.main()
