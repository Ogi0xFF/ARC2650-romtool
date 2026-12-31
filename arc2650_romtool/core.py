"""Editable ROM data and display adapters for arc2650's 2650 decoder."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re

from arc2650.decoder import (
    OPCODES as CPU_OPCODES, Mode, advance_pc, decode as cpu_decode,
)


@dataclass(frozen=True)
class Opcode:
    name: str
    mode: str
    register: int | None = None
    condition: int | None = None

    @property
    def size(self):
        return {"immediate": 2, "relative": 2, "absolute": 3, "branch": 3}.get(self.mode, 1)


# Keep the viewer's presentation API, but share all instruction definitions.
OPCODES = tuple(
    None if spec is None else Opcode(
        spec.mnemonic, "branch" if spec.mode is Mode.BRANCH_ABSOLUTE else spec.mode.value,
        spec.register, spec.condition)
    for spec in CPU_OPCODES
)


def ascii_text(data):
    return "".join(chr(b) if 32 <= b <= 126 else "." for b in data)


@dataclass(frozen=True)
class Instruction:
    offset: int
    address: int
    raw: bytes
    text: str
    target: int | None = None
    dynamic: bool = False
    note: str = ""
    indirect: bool = False
    indexed: bool = False
    # Fetch order can wrap, involve ROM mirrors or include bytes outside the file.
    byte_offsets: tuple[int | None, ...] = ()

    @property
    def offsets(self):
        return self.byte_offsets or tuple(range(self.offset, self.offset + self.size))

    @property
    def size(self):
        return len(self.raw)


def decode(data, offset, address, end=None):
    """Decode contiguous file bytes, falling back to one DB byte on errors.

    end is an exclusive file boundary (for a cartridge bank, for example).
    Operand addresses are before indirection/indexing; dynamic marks these.
    """
    if not 0 <= address < 0x8000:
        raise ValueError("CPU address must be $0000..$7FFF")
    limit = min(len(data), len(data) if end is None else end)
    if not 0 <= offset < limit:
        raise ValueError("No byte at this file offset")
    code = data[offset]
    spec = OPCODES[code]
    if spec is None or offset + spec.size > limit:
        note = ("2650B only" if code in (0x10, 0x11) else "undefined opcode")
        if spec is not None:
            note = "incomplete instruction / ROM boundary"
        return Instruction(offset, address, bytes([code]), f"DB ${code:02X}", note=note)
    ins = cpu_decode(data, address, offset=offset)
    note = "hardware indeterminate ($00)" if ins.indeterminate else ""
    if address % 0x2000 + ins.size > 0x2000:
        note = "linear bytes; CPU fetch wraps within page"
    return display_instruction(ins, offset, note=note)


def display_instruction(ins, offset, *, byte_offsets=(), note=""):
    """Adapt a CPU instruction without reinterpreting its bytes or boundaries."""
    if ins.indeterminate and not note:
        note = "hardware indeterminate ($00); emulator compatibility behavior"
    indexed = ins.index_register is not None
    return Instruction(offset, ins.address, ins.raw, str(ins), ins.operand_address,
                       ins.indirect or indexed, note, ins.indirect, indexed, byte_offsets)


def parse_search(query):
    """Hex by default; text: is literal, case-sensitive printable ASCII."""
    if query.startswith("text:"):
        try:
            result = query[5:].encode("ascii")
        except UnicodeEncodeError:
            raise ValueError("ASCII search accepts ASCII characters only") from None
    else:
        try:
            result = bytes.fromhex(query)
        except ValueError:
            raise ValueError("Use hex pairs (04 FF), or text:HELLO") from None
    if not result:
        raise ValueError("Enter at least one byte")
    return result


class Rom:
    """An editable copy. Save only to a new file, preserving the input."""

    NEW_SIZES = (4096, 8192)

    def __init__(self, data=b"", path=None, mapping="arcadia", origin=0):
        if mapping not in ("arcadia", "linear"):
            raise ValueError("Unknown mapping")
        if not 0 <= origin <= 0x7FFF:
            raise ValueError("Origin must be $0000..$7FFF")
        if mapping == "arcadia" and origin:
            raise ValueError("--origin requires --mapping linear")
        limit = 8192 if mapping == "arcadia" else 0x8000 - origin
        if len(data) > limit:
            raise ValueError(f"Image exceeds {limit} bytes for {mapping} mapping. "
                             "Use --mapping linear for a flat image up to 32 KiB.")
        self.data = bytearray(data)
        self.original = bytes(data)
        self.saved = bytes(data)
        self.path = Path(path) if path is not None else None
        self.mapping, self.origin = mapping, origin
        self.undo_stack, self.redo_stack = [], []
        self.revision = 0

    @classmethod
    def new(cls, size):
        """Create an unsaved, NOP-filled Arcadia cartridge (4 or 8 KiB)."""
        if not isinstance(size, int) or size not in cls.NEW_SIZES:
            raise ValueError("New ROM size must be 4096 or 8192 bytes")
        rom = cls(b"\xc0" * size)  # Signetics 2650 NOP
        # Even an untouched blank cartridge must be saved before it is clean.
        rom.saved = None
        return rom

    @classmethod
    def load(cls, path, mapping="arcadia", origin=0):
        path = Path(path).expanduser()
        # Bounded read also rejects accidentally dropped large files cheaply.
        with path.open("rb") as stream:
            data = stream.read(0x8001)
        return cls(data, path, mapping, origin)

    @property
    def dirty(self):
        return self.data != self.saved

    def cpu_address(self, offset):
        if not 0 <= offset < len(self.data):
            raise ValueError("File offset is outside this ROM")
        return (offset + (0x1000 if offset >= 0x1000 else 0)
                if self.mapping == "arcadia" else self.origin + offset)

    def file_offset(self, address):
        if self.mapping == "arcadia":
            if 0 <= address < 0x1000:
                offset = address
            elif 0x2000 <= address < 0x3000:
                offset = address - 0x1000
            else:
                raise ValueError("CPU address is not in a canonical ROM bank")
        else:
            offset = address - self.origin
        if not 0 <= offset < len(self.data):
            raise ValueError("CPU address is outside this file")
        return offset

    def jump_offset(self, text):
        text = text.strip()
        cpu = text.startswith("@")
        value = text[1:] if cpu else text
        try:
            address = int(value.removeprefix("$"), 16)
        except ValueError:
            raise ValueError("Use hex file offset (1000), or CPU address (@2000)") from None
        if cpu:
            return self.file_offset(address)
        if not 0 <= address < len(self.data):
            raise ValueError("File offset is outside this ROM")
        return address

    def instruction(self, offset):
        end = len(self.data)
        if self.mapping == "arcadia" and offset < 0x1000:
            end = min(end, 0x1000)
        return decode(self.data, offset, self.cpu_address(offset), end)

    def instructions(self, offset, count):
        for _ in range(count):
            if offset >= len(self.data):
                break
            instruction = self.instruction(offset)
            yield instruction
            offset += instruction.size

    def strings(self, minimum=4):
        if minimum < 1:
            raise ValueError("Minimum string length must be positive")
        return [(m.start(), m.group().decode("ascii"))
                for m in re.finditer(rb"[\x20-\x7e]{" + str(minimum).encode() + rb",}", self.data)]

    def find(self, pattern, start, backwards=False):
        if not pattern:
            raise ValueError("Empty search")
        # Every possible start position is considered once, including overlaps.
        if backwards:
            found = self.data.rfind(pattern, 0, max(0, start) + len(pattern) - 1)
            return found if found >= 0 else self.data.rfind(pattern)
        found = self.data.find(pattern, start + 1)
        return found if found >= 0 else self.data.find(pattern)

    def edit(self, offset, value):
        if not 0 <= value <= 255:
            raise ValueError("Invalid byte edit")
        self.edit_bytes(offset, bytes([value]))

    def edit_bytes(self, offset, values):
        """Replace a bounded span as one undoable transaction."""
        values = bytes(values)
        if not values or offset < 0 or offset + len(values) > len(self.data):
            raise ValueError("Invalid byte edit")
        before = bytes(self.data[offset:offset + len(values)])
        if values != before:
            self.undo_stack.append((offset, before, values))
            self.redo_stack.clear()
            self.data[offset:offset + len(values)] = values
            self.revision += 1

    def undo(self, redo=False):
        source, dest = ((self.redo_stack, self.undo_stack) if redo else
                        (self.undo_stack, self.redo_stack))
        if not source:
            return None
        offset, before, after = source.pop()
        value = after if redo else before
        self.data[offset:offset + len(value)] = value
        dest.append((offset, before, after))
        self.revision += 1
        return offset

    def save_copy(self, path):
        path = Path(path).expanduser()
        with path.open("xb") as stream:
            stream.write(self.data)
        self.saved = bytes(self.data)
        if self.path is None:
            self.path = path
        return path
