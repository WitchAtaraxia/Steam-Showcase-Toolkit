import io
import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'runtime'))
import app


class ExportDeliveryTests(unittest.TestCase):
    def archive(self, files=(('1.gif', b'first'), ('2.gif', b'second'))):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, 'w') as archive:
            for name, data in files:
                archive.writestr(name, data)
        return buffer.getvalue()

    def test_unique_batches_beside_runtime_preserve_previous_results_and_open_folder(self):
        with tempfile.TemporaryDirectory() as td, mock.patch.object(app, 'APP_DIR', Path(td) / 'runtime'), \
             mock.patch.object(app.os, 'startfile', create=True) as open_folder:
            first, opened = app._save_export_folder(self.archive(), '../CON.mp4', 'artwork')
            second, _ = app._save_export_folder(self.archive(), '../CON.mp4', 'artwork')
            self.assertTrue(opened)
            self.assertEqual(first.parent, Path(td) / 'Exports')
            self.assertNotEqual(first, second)
            self.assertEqual({p.name for p in first.iterdir()}, {'1.gif', '2.gif'})
            self.assertEqual((first / '1.gif').read_bytes(), b'first')
            self.assertEqual((second / '2.gif').read_bytes(), b'second')
            open_folder.assert_any_call(str(first))
            open_folder.assert_any_call(str(second))

    def test_unsafe_archives_cannot_write_outside_export_folder(self):
        cases = [[(name, b'bad')] for name in ('../outside.gif', '..\\outside.gif', 'C:outside.gif',
                  'NUL.gif', 'trailing .gif ', 'script.exe', 'folder/image.gif')]
        cases += [[('same.gif', b'a'), ('SAME.GIF', b'b')], [], [('huge.gif', b'x' * (app.STEAM_LIMIT + 1))]]
        with tempfile.TemporaryDirectory() as td, mock.patch.object(app, 'APP_DIR', Path(td) / 'runtime'):
            for files in cases:
                with self.subTest(files=[name for name, _ in files]), self.assertRaises(app.CropError):
                    app._save_export_folder(self.archive(files), 'input.mp4', 'artwork')
            self.assertEqual(list(Path(td).iterdir()), [])

    def test_open_failure_keeps_successfully_saved_files(self):
        with tempfile.TemporaryDirectory() as td, mock.patch.object(app, 'APP_DIR', Path(td) / 'runtime'), \
             mock.patch.object(app.os, 'startfile', side_effect=OSError('Explorer unavailable'), create=True):
            folder, opened = app._save_export_folder(self.archive(), 'input.mp4', 'artwork')
            self.assertFalse(opened)
            self.assertEqual((folder / '1.gif').read_bytes(), b'first')

    def test_disk_failure_removes_only_its_incomplete_batch(self):
        original_open = Path.open

        def fail_second(path, *args, **kwargs):
            if path.name == '2.gif':
                raise OSError('Disk full')
            return original_open(path, *args, **kwargs)

        with tempfile.TemporaryDirectory() as td, mock.patch.object(app, 'APP_DIR', Path(td) / 'runtime'), \
             mock.patch.object(app.os, 'startfile', create=True) as open_folder:
            root = Path(td) / 'Exports'; root.mkdir(); (root / 'keep.txt').write_text('keep')
            with mock.patch.object(Path, 'open', fail_second), self.assertRaisesRegex(app.CropError, 'Download ZIP'):
                app._save_export_folder(self.archive(), 'input.mp4', 'artwork')
            self.assertEqual([p.name for p in root.iterdir()], ['keep.txt'])
            self.assertEqual((root / 'keep.txt').read_text(), 'keep')
            open_folder.assert_not_called()

    def test_api_folder_and_zip_delivery_share_the_existing_encoder(self):
        server = app.ThreadingHTTPServer(('127.0.0.1', 0), app.Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        data = self.archive()
        try:
            with tempfile.TemporaryDirectory() as td, mock.patch.object(app, 'APP_DIR', Path(td) / 'runtime'), \
                 mock.patch.object(app.os, 'startfile', create=True) as open_folder, \
                 mock.patch.object(app, 'process_static_image', return_value=(data, {'output_names':['1.gif','2.gif']})) as encoder:
                base = f'http://127.0.0.1:{server.server_address[1]}/api/process?filename=input.png&mode=artwork'
                with urllib.request.urlopen(urllib.request.Request(base+'&delivery=folder', data=b'upload')) as response:
                    result = json.load(response)
                    self.assertTrue(result['folder_opened'])
                    self.assertEqual((Path(result['folder']) / '2.gif').read_bytes(), b'second')
                    self.assertEqual(result['meta']['output_names'], ['1.gif', '2.gif'])
                for query in ('', '&delivery=zip'):
                    with urllib.request.urlopen(urllib.request.Request(base+query, data=b'upload')) as response:
                        self.assertEqual(response.headers.get_content_type(), 'application/zip')
                        self.assertEqual(response.read(), data)
                with self.assertRaises(urllib.error.HTTPError) as error:
                    urllib.request.urlopen(urllib.request.Request(base+'&delivery=elsewhere', data=b'upload'))
                self.assertEqual(error.exception.code, 400); error.exception.close()
                self.assertEqual(encoder.call_count, 3)
                self.assertEqual(open_folder.call_count, 1)
                self.assertEqual(len(list((Path(td) / 'Exports').iterdir())), 1)
        finally:
            server.shutdown(); server.server_close()


if __name__ == '__main__':
    unittest.main()
