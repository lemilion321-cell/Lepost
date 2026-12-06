import unittest

from app.main import STATIC_DIR, app, favicon


class FaviconTests(unittest.TestCase):
    def test_favicon_files_are_images_and_linked_from_homepage(self):
        self.assertIn('/static/favicon-48.png', (STATIC_DIR / 'index.html').read_text())
        self.assertTrue(any(getattr(route, 'path', '') == '/favicon.ico' for route in app.routes))
        self.assertEqual(favicon().media_type, 'image/x-icon')
        for name, signature in (('favicon.ico', b'\x00\x00\x01\x00'),
                                ('favicon-48.png', b'\x89PNG\r\n\x1a\n'),
                                ('favicon-192.png', b'\x89PNG\r\n\x1a\n')):
            with self.subTest(name=name):
                self.assertTrue((STATIC_DIR / name).read_bytes().startswith(signature))
