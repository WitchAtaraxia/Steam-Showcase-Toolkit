import io
import json
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'runtime'))
import media_engine as engine


class SmoothLoopTests(unittest.TestCase):
    def test_crossfade_reduces_boundary_jump_and_keeps_slices_synchronized(self):
        with tempfile.TemporaryDirectory() as td:
            source = Path(td) / 'ramp.mkv'
            raw = b''.join(bytes((n * 2, 80, 140)) * (64 * 40) for n in range(90))
            subprocess.run([engine.ffmpeg_exe(), '-v', 'error', '-f', 'rawvideo', '-pix_fmt', 'rgb24',
                            '-s', '64x40', '-r', '30', '-i', '-', '-c:v', 'ffv1', '-pix_fmt', 'bgr0',
                            str(source)], input=raw, check=True)
            prepared = Path(td) / 'smooth.mkv'
            engine._smooth_loop_video(source, prepared, (64, 40), 30, 'cover', 1, 0, 0,
                                      'single', None, 0, 90, 9)
            decoded = subprocess.run([engine.ffmpeg_exe(), '-v', 'error', '-i', str(prepared),
                                      '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-'], capture_output=True, check=True).stdout
            stride = 64 * 40 * 3
            self.assertEqual(len(decoded) // stride, 81)
            self.assertLess(abs(decoded[-stride] - decoded[0]), 30)
            self.assertEqual(decoded[0], 18)
            for mode, sizes, blend in [('single', [(630, 394)], .3), ('artwork', [(506, 383), (100, 383)], .3), ('single', [(630, 394)], .15)]:
                data, meta = engine.process_media(source, mode, 5_000_000, fps=30, end=3, loop_blend=blend)
                self.assertEqual(meta['fps'], 30)
                expected_blend = (9 if blend == .3 else 5) / 30
                self.assertAlmostEqual(meta['duration'], 3 - expected_blend)
                self.assertAlmostEqual(meta['loop_blend'], expected_blend)
                clocks = []
                with zipfile.ZipFile(io.BytesIO(data)) as z:
                    self.assertEqual(len(z.namelist()), len(sizes))
                    for name, size in zip(z.namelist(), sizes):
                        output = z.read(name)
                        self.assertLess(len(output), 5_000_000)
                        with Image.open(io.BytesIO(output[:-1] + b';')) as im:
                            self.assertEqual(im.size, size)
                            clock = []
                            for n in range(im.n_frames):
                                im.seek(n); clock.append(im.info['duration'])
                            clocks.append(clock)
                self.assertEqual(sum(clocks[0]), round((3 - expected_blend) * 100) * 10)
                self.assertTrue(all(clock == clocks[0] for clock in clocks))
            for invalid in [-1, float('nan'), float('inf'), 1.1]:
                with self.assertRaises(engine.MediaError):
                    engine.process_media(source, 'single', loop_blend=invalid)
            with self.assertRaisesRegex(engine.MediaError, 'half'):
                engine.process_media(source, 'single', end=.4, loop_blend=.3)

    def test_refinement_cannot_break_one_second_minimum(self):
        frame = bytes([100] * (8 * 8 * 3))
        result = engine._refine_loop_candidates_from_frames(
            [frame] * 120, 21, 25, 30, 8, [{'start': 24, 'end': 25, 'difference': 0}])
        self.assertGreaterEqual(result[0]['end'] - result[0]['start'], 1)

    def test_static_range_reports_no_motion_match(self):
        with mock.patch.object(engine, 'probe_media', return_value={'duration': 4, 'fps': 30}), \
             mock.patch.object(engine, 'ffmpeg_exe', return_value='ffmpeg'), \
             mock.patch.object(engine, '_run', return_value=mock.Mock(stdout=bytes([100]) * (48 * 32 * 32))):
            result = engine.find_best_loop(Path('unused.mp4'), 0, 4)
        self.assertFalse(result['match_found'])


if __name__ == '__main__':
    unittest.main()
