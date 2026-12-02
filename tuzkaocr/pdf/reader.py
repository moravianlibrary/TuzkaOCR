from __future__ import annotations

import math
import threading
from dataclasses import dataclass

import cv2
import numpy as np


class PdfReadError(ValueError):
    pass


PDFIUM_LOCK = threading.RLock()


@dataclass
class PdfPageData:
    image: np.ndarray
    size_pt: tuple[float, float]
    dpi: int
    page_number: int


def _load_pdfium():
    try:
        import pypdfium2 as pdfium
    except ImportError as exc:
        raise PdfReadError("PDF input requires pypdfium2") from exc
    return pdfium


def _open_document(path):
    pdfium = _load_pdfium()
    try:
        document = pdfium.PdfDocument(str(path))
    except Exception as exc:
        raise PdfReadError(f"Cannot open PDF: it may be encrypted or invalid ({exc})") from exc
    return pdfium, document


def pdf_page_count(path):
    with PDFIUM_LOCK:
        _, document = _open_document(path)
        try:
            try:
                return len(document)
            except Exception as exc:
                raise PdfReadError(f"Cannot read the PDF page count: {exc}") from exc
        finally:
            document.close()


def _bbox_covers_page(bounds, cropbox):
    tolerance = max(1.0, max(cropbox[2] - cropbox[0], cropbox[3] - cropbox[1]) * 0.003)
    return all(abs(float(a) - float(b)) <= tolerance for a, b in zip(bounds, cropbox))


def _rotate_point(x, y, crop, rotation):
    left, bottom, right, top = crop
    local_x = x - left
    local_y = y - bottom
    width = right - left
    height = top - bottom
    if rotation == 90:
        return local_y, width - local_x
    if rotation == 180:
        return width - local_x, height - local_y
    if rotation == 270:
        return height - local_y, local_x
    return local_x, local_y


def _output_image_matrix(matrix, crop, rotation):
    a, b, c, d, e, f = matrix

    def point(u, v):
        x = a * u + c * v + e
        y = b * u + d * v + f
        return _rotate_point(x, y, crop, rotation)

    p0 = point(0, 0)
    px = point(1, 0)
    py = point(0, 1)
    return (px[0] - p0[0], px[1] - p0[1], py[0] - p0[0], py[1] - p0[1], p0[0], p0[1])


def _native_transform(image, matrix, crop, rotation, size_pt):
    height, width = image.shape[:2]
    a, b, c, d, e, f = matrix
    page_width, page_height = size_pt

    def output_point(x, y):
        u = (x + 0.5) / width
        v = 1.0 - (y + 0.5) / height
        pdf_x = a * u + c * v + e
        pdf_y = b * u + d * v + f
        out_x, out_y = _rotate_point(pdf_x, pdf_y, crop, rotation)
        return out_x * width_scale - 0.5, (page_height - out_y) * height_scale - 0.5

    x_vector = (a, b)
    c_vector = (c, d)
    raw_rotated = rotation in {90, 270}
    x_to_page_x = (x_vector[0] if not raw_rotated else x_vector[1])
    y_to_page_x = (c_vector[0] if not raw_rotated else c_vector[1])
    horizontal_source_axis = 0 if abs(x_to_page_x) >= abs(y_to_page_x) else 1
    out_width = width if horizontal_source_axis == 0 else height
    out_height = height if horizontal_source_axis == 0 else width
    width_scale = out_width / page_width
    height_scale = out_height / page_height
    source = np.asarray([[0, 0], [1, 0], [0, 1]], dtype=np.float32)
    target = np.asarray([output_point(float(x), float(y)) for x, y in source], dtype=np.float32)
    affine = cv2.getAffineTransform(source, target)
    transformed = cv2.warpAffine(image, affine, (out_width, out_height), flags=cv2.INTER_LINEAR,
                                 borderMode=cv2.BORDER_REPLICATE)
    return transformed


def _bitmap_to_bgr(bitmap):
    pixels = np.asarray(bitmap.to_numpy()).copy()
    mode = getattr(bitmap, "mode", "")
    if pixels.ndim == 2:
        return cv2.cvtColor(pixels, cv2.COLOR_GRAY2BGR)
    if pixels.shape[2] == 4:
        if mode.startswith("RGBA"):
            return cv2.cvtColor(pixels, cv2.COLOR_RGBA2BGR)
        return cv2.cvtColor(pixels, cv2.COLOR_BGRA2BGR)
    if mode == "RGB":
        return cv2.cvtColor(pixels, cv2.COLOR_RGB2BGR)
    return pixels[:, :, :3]


def _native_page(page, pdfium, crop, rotation, size_pt, max_pixels):
    objects = list(page.get_objects())
    try:
        image_type = pdfium.raw.FPDF_PAGEOBJ_IMAGE
        if len(objects) != 1 or objects[0].type != image_type:
            return None
        image_obj = objects[0]
        if not _bbox_covers_page(image_obj.get_bounds(), crop):
            return None
        matrix_obj = image_obj.get_matrix()
        matrix = tuple(float(value) for value in matrix_obj.get())
        output_matrix = _output_image_matrix(matrix, crop, rotation)
        tolerance = max(size_pt) * 1e-7
        axis_aligned = (abs(output_matrix[1]) <= tolerance and abs(output_matrix[2]) <= tolerance) or (
            abs(output_matrix[0]) <= tolerance and abs(output_matrix[3]) <= tolerance
        )
        if not axis_aligned:
            return None
        filters = image_obj.get_filters()
        raw_jpeg = None
        components = None
        width, height = image_obj.get_px_size()
        if width < 1 or height < 1 or width * height > max_pixels:
            raise PdfReadError(f"PDF image is too large: {width}x{height} exceeds {max_pixels} pixels")
        if "DCTDecode" in filters:
            data = bytes(image_obj.get_data())
            if data.startswith(b"\xff\xd8"):
                raw_jpeg = data
                pos = 2
                while pos + 4 <= len(data):
                    if data[pos] != 0xFF:
                        pos += 1
                        continue
                    while pos < len(data) and data[pos] == 0xFF:
                        pos += 1
                    if pos >= len(data):
                        break
                    marker = data[pos]
                    pos += 1
                    if marker in {0xD8, 0xD9} or 0xD0 <= marker <= 0xD7 or marker == 0x01:
                        continue
                    length = int.from_bytes(data[pos:pos + 2], "big")
                    block = data[pos + 2:pos + length]
                    if marker in {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF} and len(block) >= 6:
                        components = block[5]
                    if marker == 0xDA:
                        break
                    pos += length
                if components not in {1, 3, 4}:
                    raw_jpeg = None
        if raw_jpeg is not None:
            decoded = cv2.imdecode(np.frombuffer(raw_jpeg, dtype=np.uint8), cv2.IMREAD_COLOR)
        else:
            decoded = None
        if decoded is None:
            bitmap = image_obj.get_bitmap()
            try:
                decoded = _bitmap_to_bgr(bitmap)
            finally:
                bitmap.close()
        output = _native_transform(decoded, matrix, crop, rotation, size_pt)
        if output.shape[0] * output.shape[1] > max_pixels:
            raise PdfReadError(f"PDF page is too large: {output.shape[1]}x{output.shape[0]} exceeds {max_pixels} pixels")
        dpi_x = output.shape[1] * 72.0 / size_pt[0]
        dpi_y = output.shape[0] * 72.0 / size_pt[1]
        return output, int(round((dpi_x + dpi_y) / 2))
    finally:
        for obj in reversed(objects):
            try:
                obj.close()
            except Exception:
                pass


def _render_page(page, dpi, size_pt, max_pixels):
    width = max(1, int(math.ceil(size_pt[0] * dpi / 72.0)))
    height = max(1, int(math.ceil(size_pt[1] * dpi / 72.0)))
    if width * height > max_pixels:
        raise PdfReadError(f"Rendered PDF page is too large: {width}x{height} exceeds {max_pixels} pixels")
    bitmap = page.render(scale=dpi / 72.0)
    try:
        image = _bitmap_to_bgr(bitmap)
    finally:
        bitmap.close()
    if image.shape[0] * image.shape[1] > max_pixels:
        raise PdfReadError(f"Rendered PDF page is too large: {image.shape[1]}x{image.shape[0]} exceeds {max_pixels} pixels")
    actual_x = image.shape[1] * 72.0 / size_pt[0]
    actual_y = image.shape[0] * 72.0 / size_pt[1]
    return image, int(round((actual_x + actual_y) / 2))


def _read_pdf_page(document, pdfium, index, dpi, max_pixels):
    with PDFIUM_LOCK:
        page = document.get_page(index)
        try:
            try:
                crop = tuple(float(value) for value in page.get_cropbox())
                if crop[2] <= crop[0] or crop[3] <= crop[1]:
                    raise PdfReadError(f"PDF page {index + 1} has an invalid CropBox")
                rotation = int(page.get_rotation()) % 360
                if rotation not in {0, 90, 180, 270}:
                    rotation = 0
                crop_width = crop[2] - crop[0]
                crop_height = crop[3] - crop[1]
                size_pt = (crop_height, crop_width) if rotation in {90, 270} else (crop_width, crop_height)
                native = _native_page(page, pdfium, crop, rotation, size_pt, max_pixels)
                if native is None:
                    image, effective_dpi = _render_page(page, dpi, size_pt, max_pixels)
                else:
                    image, effective_dpi = native
                return PdfPageData(image=image, size_pt=size_pt, dpi=effective_dpi,
                                  page_number=index + 1)
            except PdfReadError:
                raise
            except Exception as exc:
                raise PdfReadError(f"Cannot read PDF page {index + 1}: {exc}") from exc
        finally:
            page.close()


def iter_pdf_pages(path, dpi=300, *, max_pixels=300_000_000):
    if dpi <= 0:
        raise ValueError("dpi must be positive")
    with PDFIUM_LOCK:
        pdfium, document = _open_document(path)
    try:
        with PDFIUM_LOCK:
            try:
                total = len(document)
            except Exception as exc:
                raise PdfReadError(f"Cannot read the PDF page count: {exc}") from exc
        for index in range(total):
            yield _read_pdf_page(document, pdfium, index, dpi, max_pixels)
    finally:
        with PDFIUM_LOCK:
            document.close()


def render_pdf_thumbnail(source, size):
    if size <= 0:
        raise ValueError("size must be positive")
    input_data = bytes(source) if isinstance(source, (bytes, bytearray, memoryview)) else str(source)
    with PDFIUM_LOCK:
        pdfium = _load_pdfium()
        try:
            document = pdfium.PdfDocument(input_data)
        except Exception as exc:
            raise PdfReadError(f"Cannot open PDF: it may be encrypted or invalid ({exc})") from exc
        try:
            if len(document) < 1:
                raise PdfReadError("PDF contains no pages")
            page = document.get_page(0)
            try:
                page_width, page_height = page.get_size()
                largest = max(page_width, page_height)
                if largest <= 0:
                    raise PdfReadError("PDF first page has invalid dimensions")
                bitmap = page.render(scale=size / largest)
                try:
                    return _bitmap_to_bgr(bitmap)
                finally:
                    bitmap.close()
            finally:
                page.close()
        finally:
            document.close()
