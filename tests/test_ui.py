import importlib.util
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

os.environ["SDL_VIDEODRIVER"] = "dummy"
os.environ["SDL_AUDIODRIVER"] = "dummy"
from arc2650_romtool.core import Rom
from arc2650_romtool.app import ACCENT, SELECT, Viewer, main


@unittest.skipUnless(importlib.util.find_spec("pygame"), "pygame is not installed")
class UITests(unittest.TestCase):
    def setUp(self):
        import pygame
        self.pg = pygame
        self.addCleanup(pygame.quit)
        self.viewer = Viewer(pygame, Rom(bytes.fromhex("04 42 1f 00 00 40 c0") + b"\x00HELLO WORLD\x00" + bytes(range(256))))
        self.viewer.draw()

    def key(self, key, mod=0, text=""):
        self.viewer.handle(self.pg.event.Event(self.pg.KEYDOWN, key=key, mod=mod, unicode=text))

    def input(self, value):
        self.viewer.handle(self.pg.event.Event(self.pg.TEXTINPUT, text=value))

    def test_instruction_effect_tracks_selection_edits_and_resize(self):
        view = self.viewer
        view.replace_rom(Rom(bytes.fromhex("05 42 cd 18 fc")))
        for size in ((1360, 620), (1480, 820)):
            view.handle(self.pg.event.Event(self.pg.VIDEORESIZE, w=size[0], h=size[1]))
            view.select(1)  # Operand byte still describes the containing instruction.
            with patch.object(view, "wrapped", wraps=view.wrapped) as wrapped:
                view.draw()
                text, rect = wrapped.call_args.args[:2]
                self.assertIn("Load $42 (66) into r1", text)
                self.assertLessEqual(rect.bottom, view.strings_panel.top)
            view.select(4)
            with patch.object(view, "wrapped", wraps=view.wrapped) as wrapped:
                view.draw()
                self.assertIn("Store r1 into memory[$18FC]", wrapped.call_args.args[0])
        view.rom.edit(2, 0x0D)
        with patch.object(view, "wrapped", wraps=view.wrapped) as wrapped:
            view.draw()
            self.assertIn("Load memory[$18FC] into r1", wrapped.call_args.args[0])

    def test_sprite_tabs_drag_palette_io_and_layout(self):
        view = self.viewer
        view.replace_rom(Rom(bytes(range(256)) * 32))
        view.draw()
        tab = next(rect for rect, name in view.buttons if name == "Sprite tab")
        view.click(tab.center)
        for size in ((1360, 620), (1480, 820), (1600, 1000)):
            view.handle(self.pg.event.Event(self.pg.VIDEORESIZE, w=size[0], h=size[1]))
            view.draw()
            for rect, _, _ in view.sprite_cells:
                self.assertTrue(view.code_panel.contains(rect))
            for rect, name in view.buttons:
                if name.startswith("Sprite "):
                    self.assertTrue(view.code_panel.contains(rect), name)
        view.click(view.sprite_palette[5][0].center)
        self.assertEqual(view.sprite.color, 5)
        first = view.sprite_cells[0][0].center
        last = view.sprite_cells[-1][0].center
        view.handle(self.pg.event.Event(self.pg.MOUSEBUTTONDOWN, pos=first, button=1))
        view.handle(self.pg.event.Event(self.pg.MOUSEMOTION, pos=last))
        view.handle(self.pg.event.Event(self.pg.MOUSEBUTTONUP, pos=last, button=1))
        self.assertEqual(bytes(view.sprite.rows), b"\x80" + b"\0" * 6 + b"\1")
        view.handle(self.pg.event.Event(self.pg.MOUSEBUTTONDOWN, pos=first, button=1))
        view.handle(self.pg.event.Event(self.pg.MOUSEBUTTONUP, pos=first, button=1))
        self.assertEqual(view.sprite.rows[0], 0)
        view.action("Sprite Write ROM")
        self.input("@2000")
        self.key(self.pg.K_RETURN)
        self.assertEqual(view.rom.data[0x1000:0x1008], view.sprite.rows)
        self.key(self.pg.K_z, self.pg.KMOD_CTRL)
        self.assertEqual(view.rom.data[0x1000:0x1008], bytes(range(8)))
        self.key(self.pg.K_y, self.pg.KMOD_CTRL)
        self.assertEqual(view.rom.data[0x1000:0x1008], view.sprite.rows)
        before = bytes(view.rom.data)
        view.action("Sprite Write ROM")
        self.input("0FFC")
        self.key(self.pg.K_RETURN)
        self.assertTrue(view.modal["error"])
        self.assertEqual(bytes(view.rom.data), before)
        self.key(self.pg.K_ESCAPE)
        view.action("Sprite Bytes")
        self.input("18 3C 7E FF FF 7E 3C 18")
        self.key(self.pg.K_RETURN)
        self.assertEqual(view.sprite.rows[0], 0x18)
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "sprite.json"
            view.action("Sprite Save")
            self.input(str(target))
            self.key(self.pg.K_RETURN)
            self.assertFalse(view.sprite_dirty)
            view.action("Sprite Clear")
            view.action("Sprite Open")
            self.assertEqual(view.modal["kind"], "confirm")
            self.key(self.pg.K_RETURN)
            self.input(str(target))
            self.key(self.pg.K_RETURN)
            self.assertEqual((view.sprite.rows[0], view.sprite.color), (0x18, 5))
        view.action("Sprite Read ROM")
        self.input("0000")
        self.key(self.pg.K_RETURN)
        self.assertEqual(view.sprite.rows, bytes(range(8)))
        view.select(8191)
        view.draw()  # incomplete preview must remain safe
        view.action("Code tab")
        view.draw()
        self.assertTrue(view.disasm_rows)

    def test_sprite_stroke_keeps_initial_toggle_until_release(self):
        view = self.viewer
        view.action("Sprite tab")
        view.draw()
        first, second, third = [rect.center for rect, _, _ in view.sprite_cells[:3]]
        view.sprite.paint(1, 0, True)
        # Start on an empty pixel: moving over filled pixels must keep them on.
        view.handle(self.pg.event.Event(self.pg.MOUSEBUTTONDOWN, pos=first, button=1))
        for pos in (first, second, third, first):
            view.handle(self.pg.event.Event(self.pg.MOUSEMOTION, pos=pos))
        self.assertEqual(view.sprite.rows[0], 0xE0)
        view.handle(self.pg.event.Event(self.pg.MOUSEBUTTONUP, pos=first, button=1))
        self.assertIsNone(view.sprite_drag)
        # Start on a filled pixel: erase all touched pixels without toggling back.
        view.handle(self.pg.event.Event(self.pg.MOUSEBUTTONDOWN, pos=second, button=1))
        for pos in (second, first, third, third):
            view.handle(self.pg.event.Event(self.pg.MOUSEMOTION, pos=pos))
        self.assertEqual(view.sprite.rows[0], 0)
        view.handle(self.pg.event.Event(self.pg.MOUSEBUTTONUP, pos=third, button=1))
        view.handle(self.pg.event.Event(self.pg.MOUSEMOTION, pos=first))
        self.assertEqual(view.sprite.rows[0], 0)
        # Each new click picks its action again; right click has no edit action.
        for expected in (0x80, 0):
            view.handle(self.pg.event.Event(self.pg.MOUSEBUTTONDOWN, pos=first, button=1))
            view.handle(self.pg.event.Event(self.pg.MOUSEBUTTONUP, pos=first, button=1))
            self.assertEqual(view.sprite.rows[0], expected)
        view.handle(self.pg.event.Event(self.pg.MOUSEBUTTONDOWN, pos=first, button=3))
        self.assertEqual(view.sprite.rows[0], 0)

    def test_sprite_clipboard_bytes(self):
        view = self.viewer
        view.action("Sprite Bytes")
        with patch.object(self.pg.scrap, "get_init", return_value=True), \
             patch.object(self.pg.scrap, "put") as put, \
             patch.object(self.pg.scrap, "get", return_value=b"80 00 00 00 00 00 00 01\0"):
            self.key(self.pg.K_c, self.pg.KMOD_CTRL)
            self.assertEqual(put.call_args.args[1], b"00 00 00 00 00 00 00 00\0")
            self.key(self.pg.K_v, self.pg.KMOD_CTRL)
            self.key(self.pg.K_RETURN)
        self.assertEqual(view.sprite.rows, b"\x80" + b"\0" * 6 + b"\1")

    def test_unsaved_sprite_quit_guard(self):
        view = self.viewer
        view.sprite.paint(0, 0, True)
        view.request_quit()
        self.assertEqual(view.modal["kind"], "confirm")
        self.key(self.pg.K_ESCAPE)
        self.assertTrue(view.running)
        view.request_quit()
        self.key(self.pg.K_RETURN)
        self.assertFalse(view.running)

    def test_new_rom_capacity_picker_keyboard_mouse_and_document_reset(self):
        view = self.viewer
        for size in (4096, 8192):
            view.replace_rom(Rom(bytes(range(32)), mapping="linear", origin=0x6000))
            view.select(12)
            view.history = [1, 2]
            view.pattern = b"abc"
            view.match_start = 3
            view.focus = "ascii"
            view.draw()
            if size == 4096:
                button = next(rect for rect, name in view.buttons if name == "New")
                view.handle(self.pg.event.Event(self.pg.MOUSEBUTTONDOWN, button=1, pos=button.center))
                self.assertEqual(view.modal["kind"], "new")
                self.key(self.pg.K_TAB)
                self.assertEqual(view.modal["size"], 8192)
                self.key(self.pg.K_LEFT)
                self.key(self.pg.K_RETURN)
            else:
                self.key(self.pg.K_n, self.pg.KMOD_META)
                view.draw()
                for choice in (8192, "create"):
                    button = next(rect for rect, value in view.new_rom_buttons if value == choice)
                    view.handle(self.pg.event.Event(self.pg.MOUSEBUTTONDOWN, button=1, pos=button.center))
            self.assertIsNone(view.modal)
            self.assertEqual(view.rom.data, b"\xc0" * size)
            self.assertEqual((view.rom.mapping, view.rom.origin), ("arcadia", 0))
            self.assertEqual((view.selected, view.disasm_start, view.focus), (0, 0, "hex"))
            self.assertEqual((view.history, view.pattern, view.match_start), ([], b"", -1))
            self.assertTrue(view.editing)
            self.assertTrue(view.rom.dirty)
            self.assertIsNone(view.rom.path)
            view.draw()
            self.key(self.pg.K_END)
            self.assertEqual(view.selected, size - 1)
            view.draw()

    def test_new_rom_cancel_and_untouched_unsaved_guard(self):
        view = self.viewer
        old = view.rom
        view.rom.edit(0, 0x40)
        view.action("New")
        self.assertEqual(view.modal["kind"], "confirm")
        self.key(self.pg.K_ESCAPE)
        self.assertIs(view.rom, old)
        view.action("New")
        self.key(self.pg.K_RETURN)
        self.assertEqual(view.modal["kind"], "new")
        view.draw()
        cancel = next(rect for rect, choice in view.new_rom_buttons if choice == "cancel")
        view.handle(self.pg.event.Event(self.pg.MOUSEBUTTONDOWN, button=1, pos=cancel.center))
        self.assertIs(view.rom, old)
        self.assertTrue(view.rom.dirty)
        view.action("New")
        self.key(self.pg.K_RETURN)
        self.key(self.pg.K_RETURN)
        new_rom = view.rom
        self.assertIsNot(new_rom, old)
        for action in ("New", "Open", "quit"):
            view.request_quit() if action == "quit" else view.action(action)
            self.assertEqual(view.modal["kind"], "confirm")
            self.key(self.pg.K_ESCAPE)
            self.assertIs(view.rom, new_rom)
            self.assertTrue(view.running)

    def test_new_rom_edit_and_first_save_through_ui(self):
        view = self.viewer
        self.key(self.pg.K_n, self.pg.KMOD_CTRL)
        self.key(self.pg.K_2)
        self.key(self.pg.K_RETURN)
        self.key(self.pg.K_4, text="4")
        self.key(self.pg.K_0, text="0")
        self.assertEqual(view.rom.data[0], 0x40)
        with tempfile.TemporaryDirectory() as temp:
            existing = Path(temp) / "existing.bin"
            existing.write_bytes(b"preserve")
            target = Path(temp) / "created.bin"
            self.key(self.pg.K_s, self.pg.KMOD_CTRL)
            self.assertEqual(view.modal["value"], "untitled-8k.bin")
            self.input(str(existing))
            self.key(self.pg.K_RETURN)
            self.assertTrue(view.modal["error"])
            self.assertTrue(view.rom.dirty)
            self.assertIsNone(view.rom.path)
            self.assertEqual(existing.read_bytes(), b"preserve")
            self.key(self.pg.K_a, self.pg.KMOD_CTRL)
            self.input(str(target))
            self.key(self.pg.K_RETURN)
            self.assertIsNone(view.modal)
            self.assertEqual((view.rom.path, view.rom.dirty), (target, False))
            self.assertEqual(target.read_bytes(), b"\x40" + b"\xc0" * 8191)
            self.assertEqual(Rom.load(target).data, view.rom.data)
            view.draw()
            view.action("Save copy")
            self.assertEqual(view.modal["value"], str(Path(temp) / "created.edited.bin"))

    def test_hex_ascii_code_clicks_stay_synchronized(self):
        view = self.viewer
        hit = next(rect for rect, offset, focus in view.hits if offset == 4 and focus == "ascii")
        view.click(hit.center)
        self.assertEqual((view.selected, view.focus), (4, "ascii"))
        view.draw()
        self.assertEqual(view.disasm_rows[0][1].offset, 2)
        view.select(0)
        view.draw()
        rect, ins = view.disasm_rows[1]
        view.click(rect.center)
        self.assertEqual((view.selected, view.focus), (ins.offset, "code"))
        self.key(self.pg.K_DOWN)
        self.assertEqual(view.selected, ins.offset + ins.size)
        view.draw()
        view.click(view.string_rows[0][0].center)
        self.assertEqual(view.selected, 8)

    def test_edit_requires_toggle_and_complete_hex_pair(self):
        view = self.viewer
        self.key(self.pg.K_f, text="f")
        self.assertEqual(view.rom.data[0], 4)
        self.key(self.pg.K_F2)
        self.key(self.pg.K_a, text="a")
        self.assertEqual(view.rom.data[0], 4)
        self.key(self.pg.K_b, text="b")
        self.assertEqual(view.rom.data[0], 0xAB)
        self.assertEqual(view.selected, 1)
        self.key(self.pg.K_z, self.pg.KMOD_CTRL)
        self.assertEqual(view.rom.data[0], 4)
        self.key(self.pg.K_y, self.pg.KMOD_CTRL)
        self.assertEqual(view.rom.data[0], 0xAB)
        self.key(self.pg.K_TAB)
        self.input("Z")
        self.assertEqual(view.rom.data[0], ord("Z"))
        view.draw()

    def test_search_jump_follow_and_back(self):
        view = self.viewer
        view.action("Find")
        self.input("text:HELLO")
        self.key(self.pg.K_RETURN)
        self.assertEqual(view.selected, 8)
        self.assertIsNone(view.modal)
        view.action("Goto")
        self.input("2")
        self.key(self.pg.K_RETURN)
        self.key(self.pg.K_RETURN)
        self.assertEqual(view.selected, 0)
        self.key(self.pg.K_LEFT, self.pg.KMOD_ALT)
        self.assertEqual(view.selected, 2)

    def test_bad_modal_input_does_not_crash_or_replace_rom(self):
        view = self.viewer
        original = view.rom
        for action, value in (("Goto", "@1800"), ("Find", "ZX"), ("Open", "/no/such/rom.bin")):
            view.action(action)
            self.input(value)
            self.key(self.pg.K_RETURN)
            self.assertTrue(view.modal["error"])
            view.draw()
            self.key(self.pg.K_ESCAPE)
            self.assertIs(view.rom, original)

    def test_dirty_quit_and_open_require_discard_or_cancel(self):
        view = self.viewer
        view.rom.edit(0, 0x40)
        self.key(self.pg.K_ESCAPE)
        self.assertEqual(view.modal["kind"], "confirm")
        self.assertTrue(view.running)
        self.key(self.pg.K_ESCAPE)
        view.action("Open")
        self.assertEqual(view.modal["kind"], "confirm")
        self.key(self.pg.K_RETURN)
        self.assertEqual(view.modal["kind"], "open")
        self.key(self.pg.K_ESCAPE)
        view.handle(self.pg.event.Event(self.pg.QUIT))
        self.key(self.pg.K_RETURN)
        self.assertFalse(view.running)

    def test_save_dialog_and_dropfile_roundtrip(self):
        with tempfile.TemporaryDirectory() as temp:
            source, target = Path(temp) / "test.bin", Path(temp) / "copy.bin"
            source.write_bytes(bytes(range(64)))
            view = self.viewer
            view.handle(self.pg.event.Event(self.pg.DROPFILE, file=str(source)))
            self.assertEqual(view.rom.path, source)
            view.rom.edit(0, 0x42)
            view.action("Save copy")
            self.input(str(target))
            self.key(self.pg.K_RETURN)
            self.assertIsNone(view.modal)
            self.assertEqual(target.read_bytes()[0], 0x42)
            self.assertEqual(source.read_bytes()[0], 0)
            self.assertFalse(view.rom.dirty)

    def test_resize_end_empty_rom_and_help(self):
        view = self.viewer
        for size in ((1180, 620), (1600, 1000)):
            view.handle(self.pg.event.Event(self.pg.VIDEORESIZE, w=size[0], h=size[1]))
            self.key(self.pg.K_END)
            view.draw()
            self.assertTrue(any(offset == len(view.rom.data) - 1 for _, offset, _ in view.hits))
            for rect, _, _ in view.hits:
                self.assertTrue(view.hex_panel.contains(rect))
            self.assertLess(view.hex_panel.bottom + 34, view.strings_panel.top)
            self.assertLessEqual(view.buttons[-1][0].right, size[0])
            self.key(self.pg.K_F1)
            view.draw()
            self.key(self.pg.K_ESCAPE)
        view.rom = Rom()
        view.cache_revision = -1
        view.select(0)
        view.disasm_start = 0
        view.draw()
        self.key(self.pg.K_END)
        self.key(self.pg.K_RETURN)

    def test_real_event_loop_exits(self):
        self.pg.event.post(self.pg.event.Event(self.pg.QUIT))
        self.viewer.run()
        self.assertFalse(self.viewer.running)

    def test_address_column_and_selected_explanation_update_after_edit(self):
        view = self.viewer
        view.rom = Rom(bytes.fromhex("cc 18 fc cd 38 fc 04 fc"))
        view.cache_revision = -1
        with patch.object(view, "text", wraps=view.text) as text:
            view.draw()
            rendered = [call.args[0] for call in text.call_args_list]
            self.assertIn("ARCADIA ADDRESS", rendered)
            self.assertTrue(any(line.startswith("VSCROLL: ") for line in rendered))
            self.assertTrue(any(line.startswith("Index base: VSCROLL") for line in rendered))
            self.assertIn("ARCADIA $18FC  /  VSCROLL: vertical scroll [R/W]", rendered)
        view.rom.edit(2, 0xFD)
        with patch.object(view, "text", wraps=view.text) as text:
            view.draw()
            self.assertTrue(any(call.args[0].startswith("ARCADIA $18FD  /  PITCH")
                                for call in text.call_args_list))

    def test_sixteen_byte_dump_preserves_selection_and_navigation_on_resize(self):
        view = self.viewer
        view.rom = Rom(bytes(8192))
        view.cache_revision = -1
        view.select(0x1234)
        for size in ((1180, 620), (1600, 820), (1320, 820)):
            view.handle(self.pg.event.Event(self.pg.VIDEORESIZE, w=size[0], h=size[1]))
            view.draw()
            self.assertEqual(view.bytes_per_row, 16)
            self.assertGreaterEqual(view.screen.get_width(), view.MIN_SIZE[0])
            self.assertEqual(view.selected, 0x1234)
            self.assertTrue(any(offset == view.selected for _, offset, _ in view.hits))
            self.assertGreaterEqual(view.code_panel.right - view.annotation_x - 12, 28 * view.cw)
            self.key(self.pg.K_DOWN)
            self.assertEqual(view.selected, 0x1234 + 16)
            self.key(self.pg.K_UP)
            self.assertEqual(view.selected, 0x1234)

    def test_every_operand_byte_keeps_instruction_and_address_explanation(self):
        view = self.viewer
        view.rom = Rom(bytes.fromhex("cc 18 fc 0c 98 ff 04 40 1b 7e c0"))
        view.cache_revision = -1
        for start, size, text, target, annotation in (
            (0, 3, "STRA,r0 $18FC", 0x18FC, "VSCROLL"),
            (3, 3, "LODA,r0 *$18FF", 0x18FF, "Pointer at: CHARLINE"),
            (6, 2, "LODI,r0 $40", None, ""),
            (8, 2, "BCTR,un $0008", 8, "ROM bank 0"),
        ):
            for offset in range(start, start + size):
                with self.subTest(offset=offset):
                    view.select(offset)
                    with patch.object(view, "text", wraps=view.text) as draw_text:
                        view.draw()
                    ins = view.selected_instruction()
                    self.assertEqual((view.selected, ins.offset, ins.text, ins.target), (offset, start, text, target))
                    self.assertEqual(view.disasm_rows[0][1], ins)
                    rendered = [call.args[0] for call in draw_text.call_args_list]
                    self.assertTrue(any(f"INS ${start:04X}+{offset - start}: {text}" in line for line in rendered))
                    explanations = [line for line in rendered if line.startswith("ARCADIA $")]
                    if target is None:
                        self.assertEqual(explanations, [])
                    else:
                        self.assertIn(annotation, explanations[0])
                    # Both the byte range and the owning code row stay highlighted.
                    for rect, byte, focus in view.hits:
                        if focus == "hex" and start <= byte < start + size:
                            self.assertEqual(tuple(view.screen.get_at((rect.right - 3, rect.bottom - 3)))[:3], SELECT)
                    code_rect = view.disasm_rows[0][0]
                    self.assertEqual(tuple(view.screen.get_at((code_rect.right - 3, code_rect.bottom - 3)))[:3], SELECT)
                    code_annotation = [call for call in draw_text.call_args_list
                                       if call.args[1] == view.annotation_x and call.args[2] == view.code_y]
                    self.assertEqual(code_annotation[0].args[3], ACCENT)

    def test_goto_search_follow_and_back_from_branch_operand(self):
        view = self.viewer
        view.rom = Rom(bytes.fromhex("1f 00 06 c0 c0 c0 40"))
        view.cache_revision = -1
        view.action("Goto")
        self.input("2")
        self.key(self.pg.K_RETURN)
        self.assertEqual((view.selected, view.selected_instruction().offset), (2, 0))
        view.follow()
        self.assertEqual(view.selected, 6)
        view.action("Back")
        self.assertEqual((view.selected, view.selected_instruction().offset), (2, 0))
        view.action("Find")
        self.input("00 06")
        self.key(self.pg.K_RETURN)
        self.assertEqual((view.selected, view.selected_instruction().offset), (1, 0))
        view.follow()
        self.assertEqual(view.selected, 6)

    def test_hex_ascii_and_string_clicks_preserve_exact_byte_selection(self):
        view = self.viewer
        view.rom = Rom(bytes.fromhex("0c 41 42 43 44 00"))
        view.cache_revision = -1
        view.draw()
        for focus in ("hex", "ascii"):
            rect = next(rect for rect, offset, mode in view.hits if offset == 2 and mode == focus)
            view.click(rect.center)
            view.draw()
            self.assertEqual((view.selected, view.selected_instruction().offset), (2, 0))
        view.click(view.string_rows[0][0].center)
        self.assertEqual((view.selected, view.selected_instruction().offset), (1, 0))

    def test_code_navigation_uses_containing_instruction_boundaries(self):
        view = self.viewer
        view.rom = Rom(bytes.fromhex("04 ff cc 18 fc 04 40"))
        view.cache_revision = -1
        view.focus = "code"
        view.select(4)
        self.key(self.pg.K_DOWN)
        self.assertEqual(view.selected, 5)
        self.key(self.pg.K_UP)
        self.assertEqual(view.selected, 2)
        view.select(3)
        self.key(self.pg.K_UP)
        self.assertEqual(view.selected, 0)
        self.key(self.pg.K_UP)
        self.assertEqual(view.selected, 0)
        view.select(6)
        self.key(self.pg.K_DOWN)
        self.assertEqual(view.selected, 5)

    def test_operand_edit_and_undo_refresh_the_owning_instruction(self):
        view = self.viewer
        view.rom = Rom(bytes.fromhex("cc 18 fc"))
        view.cache_revision = -1
        view.select(2)
        self.key(self.pg.K_F2)
        self.key(self.pg.K_f, text="f")
        self.key(self.pg.K_d, text="d")
        self.assertEqual(view.rom.data, bytes.fromhex("cc 18 fd"))
        self.assertEqual((view.selected, view.selected_instruction().offset, view.selected_instruction().target), (2, 0, 0x18FD))
        self.key(self.pg.K_z, self.pg.KMOD_CTRL)
        self.assertEqual((view.selected, view.selected_instruction().target), (2, 0x18FC))
        self.key(self.pg.K_y, self.pg.KMOD_CTRL)
        self.assertEqual((view.selected, view.selected_instruction().target), (2, 0x18FD))

    def test_preceding_opcode_edit_rebuilds_boundaries_before_draw_or_follow(self):
        view = self.viewer
        view.rom = Rom(bytes.fromhex("c0 cc 18 fc c0"))
        view.cache_revision = -1
        view.select(3)
        self.assertEqual(view.selected_instruction().offset, 1)
        view.rom.edit(0, 0x04)
        # The old STRA now overlaps LODI's operand; $18 starts indirect BCTR.
        self.assertEqual((view.selected_instruction().offset, view.selected_instruction().target), (2, 0))
        view.follow()
        self.assertEqual(view.selected, 3)
        self.assertIn("requires CPU state", view.message)
        view.rom.undo()
        view.draw()
        self.assertEqual((view.selected_instruction().offset, view.selected_instruction().target), (1, 0x18FC))
        self.assertIn(view.disasm_start, view.boundaries)

    def test_row_bank_and_eof_boundaries(self):
        view = self.viewer
        view.rom = Rom(b"\xc0" * 15 + bytes.fromhex("cc 18 fc"))
        view.cache_revision = -1
        view.select(16)
        view.draw()
        self.assertEqual((view.selected_instruction().offset, view.selected_instruction().target), (15, 0x18FC))
        view.rom = Rom(b"\xc0" * 0xFFF + bytes.fromhex("0c 1f 18 fc 0c"))
        view.cache_revision = -1
        view.select(0xFFF)
        self.assertEqual(view.selected_instruction().text, "DB $0C")
        view.action("Goto")
        self.input("@2002")
        self.key(self.pg.K_RETURN)
        with patch.object(view, "text", wraps=view.text) as draw_text:
            view.draw()
        self.assertEqual((view.selected, view.selected_instruction().address, view.selected_instruction().target), (0x1002, 0x2000, 0x18FC))
        self.assertTrue(any("CPU $2002" in call.args[0] and "INS $2000+2" in call.args[0]
                            for call in draw_text.call_args_list))
        view.select(len(view.rom.data) - 1)
        self.assertEqual(view.selected_instruction().text, "DB $0C")


if __name__ == "__main__":
    unittest.main()
