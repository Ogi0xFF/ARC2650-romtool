"""Pygame ROM editor with linear and execution-aware disassembly."""
from __future__ import annotations

import argparse
from bisect import bisect_right
from pathlib import Path
import sys

from arc2650.controls import KeyboardControls

from .address_map import describe_operand
from .analysis import Analysis, Explorer, Scenario, Trace
from .core import Rom, ascii_text, parse_search
from .instruction_help import describe_instruction
from .sprite import Sprite, PALETTE, COLOR_NAMES, parse_bytes, rom_span


BG = (14, 20, 30)
PANEL = (23, 32, 45)
LINE = (43, 57, 75)
TEXT = (219, 230, 243)
MUTED = (134, 154, 179)
ACCENT = (83, 220, 194)
SELECT = (38, 82, 100)
MATCH = (83, 70, 32)
CHANGED = (255, 193, 107)
EXPLORED = (186, 159, 242)


class Viewer:
    MIN_SIZE = (1360, 664)
    MARGIN = 12
    PANEL_PADDING = 10
    PANEL_GAP = 8

    def __init__(self, pg, rom=None, size=(1480, 820)):
        self.pg = pg
        pg.display.init()
        pg.font.init()
        self.screen = pg.display.set_mode((max(self.MIN_SIZE[0], size[0]),
                                           max(self.MIN_SIZE[1], size[1])), pg.RESIZABLE)
        pg.display.set_caption("ARC2650-ROMTool")
        self.font = pg.font.SysFont("menlo,dejavusansmono,consolas,monospace", 14)
        self.small = pg.font.Font(None, 21)
        self.title_font = pg.font.Font(None, 30)
        self.cw = max(self.font.size(c)[0] for c in "0123456789ABCDEFMW")
        self.row_h = max(22, self.font.get_linesize() + 4)
        self.rom = rom if rom is not None else Rom()
        self.selected = self.top_row = 0
        self.disasm_start = 0
        self.string_top = 0
        self.focus = "hex"
        self.editing = False
        self.nibble = ""
        self.pattern = b""
        self.match_start = -1
        self.history = []
        self.modal = None
        self.running = True
        self.message = "Choose New to create a ROM, or Open / drop a file." if self.rom.path is None else "ROM loaded."
        self.cache_revision = -1
        self.strings = []
        self.decoded = []
        self.boundaries = []
        self.analysis_mode = "linear"
        self.analysis = self.analysis_source = self.trace = None
        self.analysis_generation = -1
        self.row_owners = {}
        self.code_choice = None
        self.code_top_index = 0
        self.live_controls = None
        self.hits = []
        self.buttons = []
        self.disasm_rows = []
        self.string_rows = []
        self.new_rom_buttons = []
        self.right_tab = "code"
        self.sprite = Sprite()
        self.sprite_saved = (bytes(self.sprite.rows), self.sprite.color)
        self.sprite_drag = None
        self.sprite_cells = []
        self.sprite_palette = []
        self.layout()

    @property
    def sprite_dirty(self):
        return (bytes(self.sprite.rows), self.sprite.color) != self.sprite_saved

    def layout(self):
        pg = self.pg
        w, h = self.screen.get_size()
        # Keep the full 00..0F header at every supported window size.
        self.bytes_per_row = 16
        # Trim gaps, not glyphs: two hex digits plus a small pixel gutter.
        self.hex_step = 2 * self.cw + max(4, self.cw * 2 // 3)
        hex_width = ((10 + self.bytes_per_row) * self.cw + self.bytes_per_row * self.hex_step
                     + 2 * self.PANEL_PADDING + 14)
        self.hex_panel = pg.Rect(self.MARGIN, 118, hex_width, h - 404)
        code_left = self.hex_panel.right + self.PANEL_GAP
        self.code_panel = pg.Rect(code_left, 118, w - code_left - self.MARGIN, h - 404)
        self.strings_panel = pg.Rect(self.MARGIN, h - 192, w - 2 * self.MARGIN, 114)
        self.grid_y = self.hex_panel.y + 62
        self.hex_x = self.hex_panel.x + self.PANEL_PADDING + 10 * self.cw
        self.ascii_x = self.hex_x + self.bytes_per_row * self.hex_step + 6
        self.visible_rows = max(1, (self.hex_panel.bottom - self.grid_y - 10) // self.row_h)
        self.code_y = self.code_panel.y + 62
        self.instruction_x = self.code_panel.x + self.PANEL_PADDING + 19 * self.cw
        self.annotation_x = self.instruction_x + 21 * self.cw
        self.ensure_visible()

    def text(self, value, x, y, color=TEXT, font=None):
        self.screen.blit((font or self.font).render(str(value), True, color), (x, y))

    def clipped(self, value, rect, color=TEXT, font=None):
        old = self.screen.get_clip()
        self.screen.set_clip(rect)
        self.text(value, rect.x, rect.y, color, font)
        self.screen.set_clip(old)

    def fitted(self, value, rect, color=TEXT, font=None):
        font = font or self.font
        if font.size(value)[0] > rect.w:
            while value and font.size(value + "...")[0] > rect.w:
                value = value[:-1]
            value += "..."
        self.clipped(value, rect, color, font)

    def wrapped(self, value, rect, color=TEXT, font=None):
        """Wrap by measured glyph width; keep all drawing inside the detail area."""
        font = font or self.small
        words = value.split()
        lines = []
        line = ""
        for word in words:
            candidate = (line + " " + word).strip()
            if line and font.size(candidate)[0] > rect.w:
                lines.append(line)
                line = word
            else:
                line = candidate
        if line:
            lines.append(line)
        rows = max(1, rect.h // 20)
        for row in range(min(rows, len(lines))):
            value = " ".join(lines[row:]) if row == rows - 1 else lines[row]
            self.fitted(value, self.pg.Rect(rect.x, rect.y + row * 20, rect.w, 20), color, font)
        return min(rows, len(lines)) * 20

    def box(self, rect):
        self.pg.draw.rect(self.screen, PANEL, rect, border_radius=8)
        self.pg.draw.rect(self.screen, LINE, rect, 1, border_radius=8)

    def refresh(self):
        if self.analysis_mode == "execution":
            self.ensure_analysis()
        generation = self.analysis.generation if self.analysis_mode == "execution" else -1
        if self.cache_revision == self.rom.revision and self.analysis_generation == generation:
            return
        self.strings = self.rom.strings()
        self.decoded = (self.analysis.rows() if self.analysis_mode == "execution" else
                        list(self.rom.instructions(0, len(self.rom.data))))
        self.boundaries = [ins.offset for ins in self.decoded]
        self.row_owners = {}
        if self.analysis_mode == "execution":
            for index, ins in enumerate(self.decoded):
                for offset in ins.offsets:
                    if offset is not None:
                        self.row_owners.setdefault(offset, []).append(index)
        if self.match_start >= 0 and self.rom.data[self.match_start:self.match_start + len(self.pattern)] != self.pattern:
            self.match_start = -1
        self.cache_revision = self.rom.revision
        self.analysis_generation = generation
        self.string_top = min(self.string_top, max(0, len(self.strings) - 3))
        # An edit can change instruction lengths, including before the current
        # selection. Re-anchor the viewport to the rebuilt instruction table.
        if self.boundaries:
            if self.analysis_mode == "execution":
                current = self.selection_index()
                self.code_top_index = min(self.code_top_index, len(self.decoded) - 1)
                if not self.code_top_index <= current < self.code_top_index + self.visible_rows:
                    self.code_top_index = current
                self.disasm_start = self.decoded[self.code_top_index].offset
                return
            top = max(0, bisect_right(self.boundaries, self.disasm_start) - 1)
            current = max(0, bisect_right(self.boundaries, self.selected) - 1)
            if not top <= current < top + self.visible_rows:
                top = current
            self.disasm_start = self.boundaries[top]
        else:
            self.disasm_start = 0

    def selected_instruction(self):
        """Prefer an exact entry point; retain an explicitly selected overlap."""
        self.refresh()
        if not self.decoded:
            return None
        return self.decoded[self.selection_index()]

    def selection_index(self):
        if self.analysis_mode == "linear":
            return max(0, bisect_right(self.boundaries, self.selected) - 1)
        owners = self.row_owners.get(self.selected, [])
        for index in owners:
            ins = self.decoded[index]
            if self.code_choice == (ins.address, ins.raw):
                return index
        def priority(index):
            ins = self.decoded[index]
            record = self.analysis.record_for(ins)
            return (not bool(record and record.executions), not bool(record and record.explorations),
                    ins.offset != self.selected, ins.address)
        return min(owners, key=priority) if owners else 0

    def ensure_analysis(self):
        if self.analysis_source is self.rom and self.analysis.revision == self.rom.revision:
            return
        if self.trace and self.trace.active:
            self.trace.stop("ROM changed")
            self.message = "ROM changed: trace stopped and execution evidence cleared; static analysis rebuilt."
        self.trace, self.live_controls = None, None
        self.analysis = Analysis(self.rom)
        self.analysis_source = self.rom
        self.analysis_generation = -1
        self.code_choice = None

    def set_analysis_mode(self, mode):
        if mode == "linear" and self.trace and self.trace.active:
            self.trace.stop("Switched to linear mode")
        self.analysis_mode = mode
        self.cache_revision = -1
        self.code_choice = None
        self.code_top_index = 0
        self.refresh()
        self.select(self.selected)

    def start_trace(self, frames=60, scenario=None, *, live=False, max_steps=1_000_000,
                    exhaustive=False, max_states=20_000):
        if live and exhaustive:
            raise ValueError('Branch exploration uses isolated paths; live input recording requires an ordinary trace')
        self.set_analysis_mode("execution")
        if self.trace and self.trace.active:
            self.trace.stop("New run")
        self.trace = (Explorer(self.analysis, frames, scenario=scenario, max_steps=max_steps, max_states=max_states)
                      if exhaustive else Trace(self.analysis, frames, scenario=scenario, live=live, max_steps=max_steps))
        self.live_controls = KeyboardControls(self.pg, self.trace.machine.uvi) if live else None
        self.message = ("Exploring all branch/input choices from reset. X: explored candidate; F5: stop."
                        if exhaustive else "Trace running from reset. Previous execution evidence is retained.")
        if live:
            self.prompt("live_trace", "Live trace / record inputs")
            self.pg.key.stop_text_input()

    def advance_analysis(self):
        if self.analysis_mode != "execution":
            return
        self.ensure_analysis()
        self.analysis.advance_static()
        if self.trace and self.trace.active and (self.modal is None or self.modal["kind"] == "live_trace"):
            self.trace.advance()
            if self.trace.active:
                self.message = (f"Exploring: {self.trace.states:,}/{self.trace.max_states:,} states; "
                                f"{self.trace.steps:,} steps; {self.trace.pending_states:,} pending. F5: stop."
                                if isinstance(self.trace, Explorer) else
                                f"Tracing: {self.trace.machine.uvi.frames}/{self.trace.frames} frames, "
                                f"{self.trace.steps:,} steps. F5: stop.")
            else:
                self.message = (f"Trace: {self.trace.reason}. {self.trace.steps:,} steps; "
                                f"{len(self.analysis.executed_bytes):,} executed / {len(self.analysis.explored_bytes):,} explored ROM bytes. Report: details.")

    def code_start_index(self):
        return (self.code_top_index if self.analysis_mode == "execution" else
                max(0, bisect_right(self.boundaries, self.disasm_start) - 1))

    def ensure_visible(self):
        count = self.bytes_per_row
        last = max(0, (len(self.rom.data) + count - 1) // count - self.visible_rows)
        row = self.selected // count
        if row < self.top_row:
            self.top_row = row
        elif row >= self.top_row + self.visible_rows:
            self.top_row = row - self.visible_rows + 1
        self.top_row = max(0, min(self.top_row, last))

    def select(self, offset, remember=False, keep_code=False, choice=None):
        if not self.rom.data:
            return
        offset = max(0, min(offset, len(self.rom.data) - 1))
        if remember and offset != self.selected:
            self.history.append(self.selected)
        self.selected = offset
        self.code_choice = choice
        self.nibble = ""
        if not keep_code:
            self.disasm_start = self.selected_instruction().offset
            if self.analysis_mode == "execution":
                self.code_top_index = self.selection_index()
        self.ensure_visible()

    def prompt(self, kind, title, value="", hint=""):
        self.sprite_drag = None
        self.nibble = ""
        self.modal = {"kind": kind, "title": title, "value": value, "hint": hint,
                      "error": "", "select_all": True}
        if kind == "new":
            self.modal["size"] = Rom.NEW_SIZES[0]
            self.new_rom_buttons = []
            self.pg.key.stop_text_input()
        else:
            self.pg.key.start_text_input()

    def close_modal(self):
        self.modal = None
        self.pg.key.stop_text_input()
        if self.editing and self.focus == "ascii":
            self.pg.key.start_text_input()

    def guard(self, action):
        if self.rom.dirty:
            self.prompt("confirm", "Discard unsaved changes?", hint="Enter: discard and continue   Esc: cancel")
            self.modal["action"] = action
        else:
            action()

    def open_file(self, path):
        try:
            rom = Rom.load(path.strip().strip('"'), self.rom.mapping, self.rom.origin)
        except (OSError, ValueError) as error:
            self.message = f"Open failed: {error}"
            if self.modal:
                self.modal["error"] = str(error)
            return False
        self.replace_rom(rom)
        self.message = f"Loaded {rom.path.name} ({len(rom.data):,} bytes)."
        return True

    def replace_rom(self, rom, editing=False):
        """Reset document-specific UI state for both Open and New."""
        if self.trace and self.trace.active:
            self.trace.stop("ROM replaced")
        self.analysis = self.analysis_source = self.trace = self.live_controls = None
        self.rom = rom
        self.selected = self.top_row = self.string_top = self.disasm_start = 0
        self.history.clear()
        self.pattern, self.match_start = b"", -1
        self.cache_revision = -1
        self.editing = editing
        self.focus = "hex"
        self.nibble = ""
        self.pg.key.stop_text_input()
        self.pg.display.set_caption(f"ARC2650-ROMTool | {rom.path.name if rom.path else 'Untitled ROM'}")
        self.ensure_visible()

    def start_open(self):
        self.guard(lambda: self.prompt("open", "Open ROM", "", "Enter a path, or drop a file onto the window."))

    def action(self, name):
        if name == "Analysis mode":
            self.set_analysis_mode("execution" if self.analysis_mode == "linear" else "linear")
            self.message = ("Execution analysis: E=executed, X=explored, C=candidate, D=data read, ?=unknown. F5: trace."
                            if self.analysis_mode == "execution" else "Linear file-order disassembly.")
            return
        if name == "Trace":
            if self.trace and self.trace.active:
                self.trace.stop()
                self.message = "Trace stopped. Evidence retained; Report shows details."
            else:
                self.prompt("trace", "Trace from reset", "60",
                            '60 [input JSON] / live: record / all 60 [input JSON]: explore all branches and inputs.')
            return
        if name == "Entry":
            if not self.rom.data:
                self.message = "Open or create a ROM first."
                return
            self.prompt("entry", "Add static entry point", f"{self.rom.cpu_address(self.selected):04X}",
                        "Hex CPU address (including ROM mirrors). Static candidates are not execution proof.")
            return
        if name == "Report":
            if self.analysis_mode != "execution":
                self.set_analysis_mode("execution")
            self.refresh()
            self.prompt("report", "Execution analysis / report")
            self.modal["lines"] = self.analysis.report(self.selected_instruction())
            if isinstance(self.trace, Explorer) and self.trace.active:
                self.modal["lines"] += ['Active branch exploration:'] + self.trace.summary()
            self.modal["top"] = 0
            self.pg.key.stop_text_input()
            return
        if name == "Save inputs":
            if isinstance(self.trace, Explorer):
                self.message = "Branch exploration has multiple hypothetical paths. Use an ordinary/live trace to save a replay."
            elif self.analysis is None or not self.analysis.last_inputs:
                self.message = "Finish or stop a trace before saving its recorded input sequence."
            else:
                self.prompt("save_inputs", "Save last trace inputs", "trace-inputs.json",
                            "Records exact step timing, inputs, paddles and requested interrupts. New file only.")
            return
        if name in ("Code tab", "Sprite tab"):
            self.right_tab = "sprite" if name == "Sprite tab" else "code"
            self.sprite_drag = None
            return
        if name.startswith("Sprite "):
            self.sprite_action(name)
            return
        if name == "New":
            self.guard(lambda: self.prompt("new", "New Arcadia ROM"))
        elif name == "Open":
            self.start_open()
        elif name == "Goto":
            self.prompt("goto", "Go to address", f"{self.selected:04X}",
                        "Hex file offset: 1000    CPU address: @2000")
        elif name == "Find":
            self.prompt("find", "Find bytes / ASCII", "", "Hex: 04 FF 40    ASCII: text:HELLO    F3: next    Shift+F3: previous")
        elif name == "Next":
            self.find_next()
        elif name == "Edit":
            self.editing = not self.editing
            self.nibble = ""
            self.message = "EDIT: type two hex digits, or click ASCII to type a character." if self.editing else "Read-only navigation."
            if self.editing and self.focus == "ascii":
                self.pg.key.start_text_input()
            else:
                self.pg.key.stop_text_input()
        elif name == "Save copy":
            if self.rom.path is None and not self.rom.data:
                self.message = "Create or open a ROM first."
                return
            path = self.rom.path
            suggested = (path.with_name(path.stem + ".edited" + path.suffix) if path else
                         Path(f"untitled-{len(self.rom.data) // 1024}k.bin"))
            self.prompt("save", "Save modified copy" if path else "Save new ROM", str(suggested),
                        "Choose a new filename. Existing files are never overwritten.")
        elif name == "Follow":
            self.follow()
        elif name == "Back":
            if self.history:
                self.select(self.history.pop())
        elif name == "Help":
            self.prompt("help", "ROM viewer controls")

    def submit(self):
        modal = self.modal
        kind, value = modal["kind"], modal["value"]
        try:
            if kind == "confirm":
                action = modal["action"]
                self.close_modal()
                action()
                return
            if kind == "open":
                if not self.open_file(value):
                    return
            elif kind == "new":
                self.replace_rom(Rom.new(modal["size"]), editing=True)
                self.message = (f"New {len(self.rom.data) // 1024} KiB ROM, filled with NOP ($C0). "
                                "Edit bytes, then Ctrl/Cmd+S to save.")
            elif kind == "goto":
                self.select(self.rom.jump_offset(value), remember=True)
            elif kind == "entry":
                address = int(value.strip().removeprefix("@").removeprefix("$"), 16)
                self.set_analysis_mode("execution")
                self.analysis.seed(address)
                self.message = f"Added static entry ${address:04X}."
            elif kind == "trace":
                if value.strip().lower() == "live":
                    self.start_trace(3600, live=True, max_steps=10_000_000)
                    return
                parts = value.strip().split(maxsplit=1)
                exhaustive = bool(parts and parts[0].lower() == 'all')
                if exhaustive:
                    parts = parts[1].split(maxsplit=1) if len(parts) > 1 else []
                frames = int(parts[0]) if parts else 60
                scenario = Scenario.load(parts[1].strip().strip('"')) if len(parts) > 1 else None
                self.start_trace(frames, scenario, exhaustive=exhaustive)
            elif kind == "save_inputs":
                path = self.analysis.last_inputs.save(value)
                self.message = f"Saved input replay to {path}."
            elif kind == "find":
                self.pattern = parse_search(value)
                self.find_next(start=self.selected - 1)
            elif kind.startswith("sprite_"):
                if kind == "sprite_open":
                    sprite = Sprite.load(value.strip().strip('"'))
                    self.sprite = sprite
                    self.sprite_saved = (bytes(sprite.rows), sprite.color)
                    self.message = "Sprite loaded. Raw .bin colour is white; JSON preserves colour."
                elif kind == "sprite_save":
                    path = self.sprite.save(value)
                    self.sprite_saved = (bytes(self.sprite.rows), self.sprite.color)
                    self.message = f"Saved sprite to {path}."
                elif kind == "sprite_bytes":
                    self.sprite = Sprite(parse_bytes(value), self.sprite.color)
                    self.message = "Imported 8 sprite row bytes."
                elif kind in ("sprite_read", "sprite_write"):
                    offset = self.rom.jump_offset(value)
                    raw = rom_span(self.rom, offset)
                    if kind == "sprite_read":
                        self.sprite = Sprite(raw, self.sprite.color)
                        self.message = f"Loaded sprite from file ${offset:04X}."
                    else:
                        self.rom.edit_bytes(offset, self.sprite.rows)
                        self.message = f"Wrote 8 sprite bytes at file ${offset:04X}. Ctrl/Cmd+Z: undo."
                    self.select(offset)
            elif kind == "save":
                had_path = self.rom.path is not None
                path = self.rom.save_copy(value)
                self.message = f"Saved {path}." + (" Input ROM preserved." if had_path else "")
                if not had_path:
                    self.pg.display.set_caption(f"ARC2650-ROMTool | {path.name}")
        except (OSError, ValueError) as error:
            modal["error"] = str(error)
            return
        self.close_modal()

    def find_next(self, backwards=False, start=None):
        if not self.pattern:
            self.action("Find")
            return
        found = self.rom.find(self.pattern, self.selected if start is None else start, backwards)
        self.match_start = found
        if found < 0:
            self.message = "No matching bytes."
        else:
            self.select(found, remember=True)
            self.message = f"Match at file ${found:04X}. Search wraps at the end of the ROM."

    def follow(self):
        if not self.rom.data:
            return
        ins = self.selected_instruction()
        if ins.target is None:
            self.message = "This instruction has no address operand."
        elif ins.dynamic:
            record = self.analysis.record_for(ins) if self.analysis_mode == "execution" else None
            if record and (record.executions or record.explorations):
                from arc2650.cpu import BRANCHES
                references = self.analysis.references if record.executions else self.analysis.explored_references
                successors = record.successors if record.executions else record.explored_successors
                targets = (set(successors) if record.instruction.mnemonic in BRANCHES else
                           {address for source, kind, address in references
                            if source == ins.address and kind in ("read", "write")})
                if len(targets) == 1:
                    target = next(iter(targets))
                    offset = self.analysis.offset(target)
                    if offset is not None:
                        self.select(offset, remember=True)
                        qualifier = 'observed' if record.executions else 'explored candidate'
                        self.message = f"Followed {qualifier} address ${target:04X}; Report lists all paths."
                    else:
                        self.message = f"Observed address ${target:04X} is outside this ROM; see Report."
                else:
                    self.message = "Multiple or no observed targets. Report lists execution successors and data references."
            else:
                self.message = "Indirect/indexed operand: the effective address requires CPU state."
        else:
            try:
                if self.analysis_mode == "execution":
                    offset = self.analysis.offset(ins.target)
                    if offset is None:
                        raise ValueError("CPU address is outside this ROM")
                else:
                    offset = self.rom.file_offset(ins.target)
                self.select(offset, remember=True)
                self.message = f"Followed operand ${ins.target:04X}. Alt+Left: back."
            except ValueError as error:
                self.message = str(error)

    def modal_event(self, event):
        pg, modal = self.pg, self.modal
        if modal["kind"] == "live_trace":
            if event.type == pg.KEYDOWN and event.key in (pg.K_ESCAPE, pg.K_F5):
                self.trace.stop()
                self.close_modal()
                self.message = "Live trace stopped. Inputs: save the recorded replay; Report: execution evidence."
            elif self.live_controls is not None:
                self.live_controls.handle(event)
            return
        if modal["kind"] == "report":
            if event.type == pg.KEYDOWN:
                if event.key in (pg.K_ESCAPE, pg.K_RETURN):
                    self.close_modal()
                else:
                    delta = {pg.K_DOWN: 1, pg.K_UP: -1, pg.K_PAGEDOWN: 12, pg.K_PAGEUP: -12}.get(event.key, 0)
                    modal["top"] = max(0, min(modal["top"] + delta, max(0, len(modal["lines"]) - 14)))
            elif event.type == pg.MOUSEWHEEL:
                modal["top"] = max(0, min(modal["top"] - event.y * 3, max(0, len(modal["lines"]) - 14)))
            return
        if modal["kind"] == "new":
            if event.type == pg.MOUSEBUTTONDOWN and event.button == 1:
                for rect, choice in self.new_rom_buttons:
                    if rect.collidepoint(event.pos):
                        if choice == "create":
                            self.submit()
                        elif choice == "cancel":
                            self.close_modal()
                        else:
                            modal["size"] = choice
                        break
            elif event.type == pg.KEYDOWN:
                if event.key == pg.K_ESCAPE:
                    self.close_modal()
                elif event.key in (pg.K_RETURN, pg.K_KP_ENTER):
                    self.submit()
                elif event.key in (pg.K_1, pg.K_KP1, pg.K_LEFT):
                    modal["size"] = Rom.NEW_SIZES[0]
                elif event.key in (pg.K_2, pg.K_KP2, pg.K_RIGHT):
                    modal["size"] = Rom.NEW_SIZES[1]
                elif event.key == pg.K_TAB:
                    modal["size"] = Rom.NEW_SIZES[modal["size"] == Rom.NEW_SIZES[0]]
            return
        if event.type == pg.TEXTINPUT and modal["kind"] not in ("help", "confirm"):
            if modal["select_all"]:
                modal["value"] = ""
                modal["select_all"] = False
            modal["value"] += event.text
        elif event.type == pg.KEYDOWN:
            if event.key == pg.K_ESCAPE:
                self.close_modal()
            elif event.key in (pg.K_RETURN, pg.K_KP_ENTER):
                self.submit()
            elif event.key == pg.K_a and event.mod & (pg.KMOD_CTRL | pg.KMOD_META):
                modal["select_all"] = True
            elif event.key in (pg.K_c, pg.K_v) and event.mod & (pg.KMOD_CTRL | pg.KMOD_META):
                try:
                    if not pg.scrap.get_init():
                        pg.scrap.init()
                    if event.key == pg.K_c:
                        pg.scrap.put(pg.SCRAP_TEXT, (modal["value"] + "\0").encode("utf-8"))
                    else:
                        raw = pg.scrap.get(pg.SCRAP_TEXT)
                        if raw:
                            text = raw.rstrip(b"\0").decode("utf-8").replace("\r", " ").replace("\n", " ")
                            modal["value"] = ("" if modal["select_all"] else modal["value"]) + text
                            modal["select_all"] = False
                except (pg.error, UnicodeError) as error:
                    modal["error"] = f"Clipboard unavailable: {error}"
            elif event.key == pg.K_BACKSPACE:
                modal["value"] = "" if modal["select_all"] else modal["value"][:-1]
                modal["select_all"] = False

    def request_quit(self):
        if self.sprite_dirty and not self.rom.dirty:
            self.prompt("confirm", "Discard unsaved sprite changes?", hint="Enter: exit   Esc: cancel")
            self.modal["action"] = lambda: setattr(self, "running", False)
        else:
            self.guard(lambda: setattr(self, "running", False))

    def handle(self, event):
        pg = self.pg
        if event.type == pg.QUIT:
            self.request_quit()
            return
        if event.type == pg.VIDEORESIZE:
            self.screen = pg.display.set_mode((max(self.MIN_SIZE[0], event.w),
                                               max(self.MIN_SIZE[1], event.h)), pg.RESIZABLE)
            self.layout()
            return
        if event.type == pg.DROPFILE:
            path = event.file
            def load_drop():
                if self.open_file(path):
                    self.close_modal()
            self.guard(load_drop)
            return
        if self.modal:
            self.modal_event(event)
            return
        if event.type == pg.MOUSEBUTTONUP and event.button == 1:
            self.sprite_drag = None
        elif event.type == pg.MOUSEMOTION and self.sprite_drag is not None:
            self.paint_sprite(event.pos, self.sprite_drag)
        elif event.type == pg.MOUSEBUTTONDOWN and event.button == 1:
            self.sprite_drag = None
            if not self.paint_sprite(event.pos):
                self.click(event.pos)
        elif event.type == pg.MOUSEWHEEL:
            if self.strings_panel.collidepoint(pg.mouse.get_pos()):
                self.string_top = max(0, min(self.string_top - event.y * 3, max(0, len(self.strings) - 3)))
            else:
                self.select(self.selected - event.y * self.bytes_per_row * 3)
        elif event.type == pg.TEXTINPUT and self.editing and self.focus == "ascii":
            for c in event.text:
                if 32 <= ord(c) <= 126 and self.rom.data:
                    self.rom.edit(self.selected, ord(c))
                    at_end = self.selected == len(self.rom.data) - 1
                    self.select(self.selected + 1)
                    if at_end:
                        break
        elif event.type == pg.KEYDOWN:
            self.key(event)

    def click(self, pos):
        pg = self.pg
        if self.right_tab == "sprite":
            for rect, color in self.sprite_palette:
                if rect.collidepoint(pos):
                    self.sprite.color = color
                    return
        for rect, name in self.buttons:
            if rect.collidepoint(pos):
                self.action(name)
                return
        for rect, offset, focus in self.hits:
            if rect.collidepoint(pos):
                self.focus = focus
                self.select(offset)
                if self.editing and focus == "ascii":
                    pg.key.start_text_input()
                else:
                    pg.key.stop_text_input()
                return
        for rect, ins in self.disasm_rows if self.right_tab == "code" else []:
            if rect.collidepoint(pos):
                self.focus = "code"
                self.select(ins.offset, keep_code=True, choice=(ins.address, ins.raw))
                return
        for rect, offset in self.string_rows:
            if rect.collidepoint(pos):
                self.select(offset, remember=True)
                return

    def key(self, event):
        pg = self.pg
        key, mod = event.key, event.mod
        ctrl = bool(mod & (pg.KMOD_CTRL | pg.KMOD_META))
        shift = bool(mod & pg.KMOD_SHIFT)
        if ctrl:
            action = {pg.K_n: "New", pg.K_o: "Open", pg.K_g: "Goto", pg.K_f: "Find", pg.K_s: "Save copy"}.get(key)
            if action:
                self.action(action)
            elif key in (pg.K_z, pg.K_y):
                offset = self.rom.undo(redo=key == pg.K_y or shift)
                if offset is not None:
                    self.select(offset)
            return
        if key == pg.K_LEFT and mod & pg.KMOD_ALT:
            self.action("Back")
        elif key == pg.K_ESCAPE:
            self.request_quit()
        elif key == pg.K_F1:
            self.action("Help")
        elif key == pg.K_F2:
            self.action("Edit")
        elif key == pg.K_F3:
            self.find_next(backwards=shift)
        elif key == pg.K_F4:
            self.action("Analysis mode")
        elif key == pg.K_F5:
            self.action("Trace")
        elif key == pg.K_F6:
            self.action("Entry")
        elif key == pg.K_F7:
            self.action("Report")
        elif key in (pg.K_RETURN, pg.K_KP_ENTER):
            if self.focus != "sprite":
                self.follow()
        elif key == pg.K_TAB:
            modes = ["hex", "ascii", "sprite" if self.right_tab == "sprite" else "code"]
            if self.focus not in modes:
                self.focus = modes[0]
            self.focus = modes[(modes.index(self.focus) + (-1 if shift else 1)) % 3]
            self.nibble = ""
            if self.editing and self.focus == "ascii":
                pg.key.start_text_input()
            else:
                pg.key.stop_text_input()
        elif key in (pg.K_HOME, pg.K_END):
            self.select(0 if key == pg.K_HOME else len(self.rom.data) - 1)
        elif key in (pg.K_PAGEUP, pg.K_PAGEDOWN):
            self.select(self.selected + (1 if key == pg.K_PAGEDOWN else -1) * self.bytes_per_row * self.visible_rows)
        elif key in (pg.K_LEFT, pg.K_RIGHT, pg.K_UP, pg.K_DOWN):
            delta = {pg.K_LEFT: -1, pg.K_RIGHT: 1,
                     pg.K_UP: -self.bytes_per_row, pg.K_DOWN: self.bytes_per_row}[key]
            if self.focus == "code" and key in (pg.K_UP, pg.K_DOWN) and self.rom.data:
                self.refresh()
                index = self.selection_index()
                index = max(0, min(index + (1 if key == pg.K_DOWN else -1), len(self.boundaries) - 1))
                if self.analysis_mode == "execution":
                    ins = self.decoded[index]
                    self.select(ins.offset, choice=(ins.address, ins.raw))
                    return
                delta = self.boundaries[index] - self.selected
            self.select(self.selected + delta)
        elif self.editing and self.focus == "hex" and self.rom.data:
            c = getattr(event, "unicode", "").upper()
            if c and c in "0123456789ABCDEF" and len(c) == 1:
                self.nibble += c
                if len(self.nibble) == 2:
                    self.rom.edit(self.selected, int(self.nibble, 16))
                    self.select(self.selected + 1)

    def draw_hex(self):
        pg, rect = self.pg, self.hex_panel
        self.box(rect)
        self.text("01  HEX / ASCII", rect.x + self.PANEL_PADDING, rect.y + 12, ACCENT)
        self.text(f"focus: {self.focus.upper()}", rect.right - 20 * self.cw, rect.y + 12, MUTED)
        self.text("FILE CPU", rect.x + self.PANEL_PADDING, rect.y + 40, MUTED)
        for col in range(self.bytes_per_row):
            self.text(f"{col:02X}", self.hex_x + col * self.hex_step, rect.y + 40, MUTED)
        self.text("ASCII", self.ascii_x, rect.y + 40, MUTED)
        self.hits = []
        current = self.selected_instruction()
        for row in range(self.visible_rows):
            offset = (self.top_row + row) * self.bytes_per_row
            if offset >= len(self.rom.data):
                break
            y = self.grid_y + row * self.row_h
            self.text(f"{offset:04X} {self.rom.cpu_address(offset):04X}", rect.x + self.PANEL_PADDING, y, MUTED)
            for col, value in enumerate(self.rom.data[offset:offset + self.bytes_per_row]):
                index = offset + col
                hx, ax = self.hex_x + col * self.hex_step, self.ascii_x + col * self.cw
                hr = pg.Rect(hx - 2, y - 2, self.hex_step - 2, self.row_h)
                ar = pg.Rect(ax, y - 2, self.cw, self.row_h)
                selected = index == self.selected
                in_instruction = (self.selected <= index < self.selected + 8
                                  if self.right_tab == "sprite" else
                                  index in current.offsets)
                matched = self.match_start >= 0 and self.match_start <= index < self.match_start + len(self.pattern)
                evidence_color = TEXT
                if self.analysis_mode == "execution":
                    evidence_color = (ACCENT if index in self.analysis.executed_bytes else
                                      EXPLORED if index in self.analysis.explored_bytes else
                                      TEXT if index in self.analysis.candidate_bytes else MUTED)
                color = ACCENT if selected else CHANGED if value != self.rom.original[index] else evidence_color
                for cell in (hr, ar):
                    if in_instruction or matched:
                        pg.draw.rect(self.screen, SELECT if in_instruction else MATCH, cell)
                    if selected:
                        pg.draw.rect(self.screen, ACCENT, cell, 1)
                shown = self.nibble + "_" if selected and self.nibble else f"{value:02X}"
                self.text(shown, hx, y, color)
                self.text(ascii_text([value]), ax, y, color if 32 <= value <= 126 else MUTED)
                self.hits.extend(((hr, index, "hex"), (ar, index, "ascii")))
        if not self.rom.data:
            self.text("New: create / Open: load a ROM.", rect.x + 22, self.grid_y + 25, MUTED)
        # Position indicator for the hex viewport.
        rows = max(1, (len(self.rom.data) + self.bytes_per_row - 1) // self.bytes_per_row)
        track = pg.Rect(rect.right - 8, self.grid_y, 3, rect.bottom - self.grid_y - 10)
        pg.draw.rect(self.screen, LINE, track)
        thumb_h = max(12, track.h * min(1, self.visible_rows / rows))
        thumb_y = track.y + (track.h - thumb_h) * self.top_row / max(1, rows - self.visible_rows)
        pg.draw.rect(self.screen, ACCENT, (track.x, thumb_y, 3, thumb_h))

    def draw_code(self):
        pg, rect = self.pg, self.code_panel
        self.box(rect)
        self.text("FILE CPU  BYTES", rect.x + self.PANEL_PADDING, rect.y + 40, MUTED)
        self.text("INSTRUCTION", self.instruction_x, rect.y + 40, MUTED)
        self.text("EVIDENCE / ADDRESS" if self.analysis_mode == "execution" else "ARCADIA ADDRESS",
                  self.annotation_x, rect.y + 40, MUTED)
        self.disasm_rows = []
        old_clip = self.screen.get_clip()
        self.screen.set_clip(rect.inflate(-12, -4))
        start = self.code_start_index()
        current = self.selected_instruction()
        for row, ins in enumerate(self.decoded[start:start + self.visible_rows]):
            y = self.code_y + row * self.row_h
            hit = pg.Rect(rect.x + 6, y - 2, rect.w - 12, self.row_h)
            selected = ins == current
            if selected:
                pg.draw.rect(self.screen, SELECT, hit)
            raw = ins.raw.hex(" ").upper()
            line = ins.text
            if ins.note:
                line += " !"
            color = CHANGED if ins.text.startswith("DB ") else TEXT
            annotation = describe_operand(ins)
            if self.analysis_mode == "execution":
                record = self.analysis.record_for(ins)
                label = ("E" if (record and record.executions) or (record is None and ins.offset in self.analysis.executed_bytes) else
                         "X" if (record and record.explorations) or (record is None and ins.offset in self.analysis.explored_bytes) else
                         "C" if record else "D" if self.analysis.data_reads[ins.offset] or self.analysis.explored_data_reads[ins.offset] else "?")
                line = f"[{label}] " + line
                color = ACCENT if label == "E" else EXPLORED if label == "X" else TEXT if label == "C" else MUTED
                annotation = self.analysis.annotation(ins) + (" / " + annotation if annotation else "")
            self.text(f"{ins.offset:04X} {ins.address:04X} {raw:<8}", rect.x + self.PANEL_PADDING, y, color)
            self.fitted(line, pg.Rect(self.instruction_x, y, self.annotation_x - self.instruction_x - 6, self.row_h), color)
            self.fitted(annotation,
                        pg.Rect(self.annotation_x, y, rect.right - self.annotation_x - self.PANEL_PADDING, self.row_h),
                        ACCENT if selected else MUTED)
            self.disasm_rows.append((hit, ins))
        self.screen.set_clip(old_clip)

    def sprite_action(self, name, approved=False):
        if name in ("Sprite Read ROM", "Sprite Open") and self.sprite_dirty and not approved:
            self.prompt("confirm", "Replace unsaved sprite?", hint="Enter: replace   Esc: cancel and save first")
            self.modal["action"] = lambda: self.sprite_action(name, approved=True)
            return
        address_hint = "Hex file offset: 1000 / CPU: @2000. Exactly 8 contiguous CPU bytes."
        if name == "Sprite Read ROM":
            self.prompt("sprite_read", "Read sprite from ROM", f"{self.selected:04X}", address_hint)
        elif name == "Sprite Write ROM":
            self.prompt("sprite_write", "Write sprite to ROM", f"{self.selected:04X}", address_hint)
        elif name == "Sprite Open":
            self.prompt("sprite_open", "Open sprite file", "", "8-byte .bin, or .json including the Arcadia colour code.")
        elif name == "Sprite Save":
            self.prompt("sprite_save", "Save sprite file", "sprite.json", ".json: rows + colour / .bin: 8 rows only. Use a new filename.")
        elif name == "Sprite Bytes":
            self.prompt("sprite_bytes", "Sprite bytes / edit or copy", self.sprite.hex(),
                        "Top to bottom, bit 7 = left. Ctrl/Cmd+C: copy all; paste hex to import.")
        elif name == "Sprite Clear":
            self.sprite.rows[:] = b"\x00" * 8
        elif name == "Sprite Invert":
            self.sprite.rows[:] = bytes(b ^ 255 for b in self.sprite.rows)

    def paint_sprite(self, pos, on=None):
        if self.modal or self.right_tab != "sprite":
            return False
        for rect, x, y in self.sprite_cells:
            if rect.collidepoint(pos):
                if on is None:
                    # Pick the stroke operation once, from the starting pixel.
                    on = not self.sprite.pixel(x, y)
                    self.sprite_drag = on
                self.sprite.paint(x, y, on)
                self.focus = "sprite"
                self.nibble = ""
                self.pg.key.stop_text_input()
                return True
        return False

    def draw_right_tabs(self):
        pg, panel = self.pg, self.code_panel
        x = panel.x + 10
        for name, label, tab in (("Code tab", "2650 Disassembler", "code"),
                                 ("Sprite tab", "Sprite reader / editor", "sprite")):
            rect = pg.Rect(x, panel.y + 6, self.small.size(label)[0] + 24, 28)
            pg.draw.rect(self.screen, SELECT if self.right_tab == tab else BG, rect, border_radius=4)
            self.text(label, x + 12, rect.y + 6, ACCENT if self.right_tab == tab else MUTED, self.small)
            self.buttons.append((rect, name))
            x = rect.right + 6
        if self.analysis_mode == "execution":
            for name, label in (("Report", "Report F7"), ("Save inputs", "Inputs")):
                rect = pg.Rect(x, panel.y + 6, self.small.size(label)[0] + 20, 28)
                pg.draw.rect(self.screen, BG, rect, border_radius=4)
                self.text(label, x + 10, rect.y + 6, MUTED, self.small)
                self.buttons.append((rect, name))
                x = rect.right + 6

    def draw_sprite(self):
        pg, panel = self.pg, self.code_panel
        self.box(panel)
        self.disasm_rows = []
        self.sprite_cells, self.sprite_palette = [], []
        # Fit two 8x8 grids and controls even at the minimum window height.
        cell = min(28, max(10, (panel.h - 100) // 8))
        y = panel.y + 68
        rx, ex = panel.x + 14, panel.x + 38 + cell * 8
        preview = None
        error = ""
        try:
            preview = Sprite(rom_span(self.rom, self.selected), self.sprite.color)
        except ValueError as exc:
            error = str(exc)
        self.text("ROM @ selection", rx, panel.y + 42, MUTED, self.small)
        self.text("8x8 EDIT" + (" *" if self.sprite_dirty else ""), ex, panel.y + 42, ACCENT, self.small)
        for start, sprite, editable in ((rx, preview, False), (ex, self.sprite, True)):
            for row in range(8):
                for col in range(8):
                    rect = pg.Rect(start + col * cell, y + row * cell, cell, cell)
                    color = PALETTE[sprite.color] if sprite and sprite.pixel(col, row) else ((65, 75, 90) if (row + col) % 2 else (42, 50, 64))
                    pg.draw.rect(self.screen, color, rect)
                    pg.draw.rect(self.screen, LINE, rect, 1)
                    if editable:
                        self.sprite_cells.append((rect, col, row))
        # Controls run beside the grids, keeping them reachable at 620px high.
        cx = ex + cell * 8 + 18
        width = panel.right - cx - 12
        self.fitted("Colour (0..7)", pg.Rect(cx, y, width, 22), MUTED, self.small)
        sw = min(30, max(16, (width - 6) // 4))
        for color in range(8):
            rect = pg.Rect(cx + color % 4 * sw, y + 24 + color // 4 * 28, sw - 3, 24)
            pg.draw.rect(self.screen, PALETTE[color], rect)
            pg.draw.rect(self.screen, ACCENT if color == self.sprite.color else LINE, rect, 3 if color == self.sprite.color else 1)
            self.sprite_palette.append((rect, color))
        self.fitted(f"{self.sprite.color}: {COLOR_NAMES[self.sprite.color]}", pg.Rect(cx, y + 82, width, 20), TEXT, self.small)
        for index, (name, label) in enumerate((("Read ROM", "Read ROM..."), ("Write ROM", "Write ROM..."),
                                               ("Open", "Open sprite..."), ("Save", "Save sprite..."),
                                               ("Bytes", "Bytes / copy..."), ("Clear", "Clear"), ("Invert", "Invert"))):
            rect = pg.Rect(cx + index % 2 * (width // 2 + 2), y + 102 + index // 2 * 22, width // 2 - 2, 20)
            pg.draw.rect(self.screen, BG, rect, border_radius=3)
            self.fitted(label, rect.inflate(-8, -2), TEXT, self.small)
            self.buttons.append((rect, "Sprite " + name))
        bottom = y + cell * 8 + 8
        self.fitted(error or f"FILE ${self.selected:04X} / CPU ${self.rom.cpu_address(self.selected):04X}",
                    pg.Rect(rx, bottom, cx - rx - 10, 20), CHANGED if error else MUTED, self.small)
        details = (("Rows: " + self.sprite.hex(), TEXT),
                   ("Click: toggle / Drag: keep first action / checkerboard: transparent", MUTED),
                   ("1 bit/pixel; colour is a separate register, outside the 8 row bytes.", MUTED))
        for index, (label, color) in enumerate(details):
            line_y = bottom + 22 * (index + 1)
            if line_y + 20 <= panel.bottom - 4:
                self.fitted(label, pg.Rect(rx, line_y, cx - rx - 10, 22), color, self.small)

    def draw_strings(self):
        pg, rect = self.pg, self.strings_panel
        self.box(rect)
        self.text(f"03  ASCII STRINGS / {len(self.strings)} runs of 4+ characters", rect.x + self.PANEL_PADDING, rect.y + 10, ACCENT)
        self.text("click to locate / wheel to scroll", rect.right - 36 * self.cw, rect.y + 10, MUTED)
        self.string_rows = []
        for row, (offset, value) in enumerate(self.strings[self.string_top:self.string_top + 3]):
            y = rect.y + 36 + row * self.row_h
            hit = pg.Rect(rect.x + 8, y - 2, rect.w - 16, self.row_h)
            if offset <= self.selected < offset + len(value):
                pg.draw.rect(self.screen, SELECT, hit)
            overlap = ""
            if self.analysis_mode == "execution" and any(o in self.analysis.executed_bytes for o in range(offset, offset + len(value))):
                overlap = " [contains executed bytes]"
            elif self.analysis_mode == "execution" and any(o in self.analysis.explored_bytes for o in range(offset, offset + len(value))):
                overlap = " [contains explored bytes]"
            self.clipped(f"{offset:04X} CPU {self.rom.cpu_address(offset):04X} {len(value):4d}{overlap} {value}",
                         pg.Rect(rect.x + self.PANEL_PADDING, y, rect.w - 2 * self.PANEL_PADDING, self.row_h))
            self.string_rows.append((hit, offset))
        if not self.strings:
            self.text("No printable ASCII runs found.", rect.x + self.PANEL_PADDING, rect.y + 40, MUTED)

    def draw_modal(self):
        pg, modal = self.pg, self.modal
        w, h = self.screen.get_size()
        shade = pg.Surface((w, h), pg.SRCALPHA)
        shade.fill((0, 0, 0, 180))
        self.screen.blit(shade, (0, 0))
        help_mode = modal["kind"] == "help"
        new_mode = modal["kind"] == "new"
        analysis_modal = modal["kind"] in ("report", "live_trace")
        rect = pg.Rect(0, 0, min(w - 64, 1100 if analysis_modal else 960),
                       510 if help_mode else 430 if analysis_modal else 320 if new_mode else 220)
        rect.center = (w // 2, h // 2)
        self.box(rect)
        self.text(modal["title"], rect.x + 22, rect.y + 20, ACCENT, self.title_font)
        if modal["kind"] == "report":
            for row, line in enumerate(modal["lines"][modal["top"]:modal["top"] + 14]):
                self.fitted(line, pg.Rect(rect.x + 22, rect.y + 62 + row * 22, rect.w - 44, 22), TEXT)
            self.text("Up/Down / PageUp/PageDown / wheel: scroll   Enter/Esc: close", rect.x + 22, rect.bottom - 32, MUTED)
            return
        if modal["kind"] == "live_trace":
            machine = self.trace.machine
            from arc2650.uvi import PALETTE as VIDEO_PALETTE, UVI
            frame = pg.image.frombytes(machine.uvi.framebuffer, (UVI.WIDTH, UVI.HEIGHT), "P")
            frame.set_palette(VIDEO_PALETTE)
            frame = frame.subsurface((0, UVI.VISIBLE_TOP, UVI.WIDTH, UVI.VISIBLE_HEIGHT))
            self.screen.blit(pg.transform.scale(frame, (192, UVI.VISIBLE_HEIGHT * 3 // 2)),
                             (rect.x + 22, rect.y + 62))
            labels = [f"{machine.uvi.frames}/{self.trace.frames} frames / {self.trace.steps:,} steps",
                      "Player 1: arrows / 0-9 / Backspace: clear / Enter: keypad enter.",
                      "F2: START   F3: OPTION   F4: SELECT",
                      "F5 / Esc: stop recording and close",
                      "Inputs button: save exact step-timed replay after stopping.",
                      f"Executed ROM bytes: {len(self.analysis.executed_bytes)}",
                      self.trace.reason]
            for row, line in enumerate(labels):
                self.fitted(line, pg.Rect(rect.x + 234, rect.y + 70 + row * 32, rect.w - 256, 24), TEXT, self.small)
            return
        if new_mode:
            self.draw_new_rom_modal(rect)
            return
        if help_mode:
            lines = [
                "Ctrl/Cmd+N  New ROM            Choose 4 KiB or 8 KiB; fill: NOP ($C0)",
                "Ctrl/Cmd+O  Open path          Drag & drop also opens ROMs",
                "Ctrl/Cmd+G  Go to hex offset   @2000 means CPU address $2000",
                "Ctrl/Cmd+F  Find hex / text:   F3 / Shift+F3: next / previous",
                "Arrows / PgUp / PgDn / Home / End: navigate",
                "Tab: HEX -> ASCII -> CODE     Click a byte / instruction / string",
                "Enter: follow direct operand  Alt+Left: return to previous location",
                "F2: toggle edit mode          HEX: two digits; ASCII: one character",
                "Ctrl/Cmd+Z: undo              Ctrl/Cmd+Y or Shift+Z: redo",
                "Ctrl/Cmd+S: save a NEW copy    Esc: close dialog / exit",
                "Byte selection keeps its containing instruction; data may look like code.",
                "* = indirect; rN+/- = index. ! = note in the status line. DB = data.",
                "$00 is hardware-indeterminate. Only 2650/2650A are supported.",
                "F4: linear / analysis; E: executed, X: explored, C: candidate, D: read, ?: unknown.",
                "F5: trace / stop; 60 [input JSON], live, or all 60: branch/input exploration.",
                "F6: add static CPU entry; F7: report (references, mirrors, RAM code, stops).",
                "ARCADIA ADDRESS: operand role; pointer/index base for dynamic operands.",
                "EFFECT: selected instruction's operation, conditions and status controls.",
                "Enter / Esc: close help",
            ]
            for row, line in enumerate(lines):
                self.text(line, rect.x + 22, rect.y + 65 + row * 22, MUTED if row >= 10 else TEXT)
            return
        if modal["kind"] != "confirm":
            field = pg.Rect(rect.x + 22, rect.y + 64, rect.w - 44, 38)
            pg.draw.rect(self.screen, SELECT if modal["select_all"] else BG, field, border_radius=4)
            value = modal["value"] + "_"
            # Keep the editable end visible without requiring an extra UI toolkit.
            while value and self.font.size(value)[0] > field.w - 16:
                value = value[1:]
            self.text(value, field.x + 8, field.y + 10)
        self.clipped(modal["hint"], pg.Rect(rect.x + 22, rect.y + 121, rect.w - 44, 24), MUTED)
        self.clipped(modal["error"], pg.Rect(rect.x + 22, rect.y + 151, rect.w - 44, 24), CHANGED)
        self.text("Enter: confirm   Esc: cancel   Ctrl/Cmd+A: replace all", rect.x + 22, rect.bottom - 30, MUTED)

    def draw_new_rom_modal(self, rect):
        pg = self.pg
        self.new_rom_buttons = []
        self.text("Fill: NOP ($C0)   |   Arcadia cartridge   |   Saved only when you choose Save copy",
                  rect.x + 22, rect.y + 58, MUTED, self.small)
        width = (rect.w - 60) // 2
        for index, size in enumerate(Rom.NEW_SIZES):
            card = pg.Rect(rect.x + 22 + index * (width + 16), rect.y + 88, width, 100)
            selected = self.modal["size"] == size
            pg.draw.rect(self.screen, SELECT if selected else BG, card, border_radius=6)
            pg.draw.rect(self.screen, ACCENT if selected else LINE, card, 2 if selected else 1, border_radius=6)
            self.text(f"{size // 1024} KiB  ({size:,} bytes)", card.x + 14, card.y + 15,
                      ACCENT if selected else TEXT, self.title_font)
            mapping = "CPU $0000-$0FFF" if index == 0 else "CPU $0000-$0FFF / $2000-$2FFF"
            self.text(mapping, card.x + 14, card.y + 53, TEXT)
            self.new_rom_buttons.append((card, size))
        self.clipped(self.modal["error"], pg.Rect(rect.x + 22, rect.y + 200, rect.w - 44, 22), CHANGED)
        self.text("Left/Right or 1/2: size   Enter: create   Esc: cancel",
                  rect.x + 22, rect.bottom - 77, MUTED)
        for index, (action, label) in enumerate((("cancel", "Cancel"), ("create", "Create ROM"))):
            button = pg.Rect(rect.right - 276 + index * 130, rect.bottom - 49, 124, 30)
            pg.draw.rect(self.screen, SELECT if action == "create" else BG, button, border_radius=5)
            pg.draw.rect(self.screen, ACCENT if action == "create" else LINE, button, 1, border_radius=5)
            self.text(label, button.x + 15, button.y + 7, TEXT, self.small)
            self.new_rom_buttons.append((button, action))

    def draw(self):
        self.refresh()
        pg = self.pg
        w, h = self.screen.get_size()
        self.screen.fill(BG)
        self.text("ARC2650 / ROMTOOL", self.MARGIN, 15, TEXT, self.title_font)
        badge = ("EDIT" if self.editing else "READ") + (" / UNSAVED" if self.rom.dirty else "")
        self.text(badge, w - 23 * self.cw, 20, CHANGED if self.editing or self.rom.dirty else ACCENT)
        name = str(self.rom.path) if self.rom.path else "Untitled ROM" if self.rom.data else "No file loaded"
        mapping = "Arcadia cartridge" if self.rom.mapping == "arcadia" else f"Linear @ ${self.rom.origin:04X}"
        self.clipped(f"{name} | {len(self.rom.data):,} bytes | {mapping}",
                     pg.Rect(self.MARGIN, 48, w - 2 * self.MARGIN, 22), MUTED)
        self.buttons = []
        x = self.MARGIN
        for name, label in (("New", "New  ^N"), ("Open", "Open  ^O"), ("Goto", "Goto  ^G"), ("Find", "Find  ^F"),
                            ("Next", "Next  F3"), ("Edit", "Edit  F2"), ("Save copy", "Save copy  ^S"),
                            ("Follow", "Follow"), ("Back", "Back"), ("Help", "Help  F1"),
                            ("Analysis mode", "Analysis F4" if self.analysis_mode == "execution" else "Linear F4"),
                            ("Trace", "Stop F5" if self.trace and self.trace.active else "Trace F5"),
                            ("Entry", "Entry F6")):
            width = self.small.size(label)[0] + 24
            rect = pg.Rect(x, 78, width, 28)
            pg.draw.rect(self.screen, SELECT if name == "Edit" and self.editing else PANEL, rect, border_radius=5)
            pg.draw.rect(self.screen, LINE, rect, 1, border_radius=5)
            self.text(label, x + 12, 84, TEXT, self.small)
            self.buttons.append((rect, name))
            x += width + 6
        self.draw_hex()
        if self.right_tab == "code":
            self.draw_code()
        else:
            self.draw_sprite()
        self.draw_right_tabs()
        if self.rom.data:
            value = self.rom.data[self.selected]
            ins = self.selected_instruction()
            byte_index = ins.offsets.index(self.selected)
            detail = (f"FILE ${self.selected:04X} / CPU ${self.rom.cpu_address(self.selected):04X}  "
                      f"HEX {value:02X} DEC {value:3d} BIN {value:08b}  "
                      f"INS ${ins.address:04X}+{byte_index}: {ins.text}")
            if self.analysis_mode == "execution":
                detail += "  |  " + self.analysis.annotation(ins)
            if ins.note:
                detail += "  |  " + ins.note
            self.clipped(detail, pg.Rect(self.MARGIN, self.hex_panel.bottom + 6, w - 2 * self.MARGIN, 22), ACCENT)
            effect = describe_instruction(ins)
            if self.analysis_mode == "execution" and self.analysis.record_for(ins) is None:
                effect = "Unclassified byte; ASCII appearance alone does not establish data. " + ins.note
            effect_height = self.wrapped("EFFECT  /  " + effect,
                                         pg.Rect(self.MARGIN, self.hex_panel.bottom + 28, w - 2 * self.MARGIN, 40))
            annotation = describe_operand(ins)
            if annotation:
                self.fitted(f"ARCADIA ${ins.target:04X}  /  {annotation}",
                            pg.Rect(self.MARGIN, self.hex_panel.bottom + 30 + effect_height,
                                    w - 2 * self.MARGIN, 20), TEXT, self.small)
        self.draw_strings()
        self.clipped(self.message, pg.Rect(self.MARGIN, h - 62, w - 2 * self.MARGIN, 24), TEXT)
        self.text("Sprite: click toggles / drag keeps first action | Bytes: copy / paste 8 rows | Colour is separate" if self.right_tab == "sprite" else
                  "F4: analysis | F5: trace (all: branch/input exploration) | F6: entry | F7: report | E: executed / X: explored / C: candidate / D: read / ?: unknown",
                  self.MARGIN, h - 30, MUTED, self.small)
        if self.modal:
            self.draw_modal()
        pg.display.flip()

    def run(self):
        self.pg.key.set_repeat(350, 40)
        self.pg.key.stop_text_input()
        clock = self.pg.time.Clock()
        while self.running:
            for event in self.pg.event.get():
                self.handle(event)
            self.advance_analysis()
            self.draw()
            clock.tick(30)


def main(argv=None):
    parser = argparse.ArgumentParser(description="ARC2650-ROMTool: ROM editor and execution analysis")
    parser.add_argument("rom", nargs="?", type=Path, help="raw ROM file (or drop one into the window)")
    parser.add_argument("--mapping", choices=("arcadia", "linear"), default="arcadia",
                        help="arcadia: two 4 KiB banks; linear: contiguous CPU addresses")
    parser.add_argument("--origin", type=lambda s: int(s, 0), default=0,
                        help="CPU start address for --mapping linear, e.g. 0x2000")
    parser.add_argument("--analysis", action="store_true", help="start with static control-flow analysis")
    parser.add_argument("--trace-frames", type=int, help="trace this many frames from reset (implies --analysis)")
    parser.add_argument("--input-scenario", type=Path,
                        help="frame- or step-timed input JSON for --trace-frames or --explore-branches")
    parser.add_argument("--entry", action="append", type=lambda s: int(s, 0), default=[],
                        help="additional static CPU entry, e.g. 0x207c (implies --analysis)")
    parser.add_argument("--max-trace-steps", type=int, default=1_000_000, help="execution step budget")
    parser.add_argument("--explore-branches", action="store_true",
                        help="explore both branch decisions and input values (default: 60 frames per path)")
    parser.add_argument("--max-explore-states", type=int, default=20_000, help="branch exploration state budget")
    args = parser.parse_args(argv)
    if args.input_scenario and args.trace_frames is None and not args.explore_branches:
        parser.error("--input-scenario requires --trace-frames or --explore-branches")
    try:
        rom = (Rom.load(args.rom, args.mapping, args.origin) if args.rom else
               Rom(mapping=args.mapping, origin=args.origin))
    except (OSError, ValueError) as error:
        parser.error(str(error))
    try:
        import pygame
    except ImportError:
        print("pygame-ce is required: python -m pip install 'pygame-ce>=2.5.6,<3'", file=sys.stderr)
        return 1
    try:
        viewer = Viewer(pygame, rom)
        if args.analysis or args.trace_frames is not None or args.entry or args.explore_branches:
            viewer.set_analysis_mode("execution")
            for address in args.entry:
                viewer.analysis.seed(address)
        if args.trace_frames is not None or args.explore_branches:
            scenario = Scenario.load(args.input_scenario) if args.input_scenario else None
            viewer.start_trace(args.trace_frames if args.trace_frames is not None else 60, scenario,
                               max_steps=args.max_trace_steps, exhaustive=args.explore_branches,
                               max_states=args.max_explore_states)
        viewer.run()
    except (OSError, ValueError) as error:
        parser.error(str(error))
    except pygame.error as error:
        print(f"Pygame error: {error}", file=sys.stderr)
        return 1
    finally:
        pygame.quit()
    return 0
