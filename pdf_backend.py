"""Page rendering. Android: built-in PdfRenderer. Laptop: pypdfium2.

Only the requested page (or the visible part of it) is ever rasterised, so
memory use does not grow with the size of the PDF.

All methods must be called from ONE thread (the app's worker thread).
"""
import os

from kivy.utils import platform


class DesktopBackend:
    def __init__(self, cache_dir):
        import pypdfium2
        self._pdfium = pypdfium2
        self._doc = None

    def open(self, path):
        doc = self._pdfium.PdfDocument(path)
        self.close()
        self._doc = doc
        return len(doc)

    def page_size(self, index):
        """(width, height) in PDF points, as displayed (rotation applied)."""
        page = self._doc[index]
        try:
            return page.get_size()
        finally:
            page.close()

    def render(self, index, scale, x, y, w, h):
        """Render the w*h pixel window at (x, y) from the page's top-left."""
        page = self._doc[index]
        try:
            pw, ph = page.get_size()
            crop = (x / scale, max(0, ph - (y + h) / scale),
                    max(0, pw - (x + w) / scale), y / scale)
            bmp = page.render(scale=scale, crop=crop, rev_byteorder=True,
                              prefer_bgrx=True, maybe_alpha=False)
            data, stride = bytes(bmp.buffer), bmp.stride
            bw, bh = bmp.width, bmp.height
            bmp.close()
        finally:
            page.close()
        if stride != bw * 4:
            data = b"".join(data[r * stride:r * stride + bw * 4] for r in range(bh))
        return ("raw", bw, bh, data)

    def close(self):
        if self._doc is not None:
            self._doc.close()
            self._doc = None


class AndroidBackend:
    def __init__(self, cache_dir):
        from jnius import autoclass
        self.File = autoclass("java.io.File")
        self.FileOutputStream = autoclass("java.io.FileOutputStream")
        self.PFD = autoclass("android.os.ParcelFileDescriptor")
        self.PdfRenderer = autoclass("android.graphics.pdf.PdfRenderer")
        self.Bitmap = autoclass("android.graphics.Bitmap")
        self.Config = autoclass("android.graphics.Bitmap$Config")
        self.Format = autoclass("android.graphics.Bitmap$CompressFormat")
        self.Matrix = autoclass("android.graphics.Matrix")
        self.Canvas = autoclass("android.graphics.Canvas")
        self._renderer = None
        self._cache = cache_dir
        self._serial = 0

    def open(self, path):
        fd = self.PFD.open(self.File(path), 0x10000000)  # MODE_READ_ONLY
        renderer = self.PdfRenderer(fd)  # raises for password-protected files
        self.close()
        self._renderer = renderer
        return renderer.getPageCount()

    def page_size(self, index):
        page = self._renderer.openPage(index)
        try:
            return float(page.getWidth()), float(page.getHeight())
        finally:
            page.close()

    def render(self, index, scale, x, y, w, h):
        bitmap = self.Bitmap.createBitmap(w, h, self.Config.ARGB_8888)
        # White background. Not bitmap.eraseColor(-1): that is overloaded, and
        # pyjnius can pick the 64-bit colour version, which rejects -1.
        self.Canvas(bitmap).drawARGB(255, 255, 255, 255)
        matrix = self.Matrix()
        matrix.setScale(scale, scale)
        matrix.postTranslate(-x, -y)
        page = self._renderer.openPage(index)
        try:
            page.render(bitmap, None, matrix, 1)  # RENDER_MODE_FOR_DISPLAY
        finally:
            page.close()
        # A temporary JPEG is much faster than copying pixels through pyjnius.
        self._serial += 1
        path = os.path.join(self._cache, "tile_%d.jpg" % self._serial)
        out = self.FileOutputStream(path)
        bitmap.compress(self.Format.JPEG, 92, out)
        out.close()
        bitmap.recycle()
        return ("file", path)

    def close(self):
        if self._renderer is not None:
            self._renderer.close()  # also closes the file descriptor
            self._renderer = None


def create_backend(cache_dir):
    cls = AndroidBackend if platform == "android" else DesktopBackend
    return cls(cache_dir)
