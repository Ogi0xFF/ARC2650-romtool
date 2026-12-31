import json
from pathlib import Path
import tempfile
import unittest

from arc2650_romtool.analysis import Analysis, InputEvent, Scenario, Trace
from arc2650_romtool.core import Rom


def finish_static(analysis):
    while analysis.static_pending:
        analysis.advance_static(max_nodes=32768, seconds=1)


def finish_trace(trace):
    while trace.active:
        trace.advance(max_steps=10000, seconds=1)


class AnalysisTests(unittest.TestCase):
    def starts(self, analysis):
        return {address for address, raw in analysis.records}

    def test_jump_over_ascii_keeps_it_unknown_and_preserves_real_boundaries(self):
        data = bytes.fromhex('1f 00 10') + b'HELLO WORLD' + b'\0\0' + bytes.fromhex('04 41 40')
        rom, analysis = Rom(data), Analysis(Rom(data))
        finish_static(analysis)
        self.assertEqual(self.starts(analysis), {0, 16, 18})
        self.assertEqual(analysis.classification(3), 'UNKNOWN')
        self.assertEqual(analysis.classification(16), 'CANDIDATE')
        trace = Trace(analysis)
        finish_trace(trace)
        self.assertEqual(trace.reason, 'HALT')
        self.assertEqual(analysis.classification(16), 'EXECUTED')
        self.assertEqual(analysis.classification(3), 'UNKNOWN')
        self.assertIn((3, 'HELLO WORLD'), rom.strings())
        self.assertEqual(next(row for row in analysis.rows() if row.offset == 16).text, 'LODI,r0 $41')

    def test_printable_ascii_can_be_executed(self):
        rom = Rom(b'@ABC')  # $40 HALT is a printable ASCII byte.
        analysis = Analysis(rom)
        finish_trace(Trace(analysis))
        finish_static(analysis)
        self.assertEqual(rom.strings(), [(0, '@ABC')])
        self.assertEqual(analysis.classification(0), 'EXECUTED')
        self.assertEqual(analysis.classification(1), 'UNKNOWN')

    def test_conditional_branch_and_return_follow_only_valid_continuations(self):
        analysis = Analysis(Rom(bytes.fromhex('18 04 14 40 10 10 40')))
        finish_static(analysis)
        self.assertEqual(self.starts(analysis), {0, 2, 3, 6})
        self.assertNotIn(4, analysis.candidate_bytes)
        self.assertIn((0, 'branch', 6), analysis.edges)

    def test_call_marks_return_continuation_as_a_candidate(self):
        analysis = Analysis(Rom(bytes.fromhex('3f 00 06 40 10 10 17 10')))
        finish_static(analysis)
        self.assertEqual(self.starts(analysis), {0, 3, 6})
        self.assertIn((0, 'return continuation candidate', 3), analysis.edges)
        finish_trace(Trace(analysis))
        self.assertEqual(analysis.records[0, bytes.fromhex('3f 00 06')].successors, {6: 1})
        self.assertEqual(analysis.records[6, b'\x17'].successors, {3: 1})

    def test_invalid_opcode_stops_the_path_and_the_trace(self):
        analysis = Analysis(Rom(bytes.fromhex('10 04 42 40')))
        finish_static(analysis)
        trace = Trace(analysis)
        finish_trace(trace)
        self.assertEqual(self.starts(analysis), set())
        self.assertIn('Execution stopped at $0000', trace.reason)
        self.assertEqual(trace.steps, 0)
        self.assertEqual(analysis.executed_bytes, set())

    def test_indexed_branch_is_unresolved_until_observed(self):
        data = bytes.fromhex('07 10 9f 00 00') + bytes(11) + b'\x40'
        analysis = Analysis(Rom(data))
        finish_static(analysis)
        self.assertEqual(self.starts(analysis), {0, 2})
        self.assertIn(2, analysis.unresolved)
        finish_trace(Trace(analysis))
        finish_static(analysis)
        self.assertEqual(analysis.records[2, bytes.fromhex('9f 00 00')].successors, {16: 1})
        self.assertEqual(analysis.classification(16), 'EXECUTED')
        self.assertNotIn(5, analysis.candidate_bytes)

    def test_immutable_rom_pointer_is_resolved_without_decoding_pointer_as_code(self):
        data = bytes.fromhex('1f 80 08') + bytes(5) + bytes.fromhex('00 0c') + bytes(2) + b'\x40'
        analysis = Analysis(Rom(data))
        finish_static(analysis)
        self.assertEqual(self.starts(analysis), {0, 12})
        self.assertIn((0, 'pointer', 8), analysis.static_references)
        trace = Trace(analysis)
        finish_trace(trace)
        self.assertEqual(analysis.classification(8), 'DATA READ')
        self.assertEqual(analysis.classification(9), 'DATA READ')
        self.assertEqual(analysis.data_reads[0], 0)  # Opcode fetch is not data.
        self.assertEqual(analysis.data_reads[12], 0)

    def test_ram_pointer_is_resolved_by_execution_and_seeds_static_analysis(self):
        code = bytes.fromhex('04 00 cc 18 d0 04 20 cc 18 d1 1f 98 d0')
        analysis = Analysis(Rom(code + bytes(32 - len(code)) + b'\x40'))
        finish_static(analysis)
        self.assertIn(10, analysis.unresolved)
        self.assertNotIn(32, self.starts(analysis))
        finish_trace(Trace(analysis))
        finish_static(analysis)
        self.assertEqual(analysis.classification(32), 'EXECUTED')
        self.assertEqual(analysis.references[10, 'pointer', 0x18D0], 1)
        self.assertIn('observed execution entry', analysis.records[32, b'\x40'].reasons)

    def test_data_and_code_evidence_can_overlap(self):
        analysis = Analysis(Rom(bytes.fromhex('0c 00 06 1f 00 06 40')))
        finish_trace(Trace(analysis))
        self.assertEqual(analysis.classification(6), 'EXECUTED + DATA READ')

    def test_branch_into_an_operand_retains_both_instruction_interpretations(self):
        analysis = Analysis(Rom(bytes.fromhex('18 01 04 40 40')))
        finish_static(analysis)
        finish_trace(Trace(analysis))
        rows = analysis.rows()
        self.assertTrue(any(r.offset == 2 and r.offsets == (2, 3) for r in rows))
        self.assertTrue(any(r.offset == 3 and r.text == 'HALT' for r in rows))
        self.assertEqual(analysis.records[3, b'\x40'].executions, 1)
        self.assertEqual(analysis.records[2, b'\x04\x40'].executions, 0)

    def test_mirrors_keep_logical_relative_addresses_and_share_storage(self):
        analysis = Analysis(Rom(bytes.fromhex('1b 00 40')))
        analysis.seed(0x4000)
        finish_static(analysis)
        rows = [r for r in analysis.rows() if r.offset == 0]
        self.assertEqual({r.address for r in rows}, {0, 0x4000})
        self.assertEqual({r.target for r in rows}, {2, 0x4002})
        self.assertEqual(analysis.offset(0x6000), 0)
        self.assertIsNone(analysis.offset(0x3000))

    def test_page_wrapped_fetch_tracks_each_byte_not_a_contiguous_span(self):
        data = bytearray(8192)
        data[0], data[1], data[0x1FFF] = 0x42, 0x40, 0x04
        analysis = Analysis(Rom(data, mapping='linear'))
        analysis.seed(0x1FFF)
        finish_static(analysis)
        record = analysis.records[0x1FFF, b'\x04\x42']
        self.assertEqual(record.offsets, (0x1FFF, 0))
        self.assertEqual(record.display().text, 'LODI,r0 $42')
        with self.assertRaisesRegex(ValueError, 'Arcadia mapping'):
            Trace(analysis)

    def test_padding_is_not_added_to_file_evidence(self):
        analysis = Analysis(Rom(b'\x04'))
        trace = Trace(analysis, max_steps=1)
        finish_trace(trace)
        record = analysis.records[0, b'\x04\xff']
        self.assertEqual(record.offsets, (0, None))
        self.assertEqual(analysis.executed_bytes, {0})
        self.assertIn('padding', analysis.annotation(record.display()))
        self.assertEqual(trace.reason, 'Step budget reached')

    def test_ram_code_variants_are_kept_as_runtime_snapshots(self):
        analysis = Analysis(Rom(b'\x40'))
        trace = Trace(analysis, max_steps=4)
        trace.machine.write(0x1800, 4)
        trace.machine.write(0x1801, 1)
        trace.machine.cpu.pc = 0x1800
        trace.advance(max_steps=1, seconds=1)
        trace.machine.write(0x1801, 2)
        trace.machine.cpu.pc = 0x1800
        trace.advance(max_steps=1, seconds=1)
        trace.stop()
        variants = [r for r in analysis.records.values() if r.instruction.address == 0x1800]
        self.assertEqual({r.instruction.raw for r in variants}, {b'\x04\x01', b'\x04\x02'})
        self.assertEqual(analysis.executed_bytes, set())
        self.assertEqual(sum('$1800' in line for line in analysis.report()), 2)

    def test_interrupt_entry_is_not_recorded_as_a_fetched_instruction(self):
        analysis = Analysis(Rom(bytes.fromhex('40 40 10 37')))
        scenario = Scenario((InputEvent(1, interrupt=3),), 'step')
        trace = Trace(analysis, scenario=scenario)
        finish_trace(trace)
        self.assertEqual(analysis.interrupts, {(1, 3): 1})
        self.assertEqual(analysis.records[1, b'\x40'].executions, 1)
        self.assertEqual(analysis.records[3, b'\x37'].executions, 1)
        self.assertNotIn(2, analysis.executed_bytes)

    def test_repeated_runs_accumulate_observations_but_each_machine_resets(self):
        analysis = Analysis(Rom(bytes.fromhex('04 42 40')))
        for _ in range(2):
            trace = Trace(analysis)
            self.assertEqual(trace.machine.cpu.get_register(0), 0)
            finish_trace(trace)
        self.assertEqual(analysis.records[0, b'\x04\x42'].executions, 2)
        self.assertEqual(len(analysis.history), 2)
        self.assertEqual(analysis.records[0, b'\x04\x42'].runs, {0, 1})

    def test_compiled_sample_trace_records_both_rom_banks(self):
        import arc2650_pycompiler as compiler

        path = Path(compiler.__file__).resolve().parents[1] / 'examples' / 'double_klondike.py'
        result = compiler.compile_source(path.read_text(encoding='utf-8'), filename=str(path))
        rom = Rom(result.rom)
        analysis = Analysis(rom)
        trace = Trace(analysis, frames=60)
        finish_trace(trace)
        finish_static(analysis)
        self.assertEqual(trace.reason, 'Frame budget reached')
        executed = {record.offsets[0] for record in analysis.records.values()
                    if record.executions and record.offsets[0] is not None}
        self.assertIn(0, executed)
        self.assertTrue(any(offset >= 0x1000 for offset in executed))
        self.assertTrue(executed <= {row.offset for row in analysis.rows()})


class ScenarioTests(unittest.TestCase):
    def test_recorded_live_state_changes_replay_at_exact_steps(self):
        # Poll START: zero -> loop, nonzero -> HALT.
        rom = Rom(bytes.fromhex('0c 19 08 18 01 40 1b 78'))
        analysis = Analysis(rom)
        trace = Trace(analysis)
        trace.advance(max_steps=5, seconds=1)
        trace.machine.uvi.inputs[8] = 1
        finish_trace(trace)
        self.assertEqual(trace.reason, 'HALT')
        replay_analysis = Analysis(rom)
        replay = Trace(replay_analysis, scenario=analysis.last_inputs)
        finish_trace(replay)
        self.assertEqual((trace.steps, trace.machine.cpu.pc), (replay.steps, replay.machine.cpu.pc))
        self.assertEqual({k: r.executions for k, r in analysis.records.items()},
                         {k: r.executions for k, r in replay_analysis.records.items()})
        self.assertEqual(analysis.references, replay_analysis.references)
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'inputs.json'
            analysis.last_inputs.save(path)
            self.assertEqual(Scenario.load(path), analysis.last_inputs)
            before = path.read_bytes()
            with self.assertRaises(FileExistsError):
                analysis.last_inputs.save(path)
            self.assertEqual(path.read_bytes(), before)
            with self.assertRaisesRegex(ValueError, 'different ROM SHA256'):
                Trace(Analysis(Rom(b'\x40')), scenario=Scenario.load(path))

    def test_frame_events_drive_console_and_paddles(self):
        scenario = Scenario((InputEvent(1, inputs=(0,) * 8 + (1,), paddles=((0, 254), (112, 112))),))
        trace = Trace(Analysis(Rom(bytes.fromhex('0c 19 08 18 01 40 1b 78'))), frames=3, scenario=scenario)
        finish_trace(trace)
        self.assertEqual(trace.reason, 'HALT')
        self.assertEqual(trace.machine.uvi.frames, 1)
        self.assertEqual(trace.machine.uvi.paddles[0], [0, 254])

    def test_malformed_scenarios_are_rejected(self):
        bad = [[], {}, {'events': [1]}, {'clock': 'other', 'events': []},
               {'events': [{'frame': -1}]}, {'events': [{'frame': 1}, {'frame': 0}]},
               {'events': [{'frame': 0, 'inputs': [0]}]},
               {'events': [{'frame': 0, 'inputs': [256] * 9}]},
               {'events': [{'frame': 0, 'paddles': [[0, 1]]}]},
               {'events': [{'frame': 0, 'interrupt': True}]}]
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'inputs.json'
            for value in bad:
                with self.subTest(value=value):
                    path.write_text(json.dumps(value))
                    with self.assertRaises(ValueError):
                        Scenario.load(path)


if __name__ == '__main__':
    unittest.main()
