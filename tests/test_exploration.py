import unittest

from arc2650 import Arcadia, CPU
from arc2650_romtool.analysis import Analysis, Explorer, InputEvent, Scenario, Trace, _Snapshot, _Work
from arc2650_romtool.core import Rom


def explore(data, **kwargs):
    result = Analysis(Rom(data))
    runner = Explorer(result, **kwargs)
    while runner.active:
        runner.advance(max_steps=10000, seconds=1)
    return result, runner


class ExplorationTests(unittest.TestCase):
    def test_forced_paths_are_separate_from_observed_execution(self):
        result, runner = explore(bytes.fromhex('04 01 18 01 04 40 40'))
        self.assertEqual(runner.reason, 'Exploration frontier exhausted')
        self.assertEqual(result.records[2, b'\x18\x01'].explored_successors, {4: 1, 5: 1})
        self.assertEqual(result.branch_choices[2, b'\x18\x01'], {False, True})
        self.assertEqual(result.executed_bytes, set())
        self.assertEqual(result.classification(5), 'EXPLORED')
        self.assertIsNone(result.last_inputs)
        trace = Trace(result)
        while trace.active:
            trace.advance(seconds=1)
        self.assertEqual(result.records[5, b'\x40'].executions, 0)
        self.assertEqual(result.records[6, b'\x40'].executions, 1)
        self.assertEqual(result.classification(6), 'EXECUTED')
        self.assertEqual(result.records[6, b'\x40'].explored_runs, {0})
        self.assertEqual(result.records[6, b'\x40'].runs, {1})

    def test_input_conditioned_branch_always_gets_both_decisions_and_all_bytes(self):
        result, runner = explore(bytes.fromhex('0c 19 08 18 01 40 40'), max_states=2000)
        self.assertEqual(runner.input_domains['keypad', 8], set(range(256)))
        self.assertEqual(result.branch_choices[3, b'\x18\x01'], {False, True})
        self.assertGreater(result.records[5, b'\x40'].explorations, 0)
        self.assertGreater(result.records[6, b'\x40'].explorations, 0)
        self.assertEqual(runner.cutoffs, {})

    def test_input_polling_loop_cannot_starve_unseen_input_values(self):
        result, runner = explore(bytes.fromhex('0c 19 08 18 01 40 1b 78'), max_steps=3000, max_states=3000)
        self.assertEqual(runner.input_domains['keypad', 8], set(range(256)))
        self.assertEqual(result.branch_choices[3, b'\x18\x01'], {False, True})
        self.assertGreater(result.records[5, b'\x40'].explorations, 0)
        self.assertIn('incomplete', runner.reason)

    def test_masked_input_condition_explores_both_decisions_for_every_value(self):
        # LODA panel; ANDI mask; BCTR eq; two HALTs. Each byte reaches both sides,
        # even when masking makes one decision impossible for that byte.
        result, runner = explore(bytes.fromhex('0c 19 08 44 01 18 01 40 40'), max_states=3000)
        self.assertEqual(runner.input_domains['keypad', 8], set(range(256)))
        self.assertEqual(result.records[5, b'\x18\x01'].explored_successors, {7: 256, 8: 256})
        self.assertEqual(result.branch_choices[5, b'\x18\x01'], {False, True})
        self.assertEqual(runner.cutoffs, {})

    def test_input_computed_branch_enumerates_all_256_destinations(self):
        data = bytearray(b'\x40' * 512)
        data[:6] = bytes.fromhex('0f 19 08 9f 01 00')  # r3=input, BXA $0100,r3
        result, runner = explore(data, max_states=2000)
        self.assertEqual(runner.reason, 'Exploration frontier exhausted')
        branch = result.records[3, bytes.fromhex('9f 01 00')]
        self.assertEqual(set(branch.explored_successors), set(range(0x100, 0x200)))
        self.assertTrue(set(range(0x100, 0x200)).issubset(result.explored_bytes))
        self.assertEqual(result.executed_bytes, set())

    def test_input_register_mirrors_are_recognized(self):
        result, runner = explore(bytes.fromhex('0c 19 38 40'), max_states=1000)
        self.assertEqual(runner.input_domains['keypad', 8], set(range(256)))
        self.assertEqual(runner.errors, {})

    def test_cpu_input_ports_and_sense_are_enumerated(self):
        _, ports = explore(bytes.fromhex('54 42 40'), max_states=1000)
        self.assertEqual(ports.input_domains['io', 'extended', 0x42], set(range(256)))
        _, sense = explore(bytes.fromhex('12 40'))
        self.assertEqual(sense.input_domains['sense',], {0, 1})

    def test_increment_decrement_happen_on_both_paths_without_changing_register_to_force_condition(self):
        for opcode, register in ((0xD8, 1), (0xF8, 255)):
            with self.subTest(opcode=opcode):
                runner = Explorer(Analysis(Rom(bytes((opcode, 1, 0x40, 0x40)))))
                runner.advance(max_steps=2, seconds=1)  # Natural and opposite decisions.
                children = [work for depth, order, work in runner._queue if isinstance(work, _Work)]
                self.assertEqual({work.snapshot.cpu[0] for work in children}, {2, 3})
                self.assertEqual({work.snapshot.cpu[4][0] for work in children}, {register})
                self.assertEqual({work.snapshot.cpu[1] for work in children}, {0x0A})
                runner.stop()

    def test_conditional_calls_and_returns_keep_real_stack_effects(self):
        result, _ = explore(bytes.fromhex('38 04 40 10 10 10 17 10'))
        self.assertEqual(result.records[0, b'\x38\x04'].explored_successors, {2: 1, 6: 1})
        self.assertEqual(result.records[6, b'\x17'].explored_successors, {2: 1})
        self.assertNotIn(7, result.explored_bytes)
        result, _ = explore(bytes.fromhex('3f 00 06 40 10 10 14 40'))
        self.assertEqual(result.records[6, b'\x14'].explored_successors, {3: 1, 7: 1})
        self.assertEqual(result.branch_choices[6, b'\x14'], {False, True})

    def test_same_pc_and_registers_with_different_ram_are_not_merged(self):
        data = bytearray(b'\x40' * 0x41)
        data[:2] = bytes.fromhex('18 0e')
        data[2:12] = bytes.fromhex('04 30 cc 18 d0 04 00 1f 00 20')
        data[0x10:0x1A] = bytes.fromhex('04 40 cc 18 d0 04 00 1f 00 20')
        data[0x20:0x26] = bytes.fromhex('0f 18 d0 9f 00 00')
        result, runner = explore(data)
        self.assertEqual(runner.reason, 'Exploration frontier exhausted')
        self.assertEqual(set(result.records[0x23, bytes.fromhex('9f 00 00')].explored_successors), {0x30, 0x40})

    def test_snapshot_restores_register_banks_ram_phase_and_consuming_io_latches(self):
        machine = Arcadia(b'\x40')
        machine.cpu.registers[:] = bytes(range(7))
        machine.cpu.return_stack[:] = list(range(8))
        machine.uvi.inputs[8] = 3
        machine.uvi.paddles[0] = [12, 34]
        machine.uvi.ram[0xD0] = 42
        machine.uvi.tick(57 * 242)
        machine.uvi.sprite_collision = 0xFE
        snapshot = _Snapshot.capture(machine, 123, 4)
        self.assertEqual(machine.read(0x19FD), 0xFE)
        self.assertNotEqual(machine.read(0x19FF), 0xFF)
        machine.cpu.registers[4] = 255
        machine.uvi.ram[0xD0] = 0
        machine.uvi.inputs[8] = 0
        machine.uvi.tick(123)
        snapshot.restore(machine)
        self.assertEqual(_Snapshot.capture(machine, 123, 4), snapshot)
        self.assertEqual(machine.read(0x19FD), 0xFE)
        self.assertNotEqual(machine.read(0x19FF), 0xFF)

    def test_state_step_and_frame_bounds_report_incomplete_exploration(self):
        for kwargs, text in (({'max_states': 1}, 'State budget'), ({'max_steps': 1}, 'Step budget')):
            with self.subTest(kwargs=kwargs):
                result, runner = explore(bytes.fromhex('04 01 40'), **kwargs)
                self.assertIn(text, runner.reason)
                self.assertIn('incomplete', runner.reason)
                self.assertTrue(runner.cutoffs)
                self.assertTrue(any('Truncated paths' in line for line in result.report()))
        _, runner = explore(bytes.fromhex('1b 7e'), frames=1, max_steps=5000)
        self.assertEqual(runner.reason, 'Exploration finished with truncated paths')
        self.assertGreater(runner.cutoffs['frame budget'], 0)

    def test_repeated_complete_hardware_state_is_merged_despite_absolute_clocks(self):
        _, runner = explore(bytes.fromhex('1b 7e'), frames=100, max_steps=10000)
        self.assertEqual(runner.reason, 'Exploration frontier exhausted')
        self.assertGreater(runner.merged, 0)
        self.assertEqual(runner.cutoffs, {})

    def test_scheduled_interrupts_are_path_local_and_not_observed_execution(self):
        scenario = Scenario((InputEvent(1, interrupt=3),), 'step')
        result, runner = explore(bytes.fromhex('c0 40 10 37'), scenario=scenario)
        self.assertEqual(result.explored_interrupts, {(1, 3): 1})
        self.assertEqual(result.interrupts, {})
        self.assertEqual(runner.reason, 'Exploration frontier exhausted')

    def test_invalid_path_does_not_stop_other_paths_and_padding_stays_outside_file(self):
        result, runner = explore(bytes.fromhex('18 01 40 10'))
        self.assertGreater(result.records[2, b'\x40'].explorations, 0)
        self.assertTrue(runner.errors)
        self.assertEqual(result.explored_bytes, {0, 1, 2})
        result, _ = explore(b'\x04', max_steps=1)
        self.assertEqual(result.explored_bytes, {0})

    def test_input_product_limits_do_not_claim_complete_enumeration(self):
        _, runner = explore(bytes.fromhex('0c 99 00 40'), max_states=1000, max_steps=2000)
        self.assertGreater(runner.input_forks, 1)
        self.assertIn('incomplete', runner.reason)
        self.assertGreater(runner.pending_states, 0)

    def test_all_available_paddle_samples_are_enumerated_without_leaking_consumption(self):
        analysis = Analysis(Rom(bytes.fromhex('0c 19 ff 40')))
        runner = Explorer(analysis, frames=2, max_states=1000)
        runner.machine.uvi.tick(57 * 242)
        runner._queue.clear()
        runner._enqueue(_Work(_Snapshot.capture(runner.machine, 0, 0)))
        while runner.active:
            runner.advance(10000, 1)
        self.assertEqual(runner.input_domains['paddle', 0], set(range(255)))
        self.assertEqual(runner.errors, {})


class BranchPolicyTests(unittest.TestCase):
    def test_policy_never_creates_fallthrough_for_unconditional_control_flow(self):
        for program in ('1f 00 10', '3f 00 10', '1b 0e', '9b 10'):
            with self.subTest(program=program):
                cpu = CPU()
                raw = bytes.fromhex(program)
                cpu.memory[:len(raw)] = raw
                calls = []
                cpu.step(branch_decision=lambda ins, natural: calls.append(natural) or False)
                self.assertEqual(cpu.pc, 0x10)
                self.assertEqual(calls, [])

    def test_policy_applies_to_conditional_rete_and_preserves_ii_stack_rules(self):
        for chosen in (False, True):
            cpu = CPU()
            cpu.memory[0] = 0x34  # RETE eq
            cpu.psl, cpu._psu = 0x40, 0x21  # CC=gt, II, SP=1
            cpu.return_stack[1] = 0x20
            cpu.step(branch_decision=lambda ins, natural: chosen)
            self.assertEqual(cpu.pc, 0x20 if chosen else 1)
            self.assertEqual(cpu._psu, 0 if chosen else 0x21)
            self.assertEqual(cpu.psl, 0x40)


if __name__ == '__main__':
    unittest.main()
