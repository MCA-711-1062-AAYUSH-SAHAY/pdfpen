"""Write strokes into a PDF as standard /Ink annotations.

Uses a PDF "incremental update": the original bytes are copied unchanged and
only the new objects are appended, so large files are never held in memory
and the original text, links and images are not re-encoded.

A stroke is {"tool": "pen"|"mark", "color": [r,g,b], "width": points,
"pts": [[u, v], ...]} where u, v are 0..1 from the top-left of the page as
it is displayed.
"""
import io
import os
import re
import shutil
import time

from pypdf import PdfReader
from pypdf.generic import (ArrayObject, DecodedStreamObject, DictionaryObject,
                           FloatObject, IndirectObject, NameObject,
                           NumberObject, TextStringObject)

MARK_ALPHA = 0.4


class ExportError(Exception):
    pass


def _floats(values):
    return ArrayObject([FloatObject(round(v, 3)) for v in values])


def _to_user_space(page):
    """Return f(u, v) -> PDF user-space (x, y) for this page."""
    crop, media = page.cropbox, page.mediabox
    x0 = max(float(min(crop.left, crop.right)), float(min(media.left, media.right)))
    x1 = min(float(max(crop.left, crop.right)), float(max(media.left, media.right)))
    y0 = max(float(min(crop.bottom, crop.top)), float(min(media.bottom, media.top)))
    y1 = min(float(max(crop.bottom, crop.top)), float(max(media.bottom, media.top)))
    w, h = x1 - x0, y1 - y0
    rot = int(page.get("/Rotate", 0)) % 360
    if rot == 90:
        return lambda u, v: (x0 + v * w, y0 + u * h)
    if rot == 180:
        return lambda u, v: (x1 - u * w, y0 + v * h)
    if rot == 270:
        return lambda u, v: (x1 - v * w, y1 - u * h)
    return lambda u, v: (x0 + u * w, y1 - v * h)


def _ink_annotation(stroke, convert, page_ref, ap_ref, number):
    pts = [convert(u, v) for u, v in stroke["pts"]]
    if len(pts) == 1:  # a single tap becomes a dot
        pts.append((pts[0][0] + 0.01, pts[0][1]))
    width = float(stroke["width"])
    r, g, b = stroke["color"][:3]
    alpha = MARK_ALPHA if stroke["tool"] == "mark" else 1.0
    pad = width / 2 + 1
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    rect = (min(xs) - pad, min(ys) - pad, max(xs) + pad, max(ys) + pad)

    # Appearance stream: what viewers actually paint.
    ops = ["/GS gs", "%.3f %.3f %.3f RG" % (r, g, b), "%.3f w 1 J 1 j" % width,
           "%.3f %.3f m" % pts[0]]
    ops += ["%.3f %.3f l" % p for p in pts[1:]]
    ops.append("S")
    gs = DictionaryObject({NameObject("/Type"): NameObject("/ExtGState"),
                           NameObject("/CA"): FloatObject(alpha),
                           NameObject("/ca"): FloatObject(alpha)})
    if stroke["tool"] == "mark":
        gs[NameObject("/BM")] = NameObject("/Multiply")  # text stays readable
    ap = DecodedStreamObject()
    ap.set_data("\n".join(ops).encode("ascii"))
    ap.update({
        NameObject("/Type"): NameObject("/XObject"),
        NameObject("/Subtype"): NameObject("/Form"),
        NameObject("/BBox"): _floats(rect),
        NameObject("/Resources"): DictionaryObject({
            NameObject("/ExtGState"): DictionaryObject({NameObject("/GS"): gs})}),
    })

    annot = DictionaryObject({
        NameObject("/Type"): NameObject("/Annot"),
        NameObject("/Subtype"): NameObject("/Ink"),
        NameObject("/Rect"): _floats(rect),
        NameObject("/InkList"): ArrayObject([_floats([c for p in pts for c in p])]),
        NameObject("/C"): _floats((r, g, b)),
        NameObject("/CA"): FloatObject(alpha),
        NameObject("/BS"): DictionaryObject({NameObject("/W"): FloatObject(width)}),
        NameObject("/F"): NumberObject(4),  # print the annotation
        NameObject("/P"): page_ref,
        NameObject("/NM"): TextStringObject("pdfpen-%d-%d" % (int(time.time()), number)),
        NameObject("/T"): TextStringObject("PDF Pen"),
        NameObject("/AP"): DictionaryObject({NameObject("/N"): ap_ref}),
    })
    return annot, ap


def _find_startxref(f):
    """Offset of the last cross-reference section, and whether it is a table."""
    f.seek(0, os.SEEK_END)
    size = f.tell()
    f.seek(max(0, size - 4096))
    found = re.findall(rb"startxref\s+(\d+)", f.read())
    if found:
        offset = int(found[-1])
        f.seek(offset)
        head = f.read(32)
        if head.startswith(b"xref"):
            return offset, True
        if re.match(rb"\d+\s+\d+\s+obj", head):
            return offset, False
    raise ExportError("This PDF's internal index is damaged. Open it on a "
                      "computer, re-save it (print to PDF), and try again.")


def _runs(numbers):
    """Group sorted object numbers into consecutive runs."""
    run = [numbers[0]]
    for n in numbers[1:]:
        if n != run[-1] + 1:
            yield run
            run = []
        run.append(n)
    yield run


def export_pdf(source, destination, strokes):
    """strokes: {page_index: [stroke, ...]}"""
    if os.path.exists(destination) and os.path.samefile(source, destination):
        raise ExportError("Choose a new file name; do not overwrite the original.")
    part = destination + ".part"
    try:
        with open(source, "rb") as src:
            _write(source, src, part, strokes)
        os.replace(part, destination)
    finally:
        if os.path.exists(part):
            os.remove(part)


def _write(source, src, part, strokes):
    reader = PdfReader(src, strict=False)
    if reader.is_encrypted:
        raise ExportError("Password-protected / encrypted PDFs are not supported.")
    pages = {int(k): v for k, v in strokes.items() if v}
    if not pages:
        shutil.copyfile(source, part)
        return
    prev, is_table = _find_startxref(src)
    used = [n for gen in reader.xref.values() for n in gen] + list(reader.xref_objStm)
    next_number = max([int(reader.trailer.get("/Size", 0))] + [n + 1 for n in used])

    shutil.copyfile(source, part)
    offsets = {}  # object number -> (offset, generation)
    with open(part, "ab") as out:
        out.write(b"\n")

        def emit(number, generation, obj):
            offsets[number] = (out.tell(), generation)
            out.write(b"%d %d obj\n" % (number, generation))
            obj.write_to_stream(out)
            out.write(b"\nendobj\n")

        count = 0
        for index in sorted(pages):
            page = reader.pages[index]
            ref = page.indirect_reference
            convert = _to_user_space(page)
            annots = page.get("/Annots")
            annots = ArrayObject(list(annots.get_object()) if annots else [])
            for stroke in pages[index]:
                annot_no, ap_no = next_number, next_number + 1
                next_number += 2
                count += 1
                annot, ap = _ink_annotation(
                    stroke, convert, IndirectObject(ref.idnum, ref.generation, reader),
                    IndirectObject(ap_no, 0, reader), count)
                emit(annot_no, 0, annot)
                emit(ap_no, 0, ap)
                annots.append(IndirectObject(annot_no, 0, reader))
            new_page = DictionaryObject(page)
            new_page[NameObject("/Annots")] = annots
            emit(ref.idnum, ref.generation, new_page)

        trailer = DictionaryObject({NameObject("/Prev"): NumberObject(prev)})
        for key in ("/Root", "/Info", "/ID"):
            if key in reader.trailer:
                trailer[NameObject(key)] = reader.trailer.raw_get(key)

        xref_at = out.tell()
        if is_table:
            trailer[NameObject("/Size")] = NumberObject(next_number)
            out.write(b"xref\n")
            for run in _runs(sorted(offsets)):
                out.write(b"%d %d\n" % (run[0], len(run)))
                for n in run:
                    out.write(b"%010d %05d n \n" % offsets[n])
            out.write(b"trailer\n")
            trailer.write_to_stream(out)
        else:  # the file uses cross-reference streams, so append one
            own = next_number
            offsets[own] = (xref_at, 0)
            data, index_array = io.BytesIO(), []
            for run in _runs(sorted(offsets)):
                index_array += [NumberObject(run[0]), NumberObject(len(run))]
                for n in run:
                    offset, generation = offsets[n]
                    data.write(b"\x01" + offset.to_bytes(8, "big")
                               + generation.to_bytes(2, "big"))
            xref = DecodedStreamObject()
            xref.set_data(data.getvalue())
            xref.update(trailer)
            xref.update({
                NameObject("/Type"): NameObject("/XRef"),
                NameObject("/Size"): NumberObject(own + 1),
                NameObject("/W"): ArrayObject([NumberObject(1), NumberObject(8),
                                               NumberObject(2)]),
                NameObject("/Index"): ArrayObject(index_array),
            })
            out.write(b"%d 0 obj\n" % own)
            xref.write_to_stream(out)
            out.write(b"\nendobj")
        out.write(b"\nstartxref\n%d\n%%%%EOF\n" % xref_at)
