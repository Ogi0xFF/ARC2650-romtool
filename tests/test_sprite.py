import os
from pathlib import Path
import tempfile
import unittest

os.environ['SDL_VIDEODRIVER'] = 'dummy'
os.environ['SDL_AUDIODRIVER'] = 'dummy'
from arc2650_romtool.sprite import Sprite, parse_bytes, rom_span
from arc2650_romtool.core import Rom


class SpriteTests(unittest.TestCase):
    def test_bit_order_and_codec(self):
        s = Sprite()
        s.paint(0, 0, True)
        s.paint(7, 7, True)
        self.assertEqual(bytes(s.rows), b'\x80' + b'\0' * 6 + b'\1')
        self.assertTrue(s.pixel(0, 0))
        self.assertFalse(s.pixel(7, 0))
        self.assertEqual(parse_bytes(s.hex()), s.rows)
        self.assertEqual(parse_bytes('$80,0x00,00,00,00,00,00,01'), s.rows)
        s.paint(0, 0, False)
        self.assertEqual(s.rows[0], 0)
        for text in ('FF', '00 ' * 9, 'GG ' * 8):
            with self.assertRaises(ValueError):
                parse_bytes(text)

    def test_files_preserve_color_and_raw_is_exactly_eight_bytes(self):
        s = Sprite(bytes(range(8)), 5)
        with tempfile.TemporaryDirectory() as temp:
            for suffix in ('.json', '.bin'):
                path = Path(temp) / ('sprite' + suffix)
                s.save(path)
                loaded = Sprite.load(path)
                self.assertEqual(loaded.rows, s.rows)
                self.assertEqual(loaded.color, 5 if suffix == '.json' else 0)
                with self.assertRaises(FileExistsError):
                    s.save(path)
            path = Path(temp) / 'bad.bin'
            path.write_bytes(b'\0' * 9)
            with self.assertRaises(ValueError):
                Sprite.load(path)
            path = Path(temp) / 'bad.json'
            for doc in ('{}', '{"format":"arcadia-sprite-v1","bytes":"0000000000000000","color":8}', 'oops'):
                path.write_text(doc)
                with self.assertRaises(ValueError):
                    Sprite.load(path)

    def test_linear_bank_bounds_and_atomic_undo(self):
        rom = Rom(b'\xc0' * 8192)
        for offset in (-1, 0xff9, 8190):
            with self.assertRaises(ValueError):
                rom_span(rom, offset)
        self.assertEqual(rom_span(rom, 0xff8), b'\xc0' * 8)
        offset = rom.jump_offset('@2000')
        rom.edit_bytes(offset, bytes(range(8)))
        self.assertEqual(rom_span(rom, offset), bytes(range(8)))
        rom.undo()
        self.assertEqual(rom_span(rom, offset), b'\xc0' * 8)
        rom.undo(redo=True)
        self.assertEqual(rom_span(rom, offset), bytes(range(8)))
        before, revision = bytes(rom.data), rom.revision
        with self.assertRaises(ValueError):
            rom.edit_bytes(8190, bytes(8))
        self.assertEqual((bytes(rom.data), rom.revision), (before, revision))
        flat = Rom(bytes(range(16)), mapping='linear', origin=0xffc)
        self.assertEqual(rom_span(flat, 0), bytes(range(8)))


if __name__ == '__main__':
    unittest.main()
