import tempfile
import unittest
from pathlib import Path

from arc2650_romtool.core import OPCODES, Rom, ascii_text, decode, parse_search


class DecoderTests(unittest.TestCase):
    def test_golden_listing(self):
        rom = Rom(bytes.fromhex("04 42 0e 80 51 1b 7e 40 c0"), mapping="linear", origin=0x100)
        listing = list(rom.instructions(0, 100))
        self.assertEqual([i.address for i in listing], [0x100, 0x102, 0x105, 0x107, 0x108])
        self.assertEqual([i.text for i in listing], ["LODI,r0 $42", "LODA,r2 *$0051",
                                                  "BCTR,un $0105", "HALT", "NOP"])

    def test_relative_sign_and_page_wrap(self):
        for operand, target in ((0x3F, 0x2040), (0x40, 0x3FC1), (0x7F, 0x2000), (0xFF, 0x2000)):
            ins = decode(bytes([8, operand]), 0, 0x3FFF)
            self.assertEqual(ins.target, target)
            self.assertEqual(ins.dynamic, bool(operand & 128))
            self.assertIn("wraps", ins.note)
        for code in (0x9B, 0xBB):
            self.assertEqual(decode(bytes([code, 0x40]), 0, 0x6000).target, 0x1FC0)

    def test_absolute_index_and_branch_fields(self):
        for reg in range(4):
            for index in range(4):
                ins = decode(bytes([0x0C + reg, 0x92 | (index << 5), 0x34]), 0, 0x4000)
                suffix = ("", f",r{reg}+", f",r{reg}-", f",r{reg}")[index]
                self.assertEqual(ins.text, f"LODA,r{0 if index else reg} *$5234{suffix}")
                self.assertTrue(ins.dynamic)
        self.assertEqual(decode(bytes.fromhex("1f f2 34"), 0, 0x2000).text, "BCTA,un *$7234")
        for code, name in ((0x9F, "BXA"), (0xBF, "BSXA")):
            ins = decode(bytes([code, 0x72, 0x34]), 0, 0)
            self.assertEqual(ins.text, name + " $7234,r3")
            self.assertTrue(ins.dynamic)

    def test_all_truncated_instructions_advance_one_byte(self):
        for code, spec in enumerate(OPCODES):
            if spec is None:
                continue
            for length in range(1, spec.size):
                ins = decode(bytes([code, 0, 0])[:length], 0, 0)
                self.assertEqual(ins.size, 1)
                self.assertTrue(ins.text.startswith("DB "))

    def test_special_cases_and_invalid_input(self):
        self.assertEqual(decode(b"\xb2", 0, 0).text, "WRTC,r2")
        self.assertIn("indeterminate", decode(b"\x00", 0, 0).note)
        self.assertIn("2650B", decode(b"\x10", 0, 0).note)
        for data, offset, address in ((b"", 0, 0), (b"\x40", -1, 0), (b"\x40", 0, 0x8000)):
            with self.assertRaises(ValueError):
                decode(data, offset, address)


class RomTests(unittest.TestCase):
    def test_new_rom_has_selected_capacity_mapping_and_unsaved_state(self):
        for size, last_address in ((4096, 0x0FFF), (8192, 0x2FFF)):
            with self.subTest(size=size):
                rom = Rom.new(size)
                self.assertEqual(rom.data, b"\xc0" * size)
                self.assertTrue(all(ins.text == "NOP" and ins.size == 1
                                    for ins in rom.instructions(0, size)))
                self.assertEqual((rom.mapping, rom.origin, rom.path), ("arcadia", 0, None))
                self.assertEqual(rom.cpu_address(size - 1), last_address)
                self.assertTrue(rom.dirty)
                rom.edit(0, 0x40)
                rom.undo()
                self.assertTrue(rom.dirty)
                self.assertEqual(rom.data[0], 0xC0)

    def test_new_rom_accepts_only_the_two_supported_sizes(self):
        for size in (0, -1, 2048, 4097, 16384, 4096.0, "8192"):
            with self.subTest(size=size), self.assertRaises(ValueError):
                Rom.new(size)

    def test_new_rom_first_save_and_failure_preserve_document_state(self):
        with tempfile.TemporaryDirectory() as temp:
            for size in (4096, 8192):
                rom = Rom.new(size)
                target = Path(temp) / f"new-{size}.bin"
                target.write_bytes(b"keep")
                rom.edit(size - 1, 0x40)
                with self.assertRaises(FileExistsError):
                    rom.save_copy(target)
                self.assertEqual(target.read_bytes(), b"keep")
                self.assertIsNone(rom.path)
                self.assertTrue(rom.dirty)
                target = Path(temp) / f"saved-{size}.bin"
                rom.save_copy(target)
                self.assertEqual(rom.path, target)
                self.assertEqual(target.read_bytes(), b"\xc0" * (size - 1) + b"\x40")
                self.assertFalse(rom.dirty)
                rom.undo()
                self.assertTrue(rom.dirty)
                rom.undo(redo=True)
                self.assertFalse(rom.dirty)

    def test_arcadia_mapping_and_holes(self):
        rom = Rom(bytes(8192))
        for offset, address in ((0, 0), (0xFFF, 0xFFF), (0x1000, 0x2000), (0x1FFF, 0x2FFF)):
            self.assertEqual(rom.cpu_address(offset), address)
            self.assertEqual(rom.file_offset(address), offset)
        self.assertEqual(rom.jump_offset("1000"), 0x1000)
        self.assertEqual(rom.jump_offset("@2000"), 0x1000)
        self.assertEqual(rom.jump_offset("$0FFF"), 0xFFF)
        for address in (0x1000, 0x1800, 0x3000, 0x4000, -1):
            with self.assertRaises(ValueError):
                rom.file_offset(address)

    def test_bank_boundary_does_not_join_unrelated_cpu_bytes(self):
        data = bytearray(8192)
        data[0xFFF:0x1002] = bytes.fromhex("0c 12 34")
        rom = Rom(data)
        ins = rom.instruction(0xFFF)
        self.assertEqual(ins.text, "DB $0C")
        self.assertIn("boundary", ins.note)
        self.assertEqual(rom.instruction(0x1000).address, 0x2000)

    def test_linear_mapping_and_size_validation(self):
        rom = Rom(b"\x40\xc0", mapping="linear", origin=0x7FFE)
        self.assertEqual(rom.cpu_address(1), 0x7FFF)
        self.assertEqual(rom.file_offset(0x7FFE), 0)
        for args in ((bytes(8193),), (b"", None, "arcadia", 1),
                     (b"\x40\x40", None, "linear", 0x7FFF), (b"", None, "bad")):
            with self.assertRaises(ValueError):
                Rom(*args)

    def test_ascii_runs_include_eof_and_exclude_controls(self):
        rom = Rom(b"abc\x00HELLO\x7f\xffWORLD")
        self.assertEqual(rom.strings(), [(4, "HELLO"), (11, "WORLD")])
        self.assertEqual(ascii_text(b" A~\x00\x7f\xff"), " A~...")
        self.assertEqual(Rom().strings(), [])

    def test_search_wrap_overlap_and_validation(self):
        rom = Rom(b"ABABA\x00AB")
        self.assertEqual(rom.find(b"ABA", -1), 0)
        self.assertEqual(rom.find(b"ABA", 0), 2)
        self.assertEqual(rom.find(b"ABA", 2), 0)
        self.assertEqual(rom.find(b"ABA", 2, True), 0)
        self.assertEqual(rom.find(b"ABA", 0, True), 2)
        self.assertEqual(rom.find(b"missing", 0), -1)
        self.assertEqual(parse_search("41 42 00"), b"AB\x00")
        self.assertEqual(parse_search("text:A B "), b"A B ")
        for query in ("", "text:", "A", "XX", "text:日本"):
            with self.assertRaises(ValueError):
                parse_search(query)

    def test_edit_undo_redo_and_new_edit_discards_redo(self):
        rom = Rom(b"ABC")
        rom.edit(1, ord("D"))
        self.assertEqual(rom.data, b"ADC")
        self.assertTrue(rom.dirty)
        self.assertEqual(rom.undo(), 1)
        self.assertFalse(rom.dirty)
        self.assertEqual(rom.undo(True), 1)
        rom.undo()
        rom.edit(0, 0)
        self.assertIsNone(rom.undo(True))
        self.assertEqual(rom.original, b"ABC")

    def test_save_copy_is_exact_and_never_overwrites(self):
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "source.bin"
            target = Path(temp) / "copy.bin"
            source.write_bytes(b"ABC")
            rom = Rom.load(source)
            rom.edit(0, 0xFF)
            with self.assertRaises(FileExistsError):
                rom.save_copy(source)
            self.assertTrue(rom.dirty)
            rom.save_copy(target)
            self.assertEqual(source.read_bytes(), b"ABC")
            self.assertEqual(target.read_bytes(), b"\xffBC")
            self.assertFalse(rom.dirty)
            rom.undo()
            self.assertTrue(rom.dirty)
            with self.assertRaises(FileExistsError):
                rom.save_copy(target)

    def test_entire_arbitrary_image_is_losslessly_covered(self):
        data = bytes(range(256)) * 32
        listing = list(Rom(data).instructions(0, len(data)))
        self.assertEqual(b"".join(ins.raw for ins in listing), data)
        self.assertEqual(list(Rom().instructions(0, 10)), [])


if __name__ == "__main__":
    unittest.main()
