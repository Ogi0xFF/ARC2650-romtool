"""Static instruction semantics based on the Signetics 2650 manual.

Describe the decoded instruction, never infer runtime register/memory values.
"""
from .core import OPCODES


def describe_instruction(ins):
    """Explain concrete operands, addressing and relevant status controls."""
    if ins.text.startswith("DB "):
        return f"Data byte ${ins.raw[0]:02X}; not decoded as a 2650/2650A instruction ({ins.note})."
    spec = OPCODES[ins.raw[0]]
    name = spec.name
    reg = f"r{spec.register}" if spec.register is not None else "r0"
    extra = []
    address = f"${ins.target:04X}" if ins.target is not None else ""
    if ins.indirect:
        address = f"pointer16[{address}]"
        extra.append("Read a 2-byte pointer (15-bit address) first.")
    if ins.indexed:
        index_reg = f"r{ins.raw[0] & 3}" if spec.mode == "absolute" else "r3"
        index = (ins.raw[1] >> 5) & 3 if spec.mode == "absolute" else 3
        if index in (1, 2):
            extra.append(f"{index_reg} {'increments' if index == 1 else 'decrements'} before use (8-bit wrap).")
        address += f" + {index_reg}"
        if spec.mode == "absolute":
            reg = "r0"
            extra.append("Index stays within the 8 KiB page.")
        else:
            extra.append("Address wraps to 15 bits.")
    operand = (f"${ins.raw[1]:02X} ({ins.raw[1]})" if spec.mode == "immediate" else
               f"memory[{address}]" if ins.target is not None else reg)
    family = name[:3]
    if family in ("LOD", "EOR", "AND", "IOR", "ADD", "SUB", "COM"):
        dest = "r0" if spec.mode == "register" else reg
        if family == "LOD":
            result = f"Load {operand} into {dest}; set CC from the result (zero / positive / negative)."
            if ins.raw[0] == 0:
                result = "LODZ,r0: hardware result is indeterminate on 2650/2650A."
        elif family in ("EOR", "AND", "IOR"):
            operation = {"EOR": "XOR", "AND": "AND", "IOR": "OR"}[family]
            result = f"{dest} = {dest} {operation} {operand} (bitwise); set CC from the result."
        elif family in ("ADD", "SUB"):
            symbol = "+" if family == "ADD" else "-"
            carry = "C" if family == "ADD" else "(1-C)"
            result = f"{dest} = {dest} {symbol} {operand}; keep low 8 bits. Set CC, carry C, overflow OVF and digit carry IDC."
            extra.append(f"If WC=1, also {symbol} {carry}; WC=0 ignores incoming carry.")
        else:
            result = f"Compare {dest} with {operand}; set CC to equal / greater / less; keep both operands."
            extra.append("COM=0: signed; COM=1: unsigned comparison.")
    elif family == "STR":
        dest = reg if name == "STRZ" else operand
        source = "r0" if name == "STRZ" else reg
        result = f"Store {source} into {dest}; source and CC stay unchanged."
        if name == "STRZ":
            result = f"Copy r0 into {reg}; set CC from the copied value."
    elif name.startswith(("BC", "BS", "BRN", "BIR", "BDR")) or name in ("ZBRR", "ZBSR", "BXA"):
        call = name.startswith("BS") or name == "ZBSR"
        action = f"{'Call subroutine at' if call else 'Branch to'} {address}"
        if call:
            extra.append("Save next instruction address on the return stack.")
        if family in ("BCT", "BCF", "BST", "BSF"):
            condition = ("equal / zero", "greater / positive", "less / negative", "unconditional")[spec.condition]
            predicate = ("unconditionally" if spec.condition == 3 else
                         f"if CC {'is not' if family in ('BCF', 'BSF') else 'is'} {condition}")
        elif family in ("BRN", "BSN"):
            predicate = f"if {reg} is nonzero"
        elif family in ("BIR", "BDR"):
            predicate = f"if {reg} is nonzero after {'incrementing' if family == 'BIR' else 'decrementing'} it (8-bit wrap)"
        else:
            predicate = "unconditionally"
        result = f"{action} {predicate}; CC stays unchanged."
        if predicate != "unconditionally":
            extra.append("Otherwise continue with the next instruction.")
    elif name in ("RETC", "RETE"):
        condition = ("CC is equal / zero", "CC is greater / positive", "CC is less / negative", "unconditional")[spec.condition]
        result = f"Return to the address popped from the return stack ({condition})."
        if name == "RETE":
            extra.append("On return, clear interrupt inhibit II to enable interrupts.")
    elif name in ("RRR", "RRL"):
        result = f"Rotate {reg} one bit {'right' if name == 'RRR' else 'left'}; set CC from the result."
        extra.append("WC=0: 8-bit circular rotation; WC=1: rotate through carry C and update C, OVF, IDC.")
    elif name == "DAR":
        result = f"Adjust {reg} for packed BCD using C and IDC; C and IDC stay unchanged; CC becomes indeterminate."
    elif name in ("REDC", "REDD", "REDE", "WRTC", "WRTD", "WRTE"):
        port = {"C": "control I/O port", "D": "data I/O port", "E": f"extended I/O port ${ins.raw[1]:02X}" if len(ins.raw) > 1 else ""}[name[-1]]
        result = (f"Read one byte from {port} into {reg}; set CC from the value." if name.startswith("RED") else
                  f"Write one byte from {reg} to {port}; CC stays unchanged.")
    elif name in ("SPSU", "SPSL", "LPSU", "LPSL"):
        status = "PSU (upper status byte)" if name[-1] == "U" else "PSL (lower status byte)"
        result = (f"Copy {status} into r0; set CC from the copied value." if name.startswith("SPS") else
                  f"Load {status} from r0; change the CPU status controls.")
    elif name.startswith(("CPS", "PPS", "TPS")) or name == "TMI":
        subject = reg if name == "TMI" else ("PSU" if name[-1] == "U" else "PSL")
        if name.startswith("CPS"):
            result = f"Clear bits selected by mask {operand} in {subject}; leave other bits unchanged."
        elif name.startswith("PPS"):
            result = f"Set bits selected by mask {operand} in {subject}; leave other bits unchanged."
        else:
            result = f"Test {subject} with mask {operand}; CC = equal if all selected bits are 1, otherwise less; {subject} stays unchanged."
            if name == "TPSL":
                result = result.replace("PSL stays unchanged", "other PSL bits stay unchanged")
    elif name == "HALT":
        result = "Halt instruction execution until an interrupt or reset."
    elif name == "NOP":
        result = "No operation; continue with the next instruction; registers and status stay unchanged."
    else:
        raise ValueError(f"Missing instruction explanation: {name}")
    return " ".join([result] + extra)
