import io
from pathlib import Path
import sys
import subprocess
import unittest
from unittest import mock
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'runtime'))
import media_engine as engine


def animation(delay=40):
    frames = [Image.new('P', (80, 60), i) for i in (0, 1, 2)]
    for frame in frames:
        frame.putpalette([v for i in range(256) for v in (i, i, i)])
    out = io.BytesIO()
    frames[0].save(out, format='GIF', save_all=True, append_images=frames[1:],
                   duration=delay, loop=0, optimize=False)
    return out.getvalue()


def decoded(data):
    with Image.open(io.BytesIO(data)) as im:
        result = [im.size, im.info.get('loop')]
        for n in range(im.n_frames):
            im.seek(n)
            result.append((im.info.get('duration'), im.convert('RGBA').tobytes()))
        return result


class ArtworkCompressionTests(unittest.TestCase):
    def test_shared_palette_search_does_not_stall_at_color_floor(self):
        geom = engine.geometry_for('artwork', 613, 345)

        def encode(*args, **kwargs):
            colors = args[11]
            indices = [0, 1] if len(args) < 13 or args[12] is None else args[12]
            size = 3000 if colors <= 40 else 5100
            outputs = [b'x' * (size if index == 0 else 100) for index in indices]
            return outputs, list(map(len, outputs)), geom, indices

        with mock.patch.object(engine, '_encode_candidate', side_effect=encode):
            result = engine._search_at_fps(
                Path('unused.mp4'), Path('.'), 'artwork', 5000,
                start_size=(613, 345), floor_size=(613, 345), fps=24,
                fit='cover', zoom=1, pan_x=0, pan_y=0, start=0, duration=4,
            )
        self.assertGreaterEqual(result['colors'], 39)
        self.assertLessEqual(max(result['sizes']), 5000)

    def test_shared_palette_analysis_is_trimmed_to_selected_clip(self):
        commands = []
        with mock.patch.object(engine, 'ffmpeg_exe', return_value='ffmpeg'), \
             mock.patch.object(engine, '_run', side_effect=lambda command, timeout=240: commands.append(command)):
            engine._generate_palette(
                Path('unused.mp4'), Path('palette.png'), 'fps=24', 1.5, 2.25, 256
            )
        vf = commands[0][commands[0].index('-vf') + 1]
        self.assertIn('trim=duration=2.250000', vf)
        self.assertIn('setpts=PTS-STARTPTS', vf)

    def test_protect_colors_prefers_burkes_then_keeps_old_fallback(self):
        meta = dict(width=1920, height=1080, fps=24, duration=1,
                    color_matrix='bt709', color_matrix_reason='test')
        calls = []

        def shared(*args, **kwargs):
            dither = args[10]
            calls.append(dither)
            geom = engine.geometry_for('artwork', 613, 345)
            if dither == 'burkes':
                return [b'b' * 900, b's' * 100], [900, 100], geom
            raise AssertionError(f'unexpected shared fallback: {dither}')

        with mock.patch.object(engine, 'probe_media', return_value=meta), \
             mock.patch.object(engine, '_encode_artwork_dither_candidate', side_effect=shared), \
             mock.patch.object(engine, '_encode_adaptive_candidate') as adaptive:
            _, result = engine.process_media(
                Path('unused.mp4'), 'artwork', limit=1000, fps=24, adaptive_fps=True
            )
        self.assertEqual(calls, ['burkes'])
        adaptive.assert_not_called()
        self.assertEqual(result['dither_mode'], 'burkes')
        self.assertIn('burkes dither', result['quality_mode'])

    def test_healthy_source_rate_palette_wins_without_lossy_rescue(self):
        meta = dict(width=1920, height=1080, fps=24, duration=1,
                    color_matrix='bt709', color_matrix_reason='test')

        def encode(*args, colors=256, box_indices=None, **kwargs):
            indices = [0, 1] if box_indices is None else box_indices
            sizes = [900 if colors <= 208 else 1100, 100]
            data = [b'x' * sizes[i] for i in indices]
            return data, list(map(len, data)), engine.geometry_for('artwork', 613, 345)

        geom = engine.geometry_for('artwork', 613, 345)
        shared = ([b'x' * 2000, b'y' * 100], [2000, 100], geom)
        with mock.patch.object(engine, 'probe_media', return_value=meta), \
             mock.patch.object(engine, '_encode_artwork_dither_candidate', return_value=shared), \
             mock.patch.object(engine, '_encode_adaptive_candidate', side_effect=encode), \
             mock.patch.object(engine, '_fit_artwork_gifs', return_value=None) as rescue:
            _, result = engine.process_media(Path('unused.mp4'), 'artwork', 1000, adaptive_fps=True)
        self.assertEqual((result['fps'], result['colors']), (24, 208))
        self.assertEqual(result['palette_mode'], 'adaptive')
        self.assertEqual(rescue.call_count, 2)


    def test_workshop_protect_colors_prefers_per_slice_palettes_then_old_fallback(self):
        meta = dict(width=1920, height=1080, fps=24, duration=1,
                    color_matrix='bt709', color_matrix_reason='test')
        geom = engine.geometry_for('workshop', 632, 356)
        local_ok = ([b'l' * 900] * 5, [900] * 5, geom)
        with mock.patch.object(engine, 'probe_media', return_value=meta), \
             mock.patch.object(engine, '_encode_workshop_local_adaptive_candidate', return_value=local_ok), \
             mock.patch.object(engine, '_encode_adaptive_candidate') as old:
            _, result = engine.process_media(
                Path('unused.mp4'), 'workshop', limit=1000, fps=24, adaptive_fps=True
            )
        old.assert_not_called()
        self.assertEqual(result['palette_scope'], 'per-slice')
        self.assertIn('per slice', result['quality_mode'])

        local_big = ([b'l' * 1100] * 5, [1100] * 5, geom)
        old_ok = ([b'o' * 900] * 5, [900] * 5, geom)
        with mock.patch.object(engine, 'probe_media', return_value=meta), \
             mock.patch.object(engine, '_encode_workshop_local_adaptive_candidate', return_value=local_big), \
             mock.patch.object(engine, '_encode_adaptive_candidate', return_value=old_ok) as old:
            _, result = engine.process_media(
                Path('unused.mp4'), 'workshop', limit=1000, fps=24, adaptive_fps=True
            )
        old.assert_called_once()
        self.assertIsNone(result['palette_scope'])
        self.assertEqual(result['palette_mode'], 'adaptive')

    @unittest.skipUnless(sys.platform == "win32", "bundled gifsicle.exe is Windows-only")
    def test_real_compression_keeps_pixels_clock_and_untouched_companion(self):
        original = animation()
        side = animation()
        # A normal GIF with unoptimized full palettes; the smaller side already fits.
        side = subprocess.run([str(Path(engine.__file__).parent/'bin/gifsicle.exe'), '-O3'],
                              input=side, capture_output=True, check=True).stdout
        result = engine._fit_artwork_gifs([original, side], len(original)-1)
        self.assertIsNotNone(result)
        outputs, losses = result
        self.assertTrue(all(len(b) < len(original)-1 for b in outputs))
        self.assertEqual(decoded(original), decoded(outputs[0]))
        self.assertEqual(side, outputs[1])
        self.assertEqual(losses, [0, 0])

    def test_missing_tool_and_far_over_budget_use_fallback(self):
        with mock.patch.object(Path, 'is_file', return_value=False):
            self.assertIsNone(engine._fit_artwork_gifs([animation()], 1000))
        with mock.patch.object(engine.subprocess, 'run') as run:
            self.assertIsNone(engine._fit_artwork_gifs([animation()], 10))
            run.assert_not_called()

    def test_failure_or_changed_timing_is_rejected(self):
        original = animation()
        for result in [subprocess.TimeoutExpired('gifsicle', 15),
                       subprocess.CompletedProcess([], 0, b'broken', b'')]:
            with self.subTest(result=result), mock.patch.object(engine.subprocess, 'run') as run:
                if isinstance(result, Exception): run.side_effect = result
                else: run.return_value = result
                self.assertIsNone(engine._fit_artwork_gifs([original], len(original)-1))
        changed = animation(delay=80)
        with mock.patch.object(engine.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, changed, b'')):
            self.assertIsNone(engine._fit_artwork_gifs([original+b'padding'*50], len(original)+1))

    def test_failed_search_is_bounded_and_does_not_mutate_input(self):
        original = animation()
        inputs = [original]
        with mock.patch.object(engine.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, original, b'')) as run:
            self.assertIsNone(engine._fit_artwork_gifs(inputs, len(original)-1))
            self.assertEqual(run.call_count, 3)
        self.assertEqual(inputs, [original])


if __name__ == '__main__':
    unittest.main()
