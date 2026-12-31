import unittest

from arc2650_romtool.address_map import describe_address, describe_operand
from arc2650_romtool.core import Rom, decode


class AddressMapTests(unittest.TestCase):
    def test_rom_banks_and_provisional_aliases(self):
        for address, canonical, offset, tentative in (
            (0, 0, 0, False), (0xFFF, 0xFFF, 0xFFF, False),
            (0x2000, 0x2000, 0x1000, False), (0x2FFF, 0x2FFF, 0x1FFF, False),
            (0x4321, 0x0321, 0x0321, True), (0x6FFF, 0x0FFF, 0x0FFF, True),
        ):
            with self.subTest(address=hex(address)):
                info = describe_address(address)
                self.assertEqual((info.canonical, info.tentative, info.access), (canonical, tentative, "R"))
                self.assertIn(f"file ${offset:04X}", info.text)
                self.assertEqual("possible mirror" in info.text, tentative)

    def test_screen_and_ram_boundaries(self):
        for address, description in ((0x1800, "upper row 0, column 0"),
                                     (0x18CF, "upper row 12, column 15"),
                                     (0x1A00, "lower row 0, column 0"),
                                     (0x1ACF, "lower row 12, column 15")):
            self.assertEqual(describe_address(address).description, description)
        for address in (0x18D0, 0x18EF, 0x18F8, 0x18FB, 0x1AD0, 0x1AFF):
            self.assertEqual(describe_address(address).name, "User RAM")
            self.assertEqual(describe_address(address).access, "R/W")

    def test_controls_inputs_images_and_access(self):
        expected = {
            0x18F0: ("SPRITE0Y", "R/W"), 0x18F7: ("SPRITE3X", "R/W"),
            0x18FC: ("VSCROLL", "R/W"), 0x18FD: ("PITCH", "R/W"),
            0x18FE: ("VOLUME", "R/W"), 0x18FF: ("CHARLINE", "R"),
            0x1900: ("P1LEFTKEYS", "R"), 0x1903: ("P1PALLADIUM", "R"),
            0x1906: ("P2RIGHTKEYS", "R"), 0x1908: ("CONSOLE", "R"),
            0x1980: ("Sprite 0 image", "R/W"), 0x199F: ("Sprite 3 image", "R/W"),
            0x19A0: ("UDG0", "R/W"), 0x19BF: ("UDG3", "R/W"),
            0x19F8: ("GFXMODE", "W"), 0x19F9: ("BGCOLOUR", "W"),
            0x19FA: ("SPRITES23CTRL", "W"), 0x19FB: ("SPRITES01CTRL", "W"),
            0x19FC: ("BGCOLLIDE", "R, clears"), 0x19FD: ("SPRITECOLLIDE", "R, clears"),
            0x19FE: ("P2PADDLE", "R, once/VBlank"), 0x19FF: ("P1PADDLE", "R, once/VBlank"),
        }
        for address, pair in expected.items():
            with self.subTest(address=hex(address)):
                info = describe_address(address)
                self.assertEqual((info.name, info.access), pair)

    def test_nested_mirrors_and_unmapped_ranges(self):
        for address, canonical, name in (
            (0x10FC, 0x18FC, "VSCROLL"), (0x37F9, 0x19F9, "BGCOLOUR"),
            (0x51FF, 0x19FF, "P1PADDLE"), (0x7BFC, 0x19FC, "BGCOLLIDE"),
            (0x1978, 0x1908, "CONSOLE"), (0x7F14, 0x1904, "P2LEFTKEYS"),
        ):
            info = describe_address(address)
            self.assertEqual((info.canonical, info.name), (canonical, name))
            self.assertIn(f"mirror of ${canonical:04X}", info.text)
        for address in (0x1909, 0x190F, 0x1919, 0x197F, 0x19C0, 0x19F7, 0x7BC0):
            self.assertEqual(describe_address(address).name, "Unmapped")

    def test_operands_are_not_confused_with_immediates_or_ports(self):
        for raw in ("04 fc", "54 fc", "d4 fc", "74 fc", "c0", "40", "0c"):
            self.assertEqual(describe_operand(decode(bytes.fromhex(raw), 0, 0)), "")
        for raw, pc, name in (("cc 18 fc", 0, "VSCROLL"), ("0c 18 ff", 0, "CHARLINE"),
                              ("1f 20 00", 0, "ROM bank 1"), ("08 7f", 0x18FB, "VSCROLL")):
            self.assertIn(name, describe_operand(decode(bytes.fromhex(raw), 0, pc)))

    def test_dynamic_operands_label_pointer_or_index_base(self):
        for raw, prefix, indirect, indexed in (
            ("0c 98 fc", "Pointer at: ", True, False),
            ("cd 38 fc", "Index base: ", False, True),
            ("ce d8 fc", "Pointer before index: ", True, True),
            ("9f 18 fc", "Index base: ", False, True),
            ("bf 98 fc", "Pointer before index: ", True, True),
        ):
            ins = decode(bytes.fromhex(raw), 0, 0)
            self.assertEqual((ins.indirect, ins.indexed, ins.dynamic), (indirect, indexed, True))
            self.assertTrue(describe_operand(ins).startswith(prefix + "VSCROLL"))

    def test_annotations_follow_edits_and_linear_cpu_origin(self):
        rom = Rom(bytes.fromhex("08 00"), mapping="linear", origin=0x18FA)
        self.assertIn("VSCROLL", describe_operand(rom.instruction(0)))
        rom.edit(1, 1)
        self.assertIn("PITCH", describe_operand(rom.instruction(0)))
        rom.undo()
        self.assertIn("VSCROLL", describe_operand(rom.instruction(0)))
        for address in (-1, 0x8000):
            with self.assertRaises(ValueError):
                describe_address(address)


if __name__ == "__main__":
    unittest.main()
