"""Native PDF adapters for single-image and vertically tiled recorder scans."""
from dataclasses import dataclass
import json
from pathlib import Path
import zlib

import numpy as np
import pikepdf

from clearpage.presets import recorder_pixels as pixels
from clearpage.presets.henry_red import save
from clearpage.presets.hocking_outline import replace_resource


def candidates(width, height, bits, count):
    if bits == 1 and count == 1:
        if (width, height) in pixels.SCREENS:
            yield 'essex_copy', pixels.screened, pixels.SCREENS[width, height]
        if 2480 <= width <= 2700 and 3250 <= height <= 4700:
            yield 'small_copy', pixels.screened, ('copy', 430, 1700)
            yield 'upper_copy', pixels.screened, ('upper', 0, 0)
            yield 'marion_outline', pixels.outlined, ('marion', 'marion_legal')
        if (width, height) == (1696, 2800):
            yield 'marion_outline', pixels.outlined, ('marion_short',)
    if bits == 1 and (width, height) == (1728, 2160):
        yield 'marion_outline', pixels.outlined, ('marion_strips',)
    if bits == 8:
        if width == 1728 and height in (2160, 2752):
            yield 'somerset_outline', pixels.outlined, ('somerset', 'somerset_long')
        if width == 2560 and height in (3312, 4336):
            yield 'bergen_dots', pixels.bergen, None
        if count == 1:
            if (width, height) == (465, 600):
                yield 'horizontal_not_valid', pixels.horizontal, None
            if width in (894, 1549) and 1 <= height/width <= 1.75:
                yield 'rensselaer_copy', pixels.rensselaer, None
            if 1680 <= width <= 1700 and 2180 <= height <= 2800:
                yield 'grayson_clerk', pixels.grayson, None


def strips(page):
    objects = page.Resources.get('/XObject', {})
    if not 1 <= len(objects) <= 6:
        return []
    names = [str(args[0]) for args, op in pikepdf.parse_content_stream(page) if str(op) == 'Do']
    if len(names) != len(objects) or set(names) != set(objects.keys()):
        return []
    result = []
    for name in names:
        image = objects[name]
        if image.get('/Subtype') != '/Image' or any(
                k in image for k in ('/Mask', '/ImageMask', '/Decode', '/SMaskInData')):
            return []
        codec = image.get('/Filter')
        if isinstance(codec, pikepdf.Array) and len(codec) == 1:
            codec = codec[0]
        if str(codec) not in ('/FlateDecode', '/DCTDecode', '/CCITTFaxDecode'):
            return []
        if not (0 < image.get('/Width', 0) <= 2700 and 0 < image.get('/Height', 0) <= 4700):
            return []
        result.append((name, image))
    if len({(o.Width, o.get('/BitsPerComponent')) for _, o in result}) != 1:
        return []
    return result


def decode(image):
    if '/SMask' in image:
        alpha = image.SMask
        if (alpha.get('/ColorSpace') != '/DeviceGray' or alpha.get('/BitsPerComponent') != 8
                or (alpha.get('/Width'), alpha.get('/Height')) != (image.Width, image.Height)
                or '/Decode' in alpha or alpha.read_bytes() != b'\xff' * (image.Width*image.Height)):
            return None
    with pikepdf.PdfImage(image).as_pil_image(apply_mask=False) as im:
        if im.size != (image.Width, image.Height):
            return None
        if image.BitsPerComponent == 1:
            color = image.get('/ColorSpace')
            if isinstance(color, pikepdf.Array):
                if len(color) != 4 or color[0] != '/Indexed' or color[2] != 1:
                    return None
                palette = color[3].read_bytes() if isinstance(color[3], pikepdf.Stream) else bytes(color[3])
                if palette not in (b'\xff'*3 + b'\0'*3, b'\0'*3 + b'\xff'*3):
                    return None
                # pikepdf exposes fax bits without applying the Indexed palette.
                if im.mode == '1' and palette[0] == 255:
                    return 255 - np.array(im.convert('L'))
            elif color != '/DeviceGray':
                return None
            return np.array(im.convert('L'))
        if im.mode == 'RGB':
            rgb = np.asarray(im)
            if any(np.max(np.abs(rgb[:, :, 0].astype('int16') - rgb[:, :, c])) > 1 for c in (1, 2)):
                return None
        elif im.mode != 'L':
            return None
        return np.array(im.convert('L'))


def match(page, requested=None, cancelled=lambda: False):
    parts = strips(page)
    if not parts:
        return None
    first = parts[0][1]
    choices = list(candidates(first.Width, sum(o.Height for _, o in parts),
                              first.get('/BitsPerComponent'), len(parts)))
    gray = None
    for method, cleaner, param in choices:
        if requested and method != requested:
            continue
        if cancelled():
            raise InterruptedError('Cancelled')
        if gray is None:
            bands = [decode(o) for _, o in parts]
            if any(b is None for b in bands):
                return None
            gray = np.vstack(bands)
        cleaned = cleaner(gray) if param is None else cleaner(gray, param)
        if cleaned is not None:
            changed = int(np.count_nonzero(gray != cleaned))
            if changed:
                return method, cleaned, changed
    return None


def suggested(source, index):
    with pikepdf.open(source) as doc:
        result = match(doc.pages[index])
        return result[0] if result else None


def replace_strips(doc, page, gray):
    y = 0
    for name, original in strips(page):
        band = gray[y:y+original.Height]
        y += original.Height
        bits = int(original.BitsPerComponent)
        data = np.packbits(band != 0, axis=1) if bits == 1 else band
        image = doc.make_stream(zlib.compress(data.tobytes()))
        for key in ('/Type', '/Subtype', '/Width', '/Height', '/Interpolate', '/Intent'):
            if key in original:
                image[key] = original[key]
        image.ColorSpace = pikepdf.Name.DeviceGray
        image.BitsPerComponent = bits
        image.Filter = pikepdf.Name.FlateDecode
        replace_resource(page, name, image)
    if y != len(gray):
        raise ValueError('The scan layout changed during preview.')
    if '/Thumb' in page.obj:
        del page.obj['/Thumb']


@dataclass(frozen=True)
class Profile:
    method: str

    def cached(self, directory, index):
        return Path(directory) / f'{index}-{self.method}-v1.pdf'

    def prepare(self, source, index, directory, cancelled=lambda: False):
        if cancelled():
            raise InterruptedError('Cancelled')
        path = self.cached(directory, index)
        meta = path.with_suffix('.json')
        if path.exists() and meta.exists():
            return path, json.loads(meta.read_text())
        with pikepdf.open(source) as doc, pikepdf.new() as preview:
            page = doc.pages[index]
            result = match(page, self.method, cancelled)
            preview.pages.append(page)
            if result:
                replace_strips(preview, preview.pages[0], result[1])
            save(preview, path, cancelled)
        details = dict(scan_pattern=True, matched=bool(result), changed=result[2] if result else 0,
                       protected=0, reviewed=False, uncertain=bool(result), confidence=None,
                       pattern_note='Review fine strokes and signatures at crossings.' if result
                       else 'No matching recorder stamp detected. Original retained.')
        meta.write_text(json.dumps(details))
        return path, details

    def write_clean(self, source, target, keep, directory, cancelled=lambda: False):
        with pikepdf.open(source) as doc:
            for index in keep:
                if cancelled():
                    raise InterruptedError('Cancelled')
                path = self.cached(directory, index)
                if not json.loads(path.with_suffix('.json').read_text())['changed']:
                    continue
                with pikepdf.open(path) as preview:
                    page = doc.pages[index]
                    current = strips(page)
                    reviewed = strips(preview.pages[0])
                    def layout(entries):
                        return [(name, obj.Width, obj.Height) for name, obj in entries]
                    if not current or layout(current) != layout(reviewed):
                        raise ValueError('Preview no longer matches this page. Process it again.')
                    for name, obj in reviewed:
                        replace_resource(page, name, doc.copy_foreign(obj))
                    if '/Thumb' in page.obj:
                        del page.obj['/Thumb']
            save(doc, target, cancelled)


METHODS = ('essex_copy', 'small_copy', 'upper_copy', 'marion_outline', 'somerset_outline',
           'bergen_dots', 'horizontal_not_valid', 'rensselaer_copy', 'grayson_clerk')
PROFILES = {method: Profile(method) for method in METHODS}
