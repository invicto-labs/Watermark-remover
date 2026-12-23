"""Synthetic stamps, never customer scans or field values."""
from pathlib import Path
import tempfile
import unittest
import zlib

import numpy as np
import pikepdf

from clearpage.pdf.pdf_overlays import recorder_ranges
from clearpage.presets import cole_preview, recorder_pixels as pixels, recorder_scans as scans


def add_scan(doc, image, bands=1):
    page = doc.add_blank_page(page_size=(612, 792))
    objects = pikepdf.Dictionary()
    commands = []
    for i, row in enumerate(np.vsplit(image, bands)):
        stream = doc.make_stream(zlib.compress(row.tobytes()))
        stream.update(pikepdf.Dictionary(Type=pikepdf.Name.XObject, Subtype=pikepdf.Name.Image,
                                        Width=row.shape[1], Height=row.shape[0], BitsPerComponent=8,
                                        ColorSpace=pikepdf.Name.DeviceGray, Filter=pikepdf.Name.FlateDecode))
        objects[f'/Im{i}'] = stream
        commands.append(f'q 612 0 0 {792//bands} 0 {792-(i+1)*792//bands} cm /Im{i} Do Q')
    page.Resources = pikepdf.Dictionary(XObject=objects)
    page.Contents = doc.make_stream(' '.join(commands).encode())
    return page


class RecorderTests(unittest.TestCase):
    def test_screen_layouts_and_rejection(self):
        for key, shape, offset in [('upper', (3312, 2540), (0, 0)),
                                   ('copy', (3312, 2540), (430, 1700)),
                                   ('essex2200', (2200, 1700), (0, 0))]:
            with self.subTest(key=key):
                source = np.full(shape, 255, 'uint8')
                y, x = np.nonzero(pixels.mask(key))
                y, x = y + offset[1], x + offset[0]
                source[y, x] = 0
                row = int(np.median(y))
                source[row:row+3] = 0
                result = pixels.screened(source, (key, *offset))
                self.assertLess(np.count_nonzero(result == 0), source.shape[1]*3 + len(y)*.05)
                self.assertTrue(np.all(result[row:row+3] == 0))
                self.assertIsNone(pixels.screened(np.zeros_like(source), (key, *offset)))
                self.assertIsNone(pixels.screened(result, (key, *offset)))

    def test_tiled_export_and_cancellation(self):
        with tempfile.TemporaryDirectory() as root:
            source, output = Path(root)/'input.pdf', Path(root)/'out.pdf'
            ink = pixels.mask('somerset')
            gray = np.where(ink, 0, 255).astype('uint8')
            gray[900:904, :] = 0
            with pikepdf.new() as doc:
                add_scan(doc, gray, 2)
                add_scan(doc, gray, 2)
                doc.save(source)
            profile = scans.PROFILES['somerset_outline']
            self.assertEqual(scans.suggested(source, 0), profile.method)
            preview, result = profile.prepare(source, 0, root)
            self.assertTrue(result['matched'])
            self.assertGreater(result['changed'], ink.sum()*.80)
            with self.assertRaises(InterruptedError):
                profile.prepare(source, 0, root, lambda: True)
            with self.assertRaises(InterruptedError):
                profile.write_clean(source, output, {0}, root, lambda: True)
            self.assertFalse(output.exists())
            profile.write_clean(source, output, {0}, root)
            with pikepdf.open(output) as d, pikepdf.open(preview) as cached:
                def image(page):
                    return np.vstack([scans.decode(o) for _, o in scans.strips(page)])
                np.testing.assert_array_equal(image(d.pages[0]), image(cached.pages[0]))
                np.testing.assert_array_equal(image(d.pages[1]), gray)
                self.assertFalse(image(d.pages[0])[900:904].any())

    def test_horizontal_and_unrelated_gray_content(self):
        stamp = pixels.mask('horizontal')[:, :465]
        gray = np.full(stamp.shape, 255, 'uint8')
        gray[stamp] = 205
        gray[270:275, :] = 0
        gray[55:60, :] = 205
        result = pixels.horizontal(gray)
        self.assertEqual(result[260:270].max(), 255)
        self.assertTrue(np.all(result[stamp & (gray > 0)] == 255))
        self.assertFalse(result[270:275].any())
        np.testing.assert_array_equal(result[:200], gray[:200])
        self.assertIsNone(pixels.horizontal(np.roll(gray, 60, axis=0)))
        self.assertIsNone(pixels.rensselaer(np.full((1162, 894), 160, 'uint8')))
        self.assertIsNone(pixels.grayson(np.full((2200, 1700), 205, 'uint8')))

    def test_compact_cole(self):
        for height in (994, 995, 996, 1008):
            stamp = cole_preview.stamp((770, height))
            self.assertTrue(cole_preview.matches(stamp))
            self.assertFalse(cole_preview.matches(np.roll(stamp, 14, axis=1)))
            self.assertFalse(cole_preview.matches(cole_preview.restore(stamp)))

    def test_diagonal_recorder_suffix_preserves_header(self):
        resources = {'/XObject': {'/I': {'/Subtype': '/Image'}},
                     '/Font': {'/F': {'/BaseFont': '/Calibri-Bold', '/Encoding': '/WinAnsiEncoding'}},
                     '/ExtGState': {'/State': {'/ca': .35}}}
        ops = [(['/I'], b'Do'), (['Book'], b'Tj'), ([], b'q'), (['/State'], b'gs'),
               ([], b'BT'), ([.25098]*3, b'rg'), (['/F', 159], b'Tf'),
               ([.6, .8, -.8, .6, 85, 126], b'Tm'), (['UNOFFICIAL'], b'Tj'),
               ([1, 0, 0, 1, 0, 0], b'Tm'), ([], b'ET'), ([], b'Q')]
        self.assertEqual(recorder_ranges(ops, resources)[0][:2], (2, 12))
        ops[8] = (['OFFICIAL'], b'Tj')
        self.assertFalse(recorder_ranges(ops, resources))

    def test_tiled_grayson_tones_and_color_guard(self):
        glyphs = np.full((256, 415), 206, 'uint8')
        glyphs[80:99, 32:366] = 135
        source = np.tile(glyphs, (9, 5))[:2200, :1700]
        source[101:106, :] = 30
        np.testing.assert_array_equal(pixels.grayson(source), (source > 80).astype('uint8')*255)
        source[0, 0] = 90
        self.assertIsNone(pixels.grayson(source))

    def test_bergen_only_cleans_diagonal_clusters(self):
        page = np.full((3312, 2560), 255, 'uint8')
        x = np.arange(50, 2450, 3)
        y = np.rint(.831*x + 604).astype(int)
        page[y, x] = page[y+1, x] = page[y+1, x+1] = 0
        page[90:94] = 0
        page[10, 50] = 0
        result = pixels.bergen(page)
        self.assertTrue(np.all(result[y, x] == 255))
        np.testing.assert_array_equal(page[:100], result[:100])
        self.assertIsNone(pixels.bergen(np.flipud(page)))

    def test_suggestions_and_preview_share_the_profile(self):
        import app
        gray = np.where(pixels.mask('horizontal')[:, :465], 205, 255).astype('uint8')
        with tempfile.TemporaryDirectory() as root, pikepdf.new() as doc:
            add_scan(doc, gray)
            source = Path(root)/'test.pdf'
            doc.save(source)
            client = app.app.test_client()
            headers = {'X-ClearPage': 'local', 'X-Filename': 'test.pdf'}
            response = client.post('/api/upload', data=source.read_bytes(), headers=headers)
            self.assertEqual(response.status_code, 200, response.json)
            key = response.json['id']
            try:
                items = client.get('/api/suggestions/'+key).json['items']
                self.assertEqual(items[0]['method'], 'horizontal_not_valid')
                preview = client.post('/api/preview/'+key, headers=headers,
                                      json={'page': 0, 'method': items[0]['method']})
                self.assertEqual(preview.status_code, 200, preview.json)
                self.assertTrue(preview.json['matched'])
            finally:
                client.post('/api/clear/'+key, json={}, headers=headers)

    def test_green_path_requires_stamp_signature(self):
        resources = {'/XObject': {'/I0': {'/Subtype': '/Image'}},
                     '/ExtGState': {'/GS1': {'/CA': .392157}, '/GS2': {'/ca': .392157}}}
        head = [([], b'q'), ([], b'q'), ([0]*3, b'rg'), (['/GS0'], b'gs'), ([], b'q'),
                ([612, 0, 0, 792, 0, 0], b'cm'), (['/I0'], b'Do'), ([], b'Q'),
                ([0, .502, 0], b'RG'), (['/GS1'], b'gs'), ([0, .502, 0], b'rg'), (['/GS2'], b'gs')]
        path = [([-242.5469, 38.1875], b'm')] + [([n, 3], b'l') for n in range(110)] + [([], b'h')]
        end = [([], op) for op in (b'B*', b'q', b'Q', b'Q', b'Q', b'BT', b'ET')]
        self.assertEqual(recorder_ranges(head + path + end, resources)[0][:2], (12, 125))
        self.assertFalse(recorder_ranges(head + [([1, 2], b'm')] + path[1:] + end, resources))
        self.assertFalse(recorder_ranges(head + path + [([], b'Do')] + end, resources))
