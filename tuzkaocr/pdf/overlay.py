from __future__ import annotations

import ctypes
import tempfile
import time
from pathlib import Path

from .reader import PDFIUM_LOCK
from .writer import write_pdf


class PdfOverlayError(RuntimeError):
    pass


def _matrix_for_display_page(crop, rotation):
    left, bottom, right, top = map(float, crop)
    width = right - left
    height = top - bottom
    if rotation == 90:
        return 0.0, 1.0, -1.0, 0.0, left + width, bottom
    if rotation == 180:
        return -1.0, 0.0, 0.0, -1.0, left + width, bottom + height
    if rotation == 270:
        return 0.0, -1.0, 1.0, 0.0, left, bottom + height
    return 1.0, 0.0, 0.0, 1.0, left, bottom


def _save_copy(document, out_path):
    import pypdfium2.raw as pdfium_c

    callback_type = dict(pdfium_c.FPDF_FILEWRITE._fields_)["WriteBlock"]
    output = Path(out_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("wb") as stream:
        def write_block(_, data, size):
            try:
                stream.write(ctypes.string_at(data, size))
                return 1
            except OSError:
                return 0

        callback = callback_type(write_block)
        writer = pdfium_c.FPDF_FILEWRITE()
        writer.version = 1
        writer.WriteBlock = callback
        if not pdfium_c.FPDF_SaveAsCopy(document.raw, ctypes.byref(writer), 0):
            raise PdfOverlayError(f"PDFium could not save modified PDF: {output}")


def _invisible_text_only(form, pdfium_c):
    total = 0
    for index in range(pdfium_c.FPDFFormObj_CountObjects(form)):
        obj = pdfium_c.FPDFFormObj_GetObject(form, index)
        kind = pdfium_c.FPDFPageObj_GetType(obj)
        if kind == pdfium_c.FPDF_PAGEOBJ_FORM:
            nested = _invisible_text_only(obj, pdfium_c)
            if nested is None:
                return None
            total += nested
        elif (kind == pdfium_c.FPDF_PAGEOBJ_TEXT
              and pdfium_c.FPDFTextObj_GetTextRenderMode(obj) == pdfium_c.FPDF_TEXTRENDERMODE_INVISIBLE):
            total += 1
        else:
            return None
    return total


def _remove_hidden_text(page, pdfium_c):
    removed = 0
    kept = 0
    count = pdfium_c.FPDFPage_CountObjects(page.raw)
    candidates = []
    invisible_positions = []
    objects = [pdfium_c.FPDFPage_GetObject(page.raw, index) for index in range(count)]
    hidden_forms = []
    for obj in objects:
        if pdfium_c.FPDFPageObj_GetType(obj) == pdfium_c.FPDF_PAGEOBJ_FORM:
            hidden = _invisible_text_only(obj, pdfium_c)
            if hidden:
                hidden_forms.append((obj, hidden))
    for obj, hidden in hidden_forms:
        if not pdfium_c.FPDFPage_RemoveObject(page.raw, obj):
            raise PdfOverlayError("PDFium could not remove an invisible text layer")
        pdfium_c.FPDFPageObj_Destroy(obj)
        removed += hidden
    if hidden_forms:
        count = pdfium_c.FPDFPage_CountObjects(page.raw)
        objects = [pdfium_c.FPDFPage_GetObject(page.raw, index) for index in range(count)]
    image_bounds = {}
    for index, obj in enumerate(objects):
        if pdfium_c.FPDFPageObj_GetType(obj) != pdfium_c.FPDF_PAGEOBJ_IMAGE:
            continue
        bounds = [ctypes.c_float() for _ in range(4)]
        if pdfium_c.FPDFPageObj_GetBounds(obj, *[ctypes.byref(value) for value in bounds]):
            image_bounds[index] = tuple(value.value for value in bounds)
    for index in range(count):
        obj = objects[index]
        if pdfium_c.FPDFPageObj_GetType(obj) != pdfium_c.FPDF_PAGEOBJ_TEXT:
            continue
        mode = pdfium_c.FPDFTextObj_GetTextRenderMode(obj)
        if mode == pdfium_c.FPDF_TEXTRENDERMODE_INVISIBLE:
            invisible_positions.append((index, obj))
        elif mode == pdfium_c.FPDF_TEXTRENDERMODE_FILL:
            bounds = [ctypes.c_float() for _ in range(4)]
            if not pdfium_c.FPDFPageObj_GetBounds(obj, *[ctypes.byref(value) for value in bounds]):
                kept += 1
                continue
            text_bounds = tuple(value.value for value in bounds)
            covered = any(
                image_bounds[image_index][0] <= text_bounds[0]
                and image_bounds[image_index][1] <= text_bounds[1]
                and image_bounds[image_index][2] >= text_bounds[2]
                and image_bounds[image_index][3] >= text_bounds[3]
                for image_index in range(index + 1, count)
                if image_index in image_bounds
            )
            if covered:
                candidates.append((index, obj))
            else:
                kept += 1
        else:
            kept += 1
    for _, obj in reversed(invisible_positions):
        if not pdfium_c.FPDFPage_RemoveObject(page.raw, obj):
            raise PdfOverlayError("PDFium could not remove an invisible text object")
        pdfium_c.FPDFPageObj_Destroy(obj)
        removed += 1
    if candidates:
        bitmap = page.render(scale=150 / 72)
        try:
            baseline = bitmap.to_numpy().copy()
        finally:
            bitmap.close()
        for _, obj in reversed(candidates):
            if not pdfium_c.FPDFPage_RemoveObject(page.raw, obj):
                raise PdfOverlayError("PDFium could not inspect a text object")
        bitmap = page.render(scale=150 / 72)
        try:
            rendered = bitmap.to_numpy().copy()
        finally:
            bitmap.close()
        if baseline.shape == rendered.shape and (baseline == rendered).all():
            for _, obj in candidates:
                pdfium_c.FPDFPageObj_Destroy(obj)
            removed += len(candidates)
        else:
            invisible_indexes = [index for index, _ in invisible_positions]
            for index, obj in candidates:
                insert_at = index - sum(hidden_index < index for hidden_index in invisible_indexes)
                if not pdfium_c.FPDFPage_InsertObjectAtIndex(page.raw, obj, insert_at):
                    raise PdfOverlayError("PDFium could not restore a visible text object")
            bitmap = page.render(scale=150 / 72)
            try:
                baseline = bitmap.to_numpy().copy()
            finally:
                bitmap.close()
            removed_indexes = []
            for index, obj in candidates:
                hidden_before = sum(hidden_index < index for hidden_index in invisible_indexes)
                removed_before = sum(candidate_index < index for candidate_index in removed_indexes)
                current_index = index - hidden_before - removed_before
                if not pdfium_c.FPDFPage_RemoveObject(page.raw, obj):
                    raise PdfOverlayError("PDFium could not inspect a text object")
                bitmap = page.render(scale=150 / 72)
                try:
                    rendered = bitmap.to_numpy().copy()
                finally:
                    bitmap.close()
                if baseline.shape == rendered.shape and (baseline == rendered).all():
                    pdfium_c.FPDFPageObj_Destroy(obj)
                    removed_indexes.append(index)
                    removed += 1
                else:
                    if not pdfium_c.FPDFPage_InsertObjectAtIndex(page.raw, obj, current_index):
                        raise PdfOverlayError("PDFium could not restore a visible text object")
                    kept += 1
    return removed, kept


def write_overlay_pdf(source_path, page_payloads, out_path, *, lossless=False, jpeg_quality=90,
                      progress_name=None):
    try:
        import pypdfium2 as pdfium
        import pypdfium2.raw as pdfium_c
    except ImportError as exc:
        raise PdfOverlayError("PDF overlay requires pypdfium2") from exc

    pages = list(page_payloads)
    if not pages:
        raise ValueError("At least one OCR page is required for a PDF overlay")
    for page in pages:
        if "page_number" not in page or "size_pt" not in page or "alto" not in page:
            raise ValueError("Overlay pages require page_number, size_pt, and alto")

    with tempfile.TemporaryDirectory(prefix="tuzka_pdf_overlay_") as temporary_dir:
        overlay_path = Path(temporary_dir) / "text.pdf"
        write_pdf(pages, overlay_path, lossless=lossless, jpeg_quality=jpeg_quality, include_images=False)
        with PDFIUM_LOCK:
            source = pdfium.PdfDocument(str(source_path))
            overlay = None
            xobjects = []
            try:
                overlay = pdfium.PdfDocument(str(overlay_path))
                if len(overlay) != len(pages):
                    raise PdfOverlayError("Text overlay page count does not match OCR page count")
                page_indexes = {int(item["page_number"]) - 1: index for index, item in enumerate(pages)}
                results = []
                started = time.monotonic()
                for progress_index, (source_index, overlay_index) in enumerate(page_indexes.items(), 1):
                    if source_index < 0 or source_index >= len(source):
                        raise PdfOverlayError(f"OCR page number is outside the source PDF: {source_index + 1}")
                    source_page = source.get_page(source_index)
                    try:
                        removed, kept = _remove_hidden_text(source_page, pdfium_c)
                        xobject = pdfium_c.FPDF_NewXObjectFromPage(source.raw, overlay.raw, overlay_index)
                        if not xobject:
                            raise PdfOverlayError(f"PDFium could not import the text overlay for page {source_index + 1}")
                        xobjects.append(xobject)
                        form = pdfium_c.FPDF_NewFormObjectFromXObject(xobject)
                        if not form:
                            raise PdfOverlayError(f"PDFium could not create the text form for page {source_index + 1}")
                        crop = tuple(float(value) for value in source_page.get_cropbox())
                        rotation = int(source_page.get_rotation()) % 360
                        transform = _matrix_for_display_page(crop, rotation)
                        matrix = pdfium_c.FS_MATRIX()
                        matrix.a, matrix.b, matrix.c, matrix.d, matrix.e, matrix.f = transform
                        if not pdfium_c.FPDFPageObj_SetMatrix(form, matrix):
                            pdfium_c.FPDFPageObj_Destroy(form)
                            raise PdfOverlayError(f"PDFium could not position the text overlay for page {source_index + 1}")
                        if not pdfium_c.FPDFPage_InsertObject(source_page.raw, form):
                            pdfium_c.FPDFPageObj_Destroy(form)
                            raise PdfOverlayError(f"PDFium could not add the text overlay for page {source_index + 1}")
                        if not pdfium_c.FPDFPage_GenerateContent(source_page.raw):
                            raise PdfOverlayError(f"PDFium could not generate page content for page {source_index + 1}")
                        results.append({
                            "page_number": source_index + 1,
                            "invisible_text_removed": removed,
                            "visible_text_kept": kept,
                        })
                    finally:
                        source_page.close()
                    if progress_name is not None:
                        elapsed = time.monotonic() - started
                        eta = elapsed / progress_index * (len(page_indexes) - progress_index)
                        print(f"[{progress_index}/{len(page_indexes)}] overlay {progress_name} "
                              f"page {source_index + 1} removed={removed} kept={kept} "
                              f"ETA {int(eta // 3600):02d}:{int(eta % 3600 // 60):02d}:"
                              f"{int(eta % 60):02d}", flush=True)
                _save_copy(source, out_path)
            finally:
                for xobject in xobjects:
                    pdfium_c.FPDF_CloseXObject(xobject)
                source.close()
                if overlay is not None:
                    overlay.close()
    return results
