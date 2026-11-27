import argparse
import io
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from unittest import mock

from PIL import Image
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'runtime'))
import app
import media_engine as engine


class AuditFixTests(unittest.TestCase):
    def test_transparency_after_opaque_first_frame_survives_export(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'later.gif'
            palette = [0, 0, 0, 255, 0, 0, 0, 0, 255] + [0] * 759
            frames = [Image.new('P', (20, 20), i) for i in (1, 0)]
            for frame in frames:
                frame.putpalette(palette)
            frames[1].paste(2, (0, 0, 10, 20))
            frames[0].save(path, save_all=True, append_images=frames[1:], duration=100,
                           loop=0, transparency=0, disposal=2, optimize=False)
            self.assertTrue(app._inspect_gif(path)['transparent'])
            data, _ = app.process_framed_gif(path, 'single', frame_height=100)
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                raw = archive.read('single.gif')
            with Image.open(io.BytesIO(raw[:-1] + b';')) as image:
                self.assertEqual(image.convert('RGBA').getchannel('A').getextrema()[0], 255)
                image.seek(1)
                self.assertEqual(image.convert('RGBA').getchannel('A').getextrema()[0], 0)

    def test_invalid_numbers_and_canvas_rejected_before_probe(self):
        for value in ('nan', 'inf', '-inf', 'bad'):
            with self.subTest(value=value), self.assertRaises(app.CropError):
                app.Handler._qint({'height': [value]}, 'height')
        for options in ({'zoom': float('nan')}, {'frame_height': 100_000_000}, {'fps': float('inf')}):
            with self.subTest(options=options), mock.patch.object(engine, 'probe_media') as probe:
                with self.assertRaises(engine.MediaError):
                    engine.process_media(Path('unused.mp4'), 'single', **options)
                probe.assert_not_called()
        with self.assertRaises(engine.MediaError):
            engine._canvas_start_size({'width': 10, 'height': 100000}, 'single', 0)

    def test_cli_explicit_transform_does_not_use_legacy(self):
        with tempfile.TemporaryDirectory() as td:
            args = argparse.Namespace(input='test.gif', mode='artwork', limit=5_000_000,
                output=str(Path(td) / 'out.zip'), media=False, height=700, fit='cover',
                zoom=2, panx=0, pany=0, start=1, end=2, fps=24, loop_blend=0, adaptive_fps=False)
            with mock.patch.object(app, '_inspect_gif', return_value={'width': 613, 'transparent': False}), \
                 mock.patch.object(app, 'process_gif') as legacy, \
                 mock.patch.object(app, 'process_media', return_value=(b'zip', {})) as media:
                app.cli_process(args)
                legacy.assert_not_called()
                self.assertEqual(media.call_args.kwargs['frame_height'], 700)
                self.assertEqual(media.call_args.kwargs['fps'], 24)
        self.assertFalse(app._gif_transform_requested())
        self.assertTrue(app._gif_transform_requested(fit='contain'))

    def test_auto_api_honors_gif_framing_and_returns_validation_errors(self):
        server = app.ThreadingHTTPServer(('127.0.0.1', 0), app.Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = f'http://127.0.0.1:{server.server_address[1]}/api/process?filename=test.gif&mode=artwork'
            info = {'width': 613, 'height': 20, 'frame_count': 2, 'transparent': False}
            with mock.patch.object(app, '_inspect_gif', return_value=info), \
                 mock.patch.object(app, '_legacy_gif_subprocess') as legacy, \
                 mock.patch.object(app, '_framed_gif_subprocess', return_value=(b'zip', {})) as framed:
                request = urllib.request.Request(base + '&height=700&zoom=2', data=b'test')
                with urllib.request.urlopen(request) as response:
                    self.assertEqual(response.read(), b'zip')
                legacy.assert_not_called()
                self.assertEqual(framed.call_args.kwargs['frame_height'], 700)
                self.assertEqual(framed.call_args.kwargs['zoom'], 2)
                with self.assertRaises(urllib.error.HTTPError) as error:
                    urllib.request.urlopen(urllib.request.Request(base + '&height=inf', data=b'test'))
                self.assertEqual(error.exception.code, 422)
                error.exception.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_project_migration_preserves_conflicts_and_does_not_resurrect_deleted_imports(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / 'Toolkit'
            old = root / 'runtime/projects'
            release = root / 'releases/SteamShowcaseToolkit_v11_36_Final_Windows/runtime/projects'
            shared = Path(td) / 'UserData/projects'
            for folder in (old, release, shared):
                folder.mkdir(parents=True)
            def project(label):
                manifest = json.dumps({'format': app.PROJECT_FORMAT, 'version': 1,
                    'state': {'sections': [], 'label': label}, 'media': []}).encode()
                return app.PROJECT_MAGIC + len(manifest).to_bytes(4, 'little') + manifest
            a, b, current = project('old'), project('release'), project('current')
            (old / 'Same.sstcollage').write_bytes(a)
            (release / 'Same.sstcollage').write_bytes(b)
            (shared / 'Same.sstcollage').write_bytes(current)
            (old / 'Broken.sstcollage').write_bytes(b'broken')
            with mock.patch.object(app, 'APP_DIR', release.parent), mock.patch.object(app, 'PROJECTS_DIR', shared):
                app._migrate_projects()
                imported = list(shared.glob('*.sstcollage'))
                self.assertEqual({p.read_bytes() for p in imported}, {a, b, current})
                self.assertEqual((old / 'Same.sstcollage').read_bytes(), a)
                self.assertEqual((shared / 'Same.sstcollage').read_bytes(), current)
                next(p for p in imported if p.read_bytes() == a).unlink()
                app._migrate_projects()
                self.assertEqual(len(list(shared.glob('*.sstcollage'))), 2)


if __name__ == '__main__':
    unittest.main()
