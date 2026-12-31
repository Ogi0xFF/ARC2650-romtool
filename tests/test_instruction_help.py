import unittest

from arc2650_romtool.core import OPCODES, decode
from arc2650_romtool.instruction_help import describe_instruction


class InstructionHelpTests(unittest.TestCase):
    def explain(self, hex_bytes):
        return describe_instruction(decode(bytes.fromhex(hex_bytes), 0, 0))

    def test_every_opcode_and_addressing_variant_has_an_explanation(self):
        for code, spec in enumerate(OPCODES):
            for high in (0, 0x20, 0x40, 0x60, 0x80, 0xA0, 0xC0, 0xE0):
                with self.subTest(code=code, high=high):
                    text = describe_instruction(decode(bytes([code, high, 0xFC]), 0, 0))
                    self.assertTrue(text)
                    self.assertEqual(text.startswith("Data byte"), spec is None)

    def test_operand_direction_and_carry(self):
        self.assertIn("Load $42 (66) into r1", self.explain("05 42"))
        self.assertIn("Load r2 into r0", self.explain("02"))
        self.assertIn("Copy r0 into r2", self.explain("c2"))
        self.assertIn("Store r1 into memory[$18FC]", self.explain("cd 18 fc"))
        self.assertIn("also - (1-C)", self.explain("a5 01"))
        self.assertIn("signed", self.explain("e1"))

    def test_indirection_indexing_and_auto_update(self):
        text = self.explain("ce b8 fc")
        self.assertIn("Store r0 into memory[pointer16[$18FC] + r2]", text)
        self.assertIn("r2 increments before use", text)
        self.assertIn("r2 decrements before use", self.explain("0e 58 fc"))
        self.assertIn("Branch to $18FC + r3 unconditionally", self.explain("9f 18 fc"))

    def test_branch_conditions_calls_and_returns(self):
        self.assertIn("if CC is not equal / zero", self.explain("98 04"))
        self.assertIn("Call subroutine at $0006", self.explain("3b 04"))
        self.assertIn("Save next instruction address", self.explain("3b 04"))
        self.assertIn("after incrementing it", self.explain("da 04"))
        self.assertIn("after decrementing it", self.explain("fa 04"))
        self.assertIn("clear interrupt inhibit II", self.explain("37"))

    def test_ports_masks_and_invalid_bytes(self):
        self.assertIn("extended I/O port $42 into r1", self.explain("55 42"))
        self.assertIn("all selected bits are 1", self.explain("f5 80"))
        self.assertIn("Clear bits selected by mask $04 (4) in PSL", self.explain("75 04"))
        self.assertIn("hardware result is indeterminate", self.explain("00"))
        self.assertIn("2650B only", self.explain("10"))
        self.assertIn("incomplete instruction", self.explain("04"))
