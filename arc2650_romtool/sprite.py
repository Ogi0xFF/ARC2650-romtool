"""Standalone Arcadia 8x8, one-bit sprite codec (colour is a register)."""
from pathlib import Path
import json
import re

PALETTE = ((255, 255, 255), (255, 255, 0), (0, 255, 255), (0, 255, 0),
           (255, 0, 255), (255, 0, 0), (0, 0, 255), (0, 0, 0))
COLOR_NAMES = ('White', 'Yellow', 'Cyan', 'Green', 'Magenta', 'Red', 'Blue', 'Black')


def parse_bytes(text):
    """Accept hex pairs, $NN / 0xNN, commas, or compact hex."""
    text = re.sub(r'(?i)0x|\$', '', text).replace(',', ' ')
    try:
        raw = bytes.fromhex(text)
    except ValueError:
        raise ValueError('Use 8 hex bytes: 18 3C 7E FF FF 7E 3C 18') from None
    if len(raw) != 8:
        raise ValueError('An 8x8 sprite requires exactly 8 bytes')
    return raw


def rom_span(rom, offset):
    """Validate a linear CPU-address span before reading or writing any byte."""
    if offset < 0 or offset + 8 > len(rom.data):
        raise ValueError('Need 8 bytes inside the ROM')
    if rom.cpu_address(offset + 7) != rom.cpu_address(offset) + 7:
        raise ValueError('Sprite cannot cross the Arcadia ROM bank gap')
    return bytes(rom.data[offset:offset + 8])


class Sprite:
    def __init__(self, rows=b'\x00' * 8, color=0):
        if len(rows) != 8:
            raise ValueError('An 8x8 sprite requires exactly 8 bytes')
        if type(color) is not int or not 0 <= color < 8:
            raise ValueError('Colour must be an Arcadia code 0..7')
        self.rows = bytearray(rows)
        self.color = color

    def pixel(self, x, y):
        return bool(self.rows[y] & (128 >> x))

    def paint(self, x, y, on):
        if not 0 <= x < 8 or not 0 <= y < 8:
            raise ValueError('Pixel outside 8x8 grid')
        mask = 128 >> x
        self.rows[y] = (self.rows[y] | mask) if on else (self.rows[y] & ~mask)

    def hex(self):
        return self.rows.hex(' ').upper()

    @classmethod
    def load(cls, path):
        path = Path(path).expanduser()
        with path.open('rb') as stream:
            raw = stream.read(4097)
        if path.suffix.lower() == '.json':
            try:
                doc = json.loads(raw)
                if doc['format'] != 'arcadia-sprite-v1':
                    raise ValueError('Unknown sprite format')
                return cls(parse_bytes(doc['bytes']), doc['color'])
            except (KeyError, TypeError, UnicodeError, json.JSONDecodeError):
                raise ValueError('Invalid Arcadia sprite JSON') from None
        return cls(raw)

    def save(self, path):
        path = Path(path).expanduser()
        raw = (json.dumps({'format': 'arcadia-sprite-v1', 'bytes': self.hex(),
                           'color': self.color}, indent=2) + '\n').encode() if path.suffix.lower() == '.json' else bytes(self.rows)
        with path.open('xb') as stream:
            stream.write(raw)
        return path
