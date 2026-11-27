import io
import json
from pathlib import Path
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'runtime'))
import app


class UpdateTests(unittest.TestCase):
    def tearDown(self):
        app.check_for_update.cache_clear()

    def check(self, payload):
        with mock.patch.object(app.urllib.request, 'urlopen', return_value=io.BytesIO(json.dumps(payload).encode())) as fetch:
            result = app.check_for_update()
            self.assertEqual(app.check_for_update(), result)
            fetch.assert_called_once()
            self.assertEqual(fetch.call_args.kwargs['timeout'], 3)
            return result

    def test_new_stable_release(self):
        result = self.check({'tag_name':'v2.0','html_url':'https://untrusted.example/'})
        self.assertEqual(result, {'update':{'version':'2.0','url':app.RELEASES_URL+'/tag/v2.0'}})

    def test_equal_old_preview_and_invalid_releases_are_ignored(self):
        for payload in ({'tag_name':'v1.1.0'}, {'tag_name':'v1.0'}, {'tag_name':'v2.0','draft':True},
                        {'tag_name':'v2.0','prerelease':True}, {'tag_name':'v2.0-beta'}, {'tag_name':'../../bad'}, [], None):
            with self.subTest(payload=payload):
                app.check_for_update.cache_clear()
                self.assertEqual(self.check(payload), {'update':None})

    def test_numeric_version_order(self):
        self.assertGreater(app._release_version('v1.10'), app._release_version('1.2'))
        self.assertEqual(app._release_version('1.1'), app._release_version('v1.1.0'))

    def test_offline_failure_is_quiet_and_cached(self):
        with mock.patch.object(app.urllib.request, 'urlopen', side_effect=TimeoutError) as fetch:
            self.assertEqual(app.check_for_update(), {'update':None})
            self.assertEqual(app.check_for_update(), {'update':None})
            fetch.assert_called_once()

    def test_bad_or_oversized_response_is_quiet(self):
        for raw in (b'not json', b'\xff', b' ' * (256 * 1024 + 1)):
            app.check_for_update.cache_clear()
            with mock.patch.object(app.urllib.request, 'urlopen', return_value=io.BytesIO(raw)):
                self.assertEqual(app.check_for_update(), {'update':None})


if __name__ == '__main__':
    unittest.main()
