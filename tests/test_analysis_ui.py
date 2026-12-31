import importlib.util
from contextlib import redirect_stderr
import io
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

os.environ['SDL_VIDEODRIVER'] = 'dummy'
os.environ['SDL_AUDIODRIVER'] = 'dummy'

from arc2650_romtool.app import Viewer, main
from arc2650_romtool.core import Rom
from arc2650_romtool.analysis import Explorer
from tests.test_analysis import finish_static, finish_trace


@unittest.skipUnless(importlib.util.find_spec('pygame'), 'pygame is not installed')
class AnalysisUITests(unittest.TestCase):
    def setUp(self):
        import pygame
        self.pg = pygame
        self.addCleanup(pygame.quit)
        self.view = Viewer(pygame, Rom(bytes.fromhex('18 01 04 40 40') + b'HELLO'))

    def key(self, key):
        self.view.handle(self.pg.event.Event(self.pg.KEYDOWN, key=key, mod=0, unicode=''))

    def input(self, text):
        self.view.handle(self.pg.event.Event(self.pg.TEXTINPUT, text=text))

    def analyze(self):
        self.key(self.pg.K_F4)
        finish_static(self.view.analysis)
        self.view.start_trace()
        finish_trace(self.view.trace)
        self.view.draw()

    def test_mode_selection_overlapping_rows_navigation_and_report(self):
        self.analyze()
        view = self.view
        view.select(3)
        self.assertEqual(view.selected_instruction().text, 'HALT')
        view.select(2)
        view.draw()
        candidate = next((rect, ins) for rect, ins in view.disasm_rows if ins.offset == 2)
        view.click(candidate[0].center)
        self.key(self.pg.K_DOWN)
        self.assertEqual((view.selected, view.selected_instruction().text), (3, 'HALT'))
        # An explicit alternative interpretation remains available.
        view.select(3, choice=(2, b'\x04\x40'))
        self.assertEqual(view.selected_instruction().offset, 2)
        view.select(5)
        self.assertEqual(view.selected_instruction().text, 'DB $48')
        self.assertEqual(view.analysis.classification(5), 'UNKNOWN')
        self.key(self.pg.K_F7)
        self.assertEqual(view.modal['kind'], 'report')
        view.draw()
        self.key(self.pg.K_ESCAPE)
        self.key(self.pg.K_F4)
        self.assertEqual(view.analysis_mode, 'linear')
        view.draw()

    def test_entry_accepts_mirrors_and_keeps_duplicate_rows_selectable(self):
        view = self.view
        self.key(self.pg.K_F6)
        self.input('4000')
        self.key(self.pg.K_RETURN)
        finish_static(view.analysis)
        view.select(0)
        view.draw()
        rect, ins = next((rect, ins) for rect, ins in view.disasm_rows if ins.address == 0x4000)
        view.click(rect.center)
        self.assertEqual(view.selected_instruction().address, 0x4000)
        self.assertEqual(view.selected, 0)

    def test_executed_operand_owner_takes_precedence_over_unexecuted_static_entry(self):
        view = self.view
        view.replace_rom(Rom(bytes.fromhex('04 01 18 01 04 40 40')))
        self.analyze()
        view.select(5)
        self.assertEqual(view.selected_instruction().address, 4)
        view.select(5, choice=(5, b'\x40'))
        self.assertEqual(view.selected_instruction().address, 5)

    def test_edits_undo_and_document_replacement_invalidate_evidence(self):
        view = self.view
        self.analyze()
        old = view.analysis
        view.start_trace()
        trace = view.trace
        view.rom.edit(0, 0x40)
        view.draw()
        self.assertFalse(trace.active)
        self.assertIsNot(view.analysis, old)
        self.assertEqual(view.analysis.executed_bytes, set())
        self.assertEqual(view.analysis.history, [])
        self.assertIsNone(view.trace)
        edited = view.analysis
        view.rom.undo()
        view.draw()
        self.assertIsNot(view.analysis, edited)
        view.replace_rom(Rom(b'\x40'))
        view.draw()
        self.assertEqual(view.analysis.data, b'\x40')

    def test_live_controls_record_and_save_exact_inputs_without_viewer_shortcuts(self):
        view = self.view
        view.replace_rom(Rom(bytes.fromhex('0c 19 08 18 01 40 1b 78')))
        self.key(self.pg.K_F5)
        self.input('live')
        self.key(self.pg.K_RETURN)
        self.assertEqual(view.modal['kind'], 'live_trace')
        view.trace.advance(max_steps=5, seconds=1)
        self.key(self.pg.K_RETURN)  # Keypad ENTER must not close the trace.
        self.assertEqual(view.modal['kind'], 'live_trace')
        self.assertEqual(view.trace.machine.uvi.inputs[2] & 1, 1)
        self.key(self.pg.K_F2)  # Console START, not the editor toggle.
        self.assertEqual(view.trace.machine.uvi.inputs[8], 1)
        self.assertFalse(view.editing)
        view.advance_analysis()
        self.assertFalse(view.trace.active)
        view.draw()
        self.key(self.pg.K_ESCAPE)
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'inputs.json'
            view.action('Save inputs')
            self.input(str(path))
            self.key(self.pg.K_RETURN)
            self.assertTrue(path.exists())
            view.action('Trace')
            self.input('60 ' + str(path))
            self.key(self.pg.K_RETURN)
            finish_trace(view.trace)
            self.assertEqual(len(view.analysis.history), 2)
            self.assertEqual(view.trace.reason, 'HALT')

    def test_bad_trace_configuration_stays_in_dialog_and_linear_trace_is_rejected(self):
        view = self.view
        for value in ('-1', 'abc', '60 /missing/inputs.json'):
            self.key(self.pg.K_F5)
            self.input(value)
            self.key(self.pg.K_RETURN)
            self.assertTrue(view.modal['error'])
            self.key(self.pg.K_ESCAPE)
        view.replace_rom(Rom(b'\x40', mapping='linear', origin=0x2000))
        self.key(self.pg.K_F5)
        self.key(self.pg.K_RETURN)
        self.assertIn('Arcadia mapping', view.modal['error'])
        self.key(self.pg.K_ESCAPE)
        finish_static(view.analysis)
        view.draw()
        self.assertEqual(view.selected_instruction().address, 0x2000)

    def test_analysis_controls_fit_minimum_size_and_wrapped_bytes_select_correctly(self):
        view = self.view
        self.analyze()
        for width in (1360, 1480):
            view.handle(self.pg.event.Event(self.pg.VIDEORESIZE, w=width, h=664))
            view.draw()
            for rect, name in view.buttons:
                self.assertLessEqual(rect.right, width, name)
                if name in ('Report', 'Save inputs'):
                    self.assertTrue(view.code_panel.contains(rect), name)
        data = bytearray(8192)
        data[0], data[1], data[0x1FFF] = 0x42, 0x40, 0x04
        view.replace_rom(Rom(data, mapping='linear'))
        view.refresh()
        view.analysis.seed(0x1FFF)
        finish_static(view.analysis)
        view.select(0x1FFF)
        self.assertEqual(view.selected_instruction().offsets, (0x1FFF, 0))
        view.select(0, choice=(0x1FFF, b'\x04\x42'))
        self.assertEqual(view.selected_instruction().address, 0x1FFF)
        view.draw()

    def test_cli_analysis_validation(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'test.bin'
            path.write_bytes(b'\x40')
            for args in (['--input-scenario', 'missing'], ['--trace-frames', '0'], ['--entry', '0x8000']):
                with self.subTest(args=args), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                    main([str(path)] + args)

    def test_all_trace_dialog_explores_input_branches_and_displays_separate_evidence(self):
        view = self.view
        view.replace_rom(Rom(bytes.fromhex('0c 19 08 18 01 40 40')))
        self.key(self.pg.K_F5)
        self.input('all 60')
        self.key(self.pg.K_RETURN)
        self.assertIsInstance(view.trace, Explorer)
        self.assertIsNone(view.modal)
        finish_trace(view.trace)
        self.assertEqual(view.trace.input_domains['keypad', 8], set(range(256)))
        view.select(5)
        with patch.object(view, 'text', wraps=view.text) as text:
            view.draw()
            self.assertTrue(any('[X] HALT' in str(call.args[0]) for call in text.call_args_list))
        view.action('Save inputs')
        self.assertIn('multiple hypothetical paths', view.message)
        view.start_trace()
        finish_trace(view.trace)
        view.select(5)
        self.assertEqual(view.analysis.record_for(view.selected_instruction()).executions, 0)
        with patch.object(view, 'text', wraps=view.text) as text:
            view.draw()
            self.assertTrue(any('[X] HALT' in str(call.args[0]) for call in text.call_args_list))
        view.action('Report')
        self.assertTrue(any('Branch exploration run' in line for line in view.modal['lines']))
        view.draw()

    def test_exploration_is_cancelled_on_edit_and_ui_stays_responsive(self):
        view = self.view
        view.replace_rom(Rom(bytes.fromhex('0c 19 08 18 01 40 1b 78')))
        view.start_trace(exhaustive=True)
        view.advance_analysis()
        self.assertTrue(view.trace.active)
        view.draw()
        self.key(self.pg.K_F5)
        self.assertFalse(view.trace.active)
        self.assertIn('incomplete', view.trace.reason)
        view.start_trace(exhaustive=True)
        old = view.trace
        view.rom.edit(0, 0x40)
        view.draw()
        self.assertFalse(old.active)
        self.assertIsNone(view.trace)
        self.assertEqual(view.analysis.explored_bytes, set())

    def test_cli_exploration_defaults_to_60_frames_and_passes_state_limit(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'test.bin'
            path.write_bytes(b'\x40')
            with patch.object(Viewer, 'run'), patch.object(Viewer, 'start_trace') as start:
                self.assertEqual(main([str(path), '--explore-branches', '--max-explore-states', '123']), 0)
                self.assertEqual(start.call_args.args, (60, None))
                self.assertEqual(start.call_args.kwargs['exhaustive'], True)
                self.assertEqual(start.call_args.kwargs['max_states'], 123)


if __name__ == '__main__':
    unittest.main()
