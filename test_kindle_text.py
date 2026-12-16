import struct
import subprocess
import sys
import unittest
from pathlib import Path
import tempfile

import kindle_text as kt


def build_mobi(text_records, compression=1, encrypted=0, exth=b"", extra_flags=0, codepage=65001):
    """Build a minimal PDB/MOBI file in memory: record 0 header + text records."""
    total = sum(len(r) for r in text_records)
    palm = struct.pack(">HHIHHHH", compression, 0, total, len(text_records), 4096, encrypted, 0)
    mobi = bytearray(0xE8)
    mobi[0:4] = b"MOBI"
    struct.pack_into(">I", mobi, 4, 0xE8)
    struct.pack_into(">I", mobi, 12, codepage)
    struct.pack_into(">H", mobi, 0xF2 - 16, extra_flags)
    record0 = palm + bytes(mobi) + exth
    records = [record0] + list(text_records)
    header = bytearray(78)
    struct.pack_into(">H", header, 76, len(records))
    offset = 78 + 8 * len(records) + 2
    table = bytearray()
    for rec in records:
        table += struct.pack(">II", offset, 0)
        offset += len(rec)
    return bytes(header) + bytes(table) + b"\0\0" + b"".join(records)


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


class ExtractTest(unittest.TestCase):
    def test_uncompressed_book_html_is_stripped(self):
        book = build_mobi([b"<html><body><p>Hello &amp; welcome.</p>", b"<p>Second record.</p></body></html>"])
        self.assertEqual(kt.extract_text(book), "Hello & welcome.\nSecond record.\n")

    def test_palmdoc_book(self):
        book = build_mobi([b"<p>abc\x80\x1b</p>"], compression=2)
        self.assertEqual(kt.extract_text(book), "abcabcabc\n")

    def test_trailing_multibyte_entry_is_stripped(self):
        # flag bit 0: the last byte's low two bits + 1 = bytes to drop, itself included
        book = build_mobi([b"<p>kept</p>JUN\x03"], extra_flags=1)
        self.assertEqual(kt.extract_text(book), "kept\n")

    def test_utf8_text(self):
        book = build_mobi(["<p>Café — naïve</p>".encode()])
        self.assertEqual(kt.extract_text(book), "Café — naïve\n")

    def test_drm_is_refused(self):
        with self.assertRaises(kt.UnsupportedBook):
            kt.extract_text(build_mobi([b"<p>x</p>"], encrypted=2))

    def test_huff_is_refused(self):
        with self.assertRaises(kt.UnsupportedBook):
            kt.extract_text(build_mobi([b"<p>x</p>"], compression=17480))

    def test_not_a_book(self):
        with self.assertRaises(kt.UnsupportedBook):
            kt.extract_text(b"short")


class CliTest(unittest.TestCase):
    def test_directory_to_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "in").mkdir()
            (tmp / "in" / "a.mobi").write_bytes(build_mobi([b"<p>alpha</p>"]))
            (tmp / "in" / "b.azw3").write_bytes(build_mobi([b"<p>beta</p>"]))
            (tmp / "in" / "c.azw").write_bytes(build_mobi([b"<p>x</p>"], encrypted=1))
            run = subprocess.run(
                [sys.executable, str(Path(kt.__file__)), str(tmp / "in"), "-o", str(tmp / "out")],
                capture_output=True, text=True,
            )
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertEqual((tmp / "out" / "a.txt").read_text(encoding="utf-8"), "alpha\n")
            self.assertEqual((tmp / "out" / "b.txt").read_text(encoding="utf-8"), "beta\n")
            self.assertFalse((tmp / "out" / "c.txt").exists())
            self.assertIn("DRM", run.stderr)


if __name__ == "__main__":
    unittest.main()
