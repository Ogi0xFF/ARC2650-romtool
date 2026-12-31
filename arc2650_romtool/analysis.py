"""Bounded control-flow recovery and execution evidence for a ROM snapshot.

Static reachability is a candidate, never proof of execution. Missing evidence
is unknown, not data. Logical PCs and runtime byte variants remain separate.
"""
from __future__ import annotations

from collections import Counter, deque
from dataclasses import dataclass, field, replace
from hashlib import sha256
import heapq
import json
from pathlib import Path
import re
from time import perf_counter

from arc2650 import Arcadia, DecodeError, advance_pc, decode_memory
from arc2650.cpu import BRANCHES, CALLS, conditional_control_flow

from .core import Instruction, display_instruction


def _integer(value, low, high, label):
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{label} must be an integer in {low}..{high}")
    return value


@dataclass(frozen=True)
class InputEvent:
    """A state change before a frame or instruction/interrupt step."""
    time: int
    inputs: tuple[int, ...] | None = None
    paddles: tuple[tuple[int, int], ...] | None = None
    interrupt: int | None = None


@dataclass(frozen=True)
class Scenario:
    events: tuple[InputEvent, ...] = ()
    clock: str = "frame"
    rom_digest: str | None = None

    @classmethod
    def load(cls, path):
        with Path(path).expanduser().open(encoding="utf-8") as stream:
            document = json.load(stream)
        if not isinstance(document, dict) or not isinstance(document.get("events"), list):
            raise ValueError('Input file must contain an "events" array')
        clock = document.get("clock", "frame")
        if clock not in ("frame", "step"):
            raise ValueError('Input clock must be "frame" or "step"')
        digest = document.get("rom_sha256")
        if digest is not None and (not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)):
            raise ValueError("rom_sha256 must be a lowercase SHA256 hex digest")
        events, previous = [], -1
        for item in document["events"]:
            if not isinstance(item, dict):
                raise ValueError("Each input event must be an object")
            time = _integer(item.get(clock), 0, 10_000_000, clock)
            if time < previous:
                raise ValueError("Input events must be in chronological order")
            previous = time
            inputs, paddles = item.get("inputs"), item.get("paddles")
            if inputs is not None:
                if not isinstance(inputs, list) or len(inputs) != 9:
                    raise ValueError("inputs must contain nine keypad/panel bytes")
                inputs = tuple(_integer(v, 0, 255, "input byte") for v in inputs)
            if paddles is not None:
                if (not isinstance(paddles, list) or len(paddles) != 2 or
                        any(not isinstance(p, list) or len(p) != 2 for p in paddles)):
                    raise ValueError("paddles must contain two [x, y] pairs")
                paddles = tuple(tuple(_integer(v, 0, 255, "paddle") for v in p) for p in paddles)
            interrupt = item.get("interrupt")
            if interrupt is not None:
                interrupt = _integer(interrupt, 0, 255, "interrupt vector")
            events.append(InputEvent(time, inputs, paddles, interrupt))
        return cls(tuple(events), clock, digest)

    def save(self, path):
        events = []
        for event in self.events:
            item = {self.clock: event.time}
            for name in ("inputs", "paddles", "interrupt"):
                value = getattr(event, name)
                if value is not None:
                    item[name] = value
            events.append(item)
        path = Path(path).expanduser()
        document = {"clock": self.clock, "events": events}
        if self.rom_digest is not None:
            document["rom_sha256"] = self.rom_digest
        with path.open("x", encoding="utf-8") as stream:
            json.dump(document, stream, indent=2)
            stream.write("\n")
        return path


@dataclass
class Record:
    instruction: object
    offsets: tuple[int | None, ...]
    executions: int = 0
    reasons: set[str] = field(default_factory=set)
    successors: Counter = field(default_factory=Counter)
    runs: set[int] = field(default_factory=set)
    explorations: int = 0
    explored_successors: Counter = field(default_factory=Counter)
    explored_runs: set[int] = field(default_factory=set)

    @property
    def key(self):
        return self.instruction.address, self.instruction.raw

    def display(self):
        ins = self.instruction
        note = "CPU fetch wraps within page" if ins.address % 0x2000 + ins.size > 0x2000 else ""
        return display_instruction(ins, self.offsets[0], byte_offsets=self.offsets, note=note)


class Analysis:
    def __init__(self, rom):
        self.data = bytes(rom.data)
        self.mapping, self.origin, self.revision = rom.mapping, rom.origin, rom.revision
        self.digest = sha256(self.data).hexdigest()
        self.records = {}
        self.executed_bytes, self.candidate_bytes = set(), set()
        self.explored_bytes = set()
        self.data_reads = Counter()
        self.explored_data_reads = Counter()
        self.references = Counter()  # (source PC, read/pointer/write, logical target)
        self.explored_references = Counter()
        self.explored_interrupts = Counter()
        self.branch_choices = {}  # (logical PC, raw instruction) -> taken decisions
        self.static_references = set()
        self.unresolved, self.issues = {}, {}
        self.edges = set()  # (source PC, edge kind, destination)
        self.interrupts = Counter()
        self.history = []
        self.last_inputs = None
        self.generation = 0
        self._pending, self._queued, self._seen = deque(), set(), set()
        self.seed(0 if rom.mapping == "arcadia" else rom.origin, "entry")

    def offset(self, address):
        if not 0 <= address < 0x8000:
            return None
        offset = (Arcadia.rom_offset(address) if self.mapping == "arcadia"
                  else address - self.origin)
        return offset if offset is not None and 0 <= offset < len(self.data) else None

    def read_rom(self, address):
        offset = self.offset(address)
        if offset is None:
            raise ValueError(f"${address:04X} requires RAM/I/O or absent ROM bytes")
        return self.data[offset]

    def seed(self, address, reason="user entry"):
        _integer(address, 0, 0x7FFF, "entry address")
        if address not in self._seen and address not in self._queued:
            self._pending.append((address, reason))
            self._queued.add(address)

    @property
    def static_pending(self):
        return bool(self._pending)

    def _record(self, ins):
        key = ins.address, ins.raw
        if key not in self.records:
            offsets = tuple(self.offset(advance_pc(ins.address, i)) for i in range(ins.size))
            self.records[key] = Record(ins, offsets)
        return self.records[key]

    def advance_static(self, max_nodes=256, seconds=0.008):
        deadline, count = perf_counter() + seconds, 0
        while self._pending and count < max_nodes and perf_counter() < deadline:
            address, reason = self._pending.popleft()
            self._queued.remove(address)
            self._seen.add(address)
            count += 1
            try:
                ins = decode_memory(self.read_rom, address)
            except (DecodeError, ValueError) as error:
                self.issues[address] = str(error)
                continue
            record = self._record(ins)
            record.reasons.add(reason)
            self.candidate_bytes.update(o for o in record.offsets if o is not None)
            name, target = ins.mnemonic, ins.operand_address
            if name in BRANCHES:
                conditional = conditional_control_flow(ins)
                if ins.indirect:
                    self.static_references.add((address, "pointer", target))
                    self.static_references.add((address, "pointer", advance_pc(target, 1)))
                    try:
                        target = ((self.read_rom(target) << 8) |
                                  self.read_rom(advance_pc(target, 1))) & 0x7FFF
                    except ValueError:
                        target = None
                if ins.index_register is not None:
                    target = None
                if target is None:
                    self.unresolved[address] = "Branch target depends on RAM or register state"
                else:
                    kind = "call" if name in CALLS else "branch"
                    self.edges.add((address, kind, target))
                    self.seed(target, f"{kind} from ${address:04X}")
                if conditional or name in CALLS:
                    kind = "return continuation candidate" if name in CALLS else "fallthrough"
                    self.edges.add((address, kind, ins.next_address))
                    self.seed(ins.next_address, kind)
            elif name in ("RETC", "RETE"):
                if ins.condition != 3:
                    self.edges.add((address, "conditional return fallthrough", ins.next_address))
                    self.seed(ins.next_address, "conditional return fallthrough")
            elif name != "HALT":
                if target is not None:
                    if ins.indirect:
                        kind = "pointer"
                        self.static_references.add((address, kind, advance_pc(target, 1)))
                    elif ins.index_register is not None:
                        kind = "index base"
                    else:
                        kind = "write" if name in ("STRA", "STRR") else "read"
                    self.static_references.add((address, kind, target))
                self.edges.add((address, "fallthrough", ins.next_address))
                self.seed(ins.next_address, "fallthrough")
        if count:
            self.generation += 1
        return count

    def classification(self, offset):
        code = ("EXECUTED" if offset in self.executed_bytes else
                "EXPLORED" if offset in self.explored_bytes else
                "CANDIDATE" if offset in self.candidate_bytes else "UNKNOWN")
        if self.data_reads[offset]:
            return "DATA READ" if code == "UNKNOWN" else code + " + DATA READ"
        if self.explored_data_reads[offset]:
            return "EXPLORED DATA READ" if code == "UNKNOWN" else code + " + EXPLORED DATA READ"
        return code

    def rows(self):
        """File-order rows retain overlapping instructions and logical aliases."""
        rows, covered = [], set()
        for record in self.records.values():
            if record.offsets[0] is not None:
                rows.append(record.display())
                covered.update(o for o in record.offsets if o is not None)
        for offset, value in enumerate(self.data):
            if offset not in covered:
                address = (offset + (0x1000 if offset >= 0x1000 else 0)
                           if self.mapping == "arcadia" else self.origin + offset)
                note = self.issues.get(address, "No execution or static code evidence")
                rows.append(Instruction(offset, address, bytes([value]), f"DB ${value:02X}", note=note))
        rows.sort(key=lambda ins: (ins.offset,
                                  not bool(self.records.get((ins.address, ins.raw)) and
                                           self.records[ins.address, ins.raw].executions),
                                  not bool(self.records.get((ins.address, ins.raw)) and
                                           self.records[ins.address, ins.raw].explorations),
                                  ins.address, ins.raw))
        return rows

    def record_for(self, display):
        return self.records.get((display.address, display.raw))

    def annotation(self, display):
        record = self.record_for(display)
        if record is None:
            return self.classification(display.offset)
        parts = [f"EXECUTED x{record.executions}" if record.executions else
                 f"EXPLORED x{record.explorations} (forced/input choices)" if record.explorations else "CODE CANDIDATE"]
        if record.executions and record.explorations:
            parts.append(f"also EXPLORED x{record.explorations}")
        if any(self.data_reads[o] for o in record.offsets if o is not None):
            parts.append("also DATA READ")
        elif any(self.explored_data_reads[o] for o in record.offsets if o is not None):
            parts.append("also explored DATA READ")
        if display.address in self.unresolved:
            parts.append("unresolved branch")
        if any(o is None for o in record.offsets):
            parts.append("includes RAM/I/O or ROM padding")
        if display.address >= 0x4000 and self.mapping == "arcadia":
            parts.append("provisional ROM mirror")
        return "; ".join(parts)

    def report(self, selected=None):
        lines = [f"ROM SHA256: {self.digest}",
                 f"Executed ROM bytes: {len(self.executed_bytes)} / {len(self.data)}; unexecuted is not data.",
                 f"Explored ROM bytes: {len(self.explored_bytes)}; forced paths are candidates, not feasible-execution proof.",
                 f"Static pending: {len(self._pending)}; unresolved branches: {len(self.unresolved)}",
                 "Execution evidence applies to arc2650's model and recorded input conditions."]
        if selected is not None:
            record = self.record_for(selected)
            lines.append(f"Selected: ${selected.address:04X} {selected.text} / {self.annotation(selected)}")
            if record:
                if record.runs:
                    lines.append("  Executed in runs: " + ", ".join(str(i + 1) for i in sorted(record.runs)))
                lines.extend(f"  Observed successor ${target:04X}: {count} times"
                             for target, count in sorted(record.successors.items()))
                if record.explored_runs:
                    lines.append("  Explored in runs: " + ", ".join(str(i + 1) for i in sorted(record.explored_runs)))
                lines.extend(f"  Explored successor ${target:04X}: {count} times"
                             for target, count in sorted(record.explored_successors.items()))
                if record.key in self.branch_choices:
                    lines.append("  Explored branch choices: " +
                                 ", ".join("taken" if v else "not taken" for v in sorted(self.branch_choices[record.key])))
                lines.extend(f"  Static: {reason}" for reason in sorted(record.reasons))
            lines.extend(f"  {kind} ${target:04X}: {count} times"
                         for (source, kind, target), count in sorted(self.references.items())
                         if source == selected.address)
            lines.extend(f"  Static {kind} ${target:04X} (reference candidate)"
                         for source, kind, target in sorted(self.static_references)
                         if source == selected.address)
            lines.extend(f"  Explored {kind} ${target:04X}: {count} times (candidate)"
                         for (source, kind, target), count in sorted(self.explored_references.items())
                         if source == selected.address)
        lines.append("Runs (each starts from reset; evidence accumulates):")
        lines.extend(f"  Run {i + 1}: {item['frames']} frames / {item['steps']} steps: {item['reason']} "
                     f"({len(item['scenario'].events)} input changes)"
                     for i, item in enumerate(self.history))
        for i, item in enumerate(self.history):
            if "exploration" in item:
                lines.append(f"Branch exploration run {i + 1}:")
                lines.extend("  " + line for line in item["exploration"])
        lines.append("Unresolved branches:")
        lines.extend(f"  ${address:04X}: {reason}" for address, reason in sorted(self.unresolved.items()))
        lines.append("Static stopping points:")
        lines.extend(f"  ${address:04X}: {reason}" for address, reason in sorted(self.issues.items()))
        lines.append("Executed instructions starting outside the ROM file (runtime byte snapshots):")
        lines.extend(f"  ${r.instruction.address:04X} {r.instruction.raw.hex(' ').upper()}  "
                     f"{r.instruction} executed x{r.executions} / explored x{r.explorations}"
                     for r in sorted(self.records.values(), key=lambda r: r.key)
                     if (r.executions or r.explorations) and r.offsets[0] is None)
        lines.append("Interrupt entries:")
        lines.extend(f"  ${source:04X} -> ${target:04X}: {count} times"
                     for (source, target), count in sorted(self.interrupts.items()))
        lines.extend(f"  Explored ${source:04X} -> ${target:04X}: {count} times (candidate)"
                     for (source, target), count in sorted(self.explored_interrupts.items()))
        return lines


class Trace:
    """Run a private Arcadia machine incrementally; never execute editor data live."""
    def __init__(self, analysis, frames=60, *, max_steps=1_000_000, scenario=None, live=False):
        if analysis.mapping != "arcadia":
            raise ValueError("Execution requires Arcadia mapping; linear images support static analysis")
        if not analysis.data:
            raise ValueError("Open or create a ROM before tracing")
        _integer(frames, 1, 100_000, "frames")
        _integer(max_steps, 1, 10_000_000, "step budget")
        self.analysis, self.frames, self.max_steps = analysis, frames, max_steps
        self.scenario = scenario or Scenario()
        if self.scenario.rom_digest is not None and self.scenario.rom_digest != analysis.digest:
            raise ValueError("Recorded inputs belong to a different ROM SHA256; trace this ROM with its own inputs")
        self.run_id = len(analysis.history)
        self.live = live
        self.machine = Arcadia(analysis.data)
        self.machine.cpu.memory_access = self._access
        self.steps, self.event_index = 0, 0
        self.active, self.reason = True, "Running"
        self.accesses = []
        self.recorded = []
        self._input_state = None

    def _access(self, kind, address, value):
        if kind != "fetch":
            self.accesses.append((kind, address))

    def _inputs(self):
        machine = self.machine
        now = self.steps if self.scenario.clock == "step" else machine.uvi.frames
        while self.event_index < len(self.scenario.events):
            event = self.scenario.events[self.event_index]
            if event.time > now:
                break
            if event.inputs is not None:
                machine.uvi.inputs[:] = bytes(event.inputs)
            if event.paddles is not None:
                machine.uvi.paddles[:] = [list(p) for p in event.paddles]
            if event.interrupt is not None:
                machine.cpu.request_interrupt(event.interrupt)
                self.recorded.append(InputEvent(self.steps, interrupt=event.interrupt))
            self.event_index += 1
        state = (tuple(machine.uvi.inputs), tuple(tuple(p) for p in machine.uvi.paddles))
        if state != self._input_state:
            self.recorded.append(InputEvent(self.steps, *state))
            self._input_state = state

    def stop(self, reason="Stopped by user"):
        if not self.active:
            return
        self.active, self.reason = False, reason
        scenario = Scenario(tuple(self.recorded), "step", self.analysis.digest)
        self.analysis.history.append({"frames": self.machine.uvi.frames,
                                      "steps": self.steps, "reason": reason, "scenario": scenario})
        self.analysis.last_inputs = scenario
        self.analysis.generation += 1

    def advance(self, max_steps=1000, seconds=0.008):
        deadline, count = perf_counter() + seconds, 0
        frame_cap = self.machine.uvi.frames + 2 if self.live else self.frames
        result, machine = self.analysis, self.machine
        while (self.active and count < max_steps and perf_counter() < deadline and
               machine.uvi.frames < frame_cap):
            self._inputs()
            if machine.uvi.frames >= self.frames or self.steps >= self.max_steps:
                self.stop("Frame budget reached" if machine.uvi.frames >= self.frames else "Step budget reached")
                break
            source = machine.cpu.pc
            self.accesses.clear()
            try:
                ins = machine.step()
            except (DecodeError, ValueError) as error:
                self.stop(f"Execution stopped at ${source:04X}: {error}")
                break
            self.steps += 1
            count += 1
            for kind, address in self.accesses:
                result.references[source, kind, address] += 1
                offset = result.offset(address)
                if offset is not None and kind in ("read", "pointer"):
                    result.data_reads[offset] += 1
            if ins is not None:
                record = result._record(ins)
                record.executions += 1
                record.runs.add(self.run_id)
                record.successors[machine.cpu.pc] += 1
                result.executed_bytes.update(o for o in record.offsets if o is not None)
                # Observed entry points seed static recovery, including indirect targets.
                result.seed(ins.address, "observed execution entry")
            elif machine.cpu.last_clocks:
                result.interrupts[source, machine.cpu.pc] += 1
                result.seed(machine.cpu.pc, "observed interrupt entry")
            if machine.cpu.halted and not any(e.interrupt is not None for e in self.scenario.events[self.event_index:]):
                self.stop("HALT")
        if self.active and (machine.uvi.frames >= self.frames or self.steps >= self.max_steps):
            self.stop("Frame budget reached" if machine.uvi.frames >= self.frames else "Step budget reached")
        if count:
            result.generation += 1
        return count


_CPU_STATE = ('pc', 'psl', '_psu', 'sense', 'registers', 'return_stack',
              'halted', 'pending_interrupt', 'clocks', 'last_clocks')
_VIDEO_OUTPUT = frozenset(('_drawing', '_wide_drawing', 'framebuffer', 'wide_framebuffer',
                           '_solid_lines', '_wide_solid_lines', 'character_rom', 'sound_write'))


def _freeze(value):
    if isinstance(value, bytearray):
        return bytes(value)
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(item) for item in value)
    if value is None or isinstance(value, (bool, int, bytes)):
        return value
    raise ValueError(f"Unsupported exploration state: {type(value).__name__}")


@dataclass(frozen=True)
class _Snapshot:
    """All CPU-visible state; output-only pixel buffers are reusable scratch.

    UVI RAM, input latches, collisions, phase and latched display controls are
    preserved. The emulator's renderer does not read its output pixel buffers.
    Audio is disabled on the private exploration machine.
    """
    cpu: tuple
    uvi: tuple
    clocks: int
    steps: int
    event_index: int

    @classmethod
    def capture(cls, machine, steps, event_index):
        if machine.audio is not None:
            raise ValueError("Exploration snapshots require audio capture to be disabled")
        return cls(tuple(_freeze(getattr(machine.cpu, name)) for name in _CPU_STATE),
                   tuple((name, _freeze(value)) for name, value in sorted(machine.uvi.__dict__.items())
                         if name not in _VIDEO_OUTPUT), machine.elapsed_clocks, steps, event_index)

    def restore(self, machine):
        for name, value in zip(_CPU_STATE, self.cpu):
            if name == 'registers':
                value = bytearray(value)
            elif name == 'return_stack':
                value = list(value)
            setattr(machine.cpu, name, value)
        for name, value in self.uvi:
            if name in ('ram', 'inputs'):
                value = bytearray(value)
            elif name == 'paddles':
                value = [list(pair) for pair in value]
            elif name in ('_paddle_read', '_paddle_values'):
                value = list(value)
            setattr(machine.uvi, name, value)
        machine.elapsed_clocks = self.clocks


@dataclass(frozen=True)
class _Work:
    snapshot: _Snapshot
    inputs: tuple = ()  # Choices locked for this one instruction, not its successors.
    decision: bool | None = None


@dataclass
class _InputFamily:
    """Lazy input products: 256 choices share one immutable snapshot."""
    work: _Work
    key: tuple
    size: int
    next_value: int = 0

    def take(self):
        work = replace(self.work, inputs=self.work.inputs + ((self.key, self.next_value),))
        self.next_value += 1
        return work


class Explorer(Trace):
    """Fair, bounded exploration of unconstrained branch/input choices.

    Every conditional branch/call/return forks both decisions. Keypad/panel
    bytes, available paddle samples, unconnected CPU input ports and Sense are
    enumerated at reads, so computed targets can also see alternative values.
    This deliberately overapproximates feasibility; no result becomes EXECUTED.
    """
    exhaustive = True

    def __init__(self, analysis, frames=60, *, max_steps=1_000_000,
                 max_states=20_000, scenario=None):
        super().__init__(analysis, frames, max_steps=max_steps, scenario=scenario)
        _integer(max_states, 1, 1_000_000, "state budget")
        self.max_states = max_states
        self.states = self.merged = self.branch_forks = self.input_forks = 0
        self.path_steps = 0
        self.max_frame = 0
        self.terminals, self.cutoffs, self.errors = Counter(), Counter(), Counter()
        self.input_domains = {}
        self._seen = {}
        self._queue, self._sequence = [], 0
        self._enqueue(_Work(_Snapshot.capture(self.machine, 0, 0)))
        self._remaining = 0
        self.machine.cpu.memory_access = self._access
        self.machine.cpu.io_read = self._io_read
        self.machine.cpu.sense_input = self._sense
        self._choices, self._reads, self._decisions = {}, {}, []
        self._available_paddles = set()

    @property
    def pending_states(self):
        if not self.active:
            return self._remaining
        return sum(item.size - item.next_value if isinstance(item, _InputFamily) else 1
                   for depth, sequence, item in self._queue)

    def _enqueue(self, item):
        work = item.work if isinstance(item, _InputFamily) else item
        heapq.heappush(self._queue, (work.snapshot.steps, self._sequence, item))
        self._sequence += 1

    def _access(self, kind, address, value):
        if kind == 'fetch':
            return
        self.accesses.append((kind, address))
        if kind not in ('read', 'pointer') or not address & 0x1000:
            return
        canonical = Arcadia._uvi_address(address)
        if 0x1900 <= canonical < 0x1980 and (canonical & 15) < 9:
            self._reads.setdefault(('keypad', canonical & 15), (value, 256))
        elif canonical in (0x19FE, 0x19FF):
            player = 0x19FF - canonical
            if player in self._available_paddles:
                self._reads.setdefault(('paddle', player), (value, 255))

    def _io_read(self, space, port):
        key = ('io', space, port)
        value = self._choices.get(key, 255)
        self._reads.setdefault(key, (value, 256))
        return value

    def _sense(self):
        value = self._choices.get(('sense',), int(self.machine.uvi.sense))
        self._reads.setdefault(('sense',), (value, 2))
        return bool(value)

    def _decision(self, ins, natural):
        chosen = natural if self._work.decision is None else self._work.decision
        self._decisions.append((ins, bool(chosen), natural))
        return chosen

    def _inputs(self):
        now = self.path_steps if self.scenario.clock == 'step' else self.machine.uvi.frames
        while self.event_index < len(self.scenario.events):
            event = self.scenario.events[self.event_index]
            if event.time > now:
                break
            if event.inputs is not None:
                self.machine.uvi.inputs[:] = bytes(event.inputs)
            if event.paddles is not None:
                self.machine.uvi.paddles[:] = [list(p) for p in event.paddles]
            if event.interrupt is not None:
                self.machine.cpu.request_interrupt(event.interrupt)
            self.event_index += 1

    def _apply_choices(self):
        uvi = self.machine.uvi
        for key, value in self._choices.items():
            if key[0] == 'keypad':
                uvi.inputs[key[1]] = value
            elif key[0] == 'paddle':
                uvi._paddle_values[key[1]] = value
                axis = 0 if uvi._bg & 0x40 else 1
                uvi.paddles[key[1]][axis] = value

    def _visit(self, snapshot):
        # Cumulative clocks/output pixels cannot affect later CPU bus values.
        # Absolute progress still matters while scheduled input/IRQ events remain.
        future = self.event_index < len(self.scenario.events)
        uvi = tuple((name, value) for name, value in snapshot.uvi if name != 'frames')
        progress = (self.path_steps if self.scenario.clock == 'step' else self.machine.uvi.frames) if future else 0
        key = sha256(repr((snapshot.cpu[:-2], uvi, self.event_index, progress,
                           self._work.inputs, self._work.decision)).encode()).digest()
        cost = self.machine.uvi.frames, self.path_steps
        previous = self._seen.get(key, [])
        if any(frames <= cost[0] and steps <= cost[1] for frames, steps in previous):
            self.merged += 1
            return False
        if self.states >= self.max_states:
            self.cutoffs['state budget'] += 1
            self.stop('State budget reached; exploration incomplete')
            return False
        self._seen[key] = [(f, s) for f, s in previous if not (cost[0] <= f and cost[1] <= s)] + [cost]
        self.states += 1
        return True

    def summary(self):
        lines = [f"States {self.states}/{self.max_states}; steps {self.steps}/{self.max_steps}; pending {self.pending_states}",
                 f"Conditional forks {self.branch_forks}; input-read products {self.input_forks}; merged {self.merged}",
                 "All conditional decisions are unconstrained, including branches driven by inputs.",
                 "Input reads are enumerated per instruction; forced choices may be infeasible in a real program.",
                 "Bounds and configured IRQ events limit this model; frontier exhaustion is not a universal proof."]
        lines.extend(f"Input {key}: {len(values)} values explored" for key, values in sorted(self.input_domains.items()))
        lines.extend(f"Truncated paths: {name}: {count}" for name, count in sorted(self.cutoffs.items()))
        lines.extend(f"Terminated paths: {name}: {count}" for name, count in sorted(self.terminals.items()))
        lines.extend(f"Stopped at ${pc:04X}: {reason} ({count} paths)" for (pc, reason), count in sorted(self.errors.items()))
        return lines

    def stop(self, reason='Stopped by user; exploration incomplete'):
        if not self.active:
            return
        self._remaining = self.pending_states
        if self._remaining and 'incomplete' not in reason and 'truncated' not in reason:
            reason += '; exploration incomplete'
        self.active, self.reason = False, reason
        self.analysis.history.append({'frames': self.max_frame, 'steps': self.steps,
                                      'reason': reason, 'scenario': self.scenario,
                                      'exploration': self.summary()})
        # A branched exploration has no single ordinary input replay to save.
        self._queue.clear()
        self.analysis.generation += 1

    def advance(self, max_steps=1000, seconds=0.008):
        deadline, count = perf_counter() + seconds, 0
        result, machine = self.analysis, self.machine
        while self.active and self._queue and count < max_steps and perf_counter() < deadline:
            if self.steps >= self.max_steps:
                self.cutoffs['step budget'] += 1
                self.stop('Step budget reached; exploration incomplete')
                break
            depth, sequence, item = heapq.heappop(self._queue)
            if isinstance(item, _InputFamily):
                work = item.take()
                if item.next_value < item.size:
                    self._enqueue(item)
            else:
                work = item
            self._work = work
            work.snapshot.restore(machine)
            self.path_steps, self.event_index = work.snapshot.steps, work.snapshot.event_index
            self._inputs()
            self._choices = dict(work.inputs)
            self._apply_choices()
            pre = _Snapshot.capture(machine, self.path_steps, self.event_index)
            count += 1  # Includes merged/terminal jobs, to keep the UI responsive.
            if machine.uvi.frames >= self.frames:
                self.cutoffs['frame budget'] += 1
                continue
            if not self._visit(pre):
                continue
            source = machine.cpu.pc
            self.accesses.clear()
            self._reads, self._decisions = {}, []
            self._available_paddles = {p for p in range(2) if machine.uvi.sense and not machine.uvi._paddle_read[p]}
            try:
                ins = machine.step(branch_decision=self._decision)
            except (DecodeError, ValueError) as error:
                self.steps += 1
                self.errors[source, str(error)] += 1
                continue
            self.steps += 1
            self.max_frame = max(self.max_frame, machine.uvi.frames)
            # Lock every input read before expanding this instruction's successors.
            # This also handles two input bytes used as an indirect pointer.
            unlocked = next((key for key in self._reads if key not in self._choices), None)
            if unlocked is not None:
                self.input_forks += 1
                self._enqueue(_InputFamily(replace(work, snapshot=pre), unlocked, self._reads[unlocked][1]))
                continue
            for key, (value, size) in self._reads.items():
                self.input_domains.setdefault(key, set()).add(value)
            for kind, address in self.accesses:
                result.explored_references[source, kind, address] += 1
                offset = result.offset(address)
                if offset is not None and kind in ('read', 'pointer'):
                    result.explored_data_reads[offset] += 1
            if ins is not None:
                record = result._record(ins)
                record.explorations += 1
                record.explored_runs.add(self.run_id)
                record.explored_successors[machine.cpu.pc] += 1
                result.explored_bytes.update(o for o in record.offsets if o is not None)
                result.seed(ins.address, 'branch/input exploration candidate')
            elif machine.cpu.last_clocks:
                result.explored_interrupts[source, machine.cpu.pc] += 1
                result.seed(machine.cpu.pc, 'explored interrupt entry candidate')
            if self._decisions:
                branch, chosen, natural = self._decisions[0]
                result.branch_choices.setdefault((branch.address, branch.raw), set()).add(chosen)
                if work.decision is None:
                    self.branch_forks += 1
                    self._enqueue(replace(work, snapshot=pre, decision=not natural))
            future_irq = any(e.interrupt is not None for e in self.scenario.events[self.event_index:])
            if machine.cpu.halted and not future_irq:
                self.terminals['HALT'] += 1
            else:
                self._enqueue(_Work(_Snapshot.capture(machine, self.path_steps + 1, self.event_index)))
        if self.active and not self._queue:
            self.stop('Exploration frontier exhausted' if not self.cutoffs else 'Exploration finished with truncated paths')
        elif self.active and self.steps >= self.max_steps:
            self.cutoffs['step budget'] += 1
            self.stop('Step budget reached; exploration incomplete')
        if count:
            result.generation += 1
        return count
