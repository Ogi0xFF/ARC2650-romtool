"""Emerson Arcadia address annotations, independent of the emulator.

References: bundled Coding/Gaming Guide, Hardware equates at
https://amigan.yatho.com/a-equates.inc, and ARC2650's docs/uvi.md.
The $4000/$6000 ROM aliases are provisional, as in the guide and ARC2650.
"""
from dataclasses import dataclass


# Names describe hardware roles; access is the register's capability, not the
# current instruction's operation. No RAM/register values are read here.
REGISTERS = {
    0x18FC: ("VSCROLL", "vertical scroll", "R/W"),
    0x18FD: ("PITCH", "tone pitch / board mode", "R/W"),
    0x18FE: ("VOLUME", "sound / horizontal scroll", "R/W"),
    0x18FF: ("CHARLINE", "current character row", "R"),
    0x1908: ("CONSOLE", "START / OPTION / SELECT", "R"),
    0x19F8: ("GFXMODE", "display mode", "W"),
    0x19F9: ("BGCOLOUR", "colour / resolution / paddle axis", "W"),
    0x19FA: ("SPRITES23CTRL", "sprites 2/3 colour & height", "W"),
    0x19FB: ("SPRITES01CTRL", "sprites 0/1 colour & height", "W"),
    0x19FC: ("BGCOLLIDE", "sprite/background collision", "R, clears"),
    0x19FD: ("SPRITECOLLIDE", "sprite/sprite collision", "R, clears"),
    0x19FE: ("P2PADDLE", "right paddle", "R, once/VBlank"),
    0x19FF: ("P1PADDLE", "left paddle", "R, once/VBlank"),
}
for _sprite in range(4):
    for _axis, _name in enumerate(("Y", "X")):
        REGISTERS[0x18F0 + _sprite * 2 + _axis] = (
            f"SPRITE{_sprite}{_name}", f"sprite {_sprite} {_name} position", "R/W")
for _player in range(2):
    for _column, (_name, _keys) in enumerate((
        ("LEFTKEYS", "1/4/7/C"), ("MIDDLEKEYS", "2/5/8/0"),
        ("RIGHTKEYS", "3/6/9/E"), ("PALLADIUM", "Palladium extra keys"),
    )):
        REGISTERS[0x1900 + _player * 4 + _column] = (
            f"P{_player + 1}{_name}",
            f"{'left' if _player == 0 else 'right'} keypad: {_keys}", "R")


@dataclass(frozen=True)
class AddressInfo:
    address: int
    canonical: int
    name: str
    description: str
    access: str
    tentative: bool = False

    @property
    def text(self):
        result = f"{self.name}: {self.description} [{self.access}]"
        if self.canonical != self.address:
            qualifier = "possible mirror" if self.tentative else "mirror"
            result += f"; {qualifier} of ${self.canonical:04X}"
        return result


def describe_address(address):
    """Classify a 15-bit CPU address using the Emerson (not Palladium) map."""
    if not 0 <= address < 0x8000:
        raise ValueError("CPU address must be $0000..$7FFF")
    if not address & 0x1000:
        bank = 1 if 0x2000 <= address < 0x3000 else 0
        canonical = (bank * 0x2000) + (address & 0xFFF)
        offset = bank * 0x1000 + (address & 0xFFF)
        return AddressInfo(address, canonical, f"ROM bank {bank}",
                           f"cartridge file ${offset:04X}", "R", address >= 0x4000)

    offset = address & 0x3FF
    if offset >= 0x300:
        offset -= 0x200
    canonical = 0x1800 + offset
    if 0x1900 <= canonical < 0x1980:
        canonical = 0x1900 + (canonical & 15)

    if canonical in REGISTERS:
        name, description, access = REGISTERS[canonical]
    elif 0x1800 <= canonical <= 0x18CF or 0x1A00 <= canonical <= 0x1ACF:
        half = "upper" if canonical < 0x1900 else "lower"
        row, column = divmod(canonical & 255, 16)
        name, description, access = "Screen RAM", f"{half} row {row}, column {column}", "R/W"
    elif (0x18D0 <= canonical <= 0x18EF or 0x18F8 <= canonical <= 0x18FB or
          0x1AD0 <= canonical <= 0x1AFF):
        name, description, access = "User RAM", "CPU/UVI working memory", "R/W"
    elif 0x1980 <= canonical <= 0x199F:
        sprite, row = divmod(canonical - 0x1980, 8)
        name, description, access = f"Sprite {sprite} image", f"shared character ${0x38 + sprite:02X}, row {row}", "R/W"
    elif 0x19A0 <= canonical <= 0x19BF:
        glyph, row = divmod(canonical - 0x19A0, 8)
        name, description, access = f"UDG{glyph}", f"character ${0x3C + glyph:02X}, row {row}", "R/W"
    else:
        name, description, access = "Unmapped", "no assigned hardware", "--"
    return AddressInfo(address, canonical, name, description, access)


def describe_operand(instruction):
    """Describe only memory operands, never immediate values or I/O ports.

    Indirection reads a pointer at target; indexing changes the final address.
    Label that distinction before the hardware role to avoid implying that a
    dynamic operand necessarily accesses the named device.
    """
    if instruction.target is None:
        return ""
    if instruction.indirect:
        prefix = "Pointer before index: " if instruction.indexed else "Pointer at: "
    elif instruction.indexed:
        prefix = "Index base: "
    else:
        prefix = ""
    return prefix + describe_address(instruction.target).text
