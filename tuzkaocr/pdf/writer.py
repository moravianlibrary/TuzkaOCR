from __future__ import annotations

import hashlib
import math
import struct
import xml.etree.ElementTree as ET
import zlib
from pathlib import Path

import cv2
import numpy as np


_HYPHEN_TAIL = "\u200b"


def _tag(element):
    return element.tag.rsplit("}", 1)[-1]


def _alto_lines(alto):
    if not alto:
        return 1, 1, []
    root = ET.fromstring(alto)
    page = next((node for node in root.iter() if _tag(node) == "Page"), None)
    if page is None:
        raise ValueError("ALTO XML has no Page element")
    page_w = float(page.attrib["WIDTH"])
    page_h = float(page.attrib["HEIGHT"])
    lines = []
    pending_hyphen = None
    for line in root.iter():
        if _tag(line) != "TextLine":
            continue
        words = []
        hyphen = None
        for node in line.iter():
            kind = _tag(node)
            if kind not in {"String", "HYP"}:
                continue
            content = node.attrib.get("CONTENT", "")
            if not content:
                continue
            if kind == "HYP" and words:
                prev, px, py, pw, ph, actual = words[-1]
                try:
                    right = float(node.attrib["HPOS"]) + float(node.attrib["WIDTH"])
                except (KeyError, ValueError):
                    right = px + pw + ph * 0.35
                words[-1] = (prev + content, px, py, max(pw, right - px), ph, actual)
                hyphen = content if actual is None else None
                continue
            actual = None
            if kind == "String" and node.attrib.get("SUBS_CONTENT"):
                subs_type = node.attrib.get("SUBS_TYPE")
                if subs_type == "HypPart1":
                    actual = node.attrib["SUBS_CONTENT"]
                elif subs_type == "HypPart2":
                    actual = _HYPHEN_TAIL
            try:
                x = float(node.attrib["HPOS"])
                y = float(node.attrib["VPOS"])
                w = float(node.attrib["WIDTH"])
                h = float(node.attrib["HEIGHT"])
            except (KeyError, ValueError):
                continue
            if w > 0 and h > 0:
                words.append((content, x, y, w, h, actual))
                hyphen = None
        if words and pending_hyphen is not None:
            prev_line = lines[-1]
            prev, px, py, pw, ph, _ = prev_line[-1]
            first, fx, fy, fw, fh, first_actual = words[0]
            if first_actual is None:
                prev_line[-1] = (prev, px, py, pw, ph, prev[:-len(pending_hyphen)] + first)
                words[0] = (first, fx, fy, fw, fh, _HYPHEN_TAIL)
            pending_hyphen = None
        if words:
            lines.append(words)
            pending_hyphen = hyphen
    return page_w, page_h, lines


def _align4(data):
    return data + b"\0" * ((-len(data)) % 4)


def _checksum(data):
    padded = _align4(data)
    return sum(struct.unpack(f">{len(padded) // 4}I", padded)) & 0xFFFFFFFF


def _name_table():
    values = [(1, "Tuzka Glyphless"), (2, "Regular"), (4, "Tuzka Glyphless"), (6, "TuzkaGlyphless")]
    storage = bytearray()
    records = bytearray()
    for name_id, value in values:
        encoded = value.encode("utf-16-be")
        records.extend(struct.pack(">HHHHHH", 3, 1, 0x0409, name_id, len(encoded), len(storage)))
        storage.extend(encoded)
    return struct.pack(">HHH", 0, len(values), 6 + 12 * len(values)) + records + storage


def _empty_truetype_font():
    head = bytearray()
    head.extend(struct.pack(">IIIIHH", 0x00010000, 0x00010000, 0, 0x5F0F3CF5, 0x000B, 1000))
    head.extend(b"\0" * 16)
    head.extend(struct.pack(">hhhhHHHHH", 0, 0, 1000, 1000, 0, 8, 2, 0, 0))
    hhea = struct.pack(">IhhhH", 0x00010000, 1000, -200, 0, 1000)
    hhea += struct.pack(">hhh", 0, 0, 0)
    hhea += struct.pack(">hhh", 1, 0, 0)
    hhea += struct.pack(">4h", 0, 0, 0, 0)
    hhea += struct.pack(">hH", 0, 2)
    maxp_values = [3, 1, 0, 0, 2, 0, 0, 0, 0, 0, 0, 0, 0]
    maxp = struct.pack(">IH13H", 0x00010000, 2, *maxp_values)
    loca = struct.pack(">HHH", 0, 0, 15)
    glyf = struct.pack(">hhhhhHH", 1, 0, 0, 1000, 1000, 2, 0)
    glyf += b"\x01\x01\x01" + struct.pack(">3h", 0, 1000, -1000) + struct.pack(">3h", 0, 1000, -1000) + b"\0"
    hmtx = struct.pack(">HhHh", 1000, 0, 1000, 0)
    cmap_subtable = struct.pack(">HHHHHHH", 4, 24, 0, 2, 2, 0, 0)
    cmap_subtable += struct.pack(">HHHHH", 0xFFFF, 0, 0xFFFF, 1, 0)
    cmap = struct.pack(">HHHHI", 0, 1, 3, 1, 12) + cmap_subtable
    post = struct.pack(">IIhhIIIII", 0x00030000, 0, 0, 0, 0, 0, 0, 0, 0)
    os2 = struct.pack(">HhHHH", 0, 1000, 400, 5, 0)
    os2 += struct.pack(">11h", 650, 699, 0, 140, 650, 699, 0, 479, 49, 258, 0)
    os2 += b"\0" * 10
    os2 += struct.pack(">4I", 0, 0, 0, 0)
    os2 += b"TUZK"
    os2 += struct.pack(">HHHhhhHH", 0x0040, 32, 0xFFFF, 1000, -200, 0, 1000, 200)
    tables = {
        b"OS/2": os2,
        b"cmap": cmap,
        b"glyf": glyf,
        b"head": bytes(head),
        b"hhea": hhea,
        b"hmtx": hmtx,
        b"loca": loca,
        b"maxp": maxp,
        b"name": _name_table(),
        b"post": post,
    }
    tags = sorted(tables)
    n_tables = len(tags)
    max_power = 2 ** int(math.log2(n_tables))
    search_range = max_power * 16
    entry_selector = int(math.log2(max_power))
    range_shift = n_tables * 16 - search_range
    offset = 12 + n_tables * 16
    directory = bytearray(struct.pack(">IHHHH", 0x00010000, n_tables, search_range, entry_selector, range_shift))
    body = bytearray()
    head_offset = None
    for tag in tags:
        raw = tables[tag]
        if tag == b"head":
            head_offset = offset
        directory.extend(struct.pack(">4sIII", tag, _checksum(raw), offset, len(raw)))
        aligned = _align4(raw)
        body.extend(aligned)
        offset += len(aligned)
    font = bytearray(directory + body)
    if head_offset is not None:
        struct.pack_into(">I", font, head_offset + 8, (0xB1B0AFBA - _checksum(font)) & 0xFFFFFFFF)
    return bytes(font)


def _to_unicode(cids):
    entries = []
    for codepoint, cid in sorted(cids.items(), key=lambda item: item[1]):
        value = chr(codepoint).encode("utf-16-be").hex().upper()
        entries.append(f"<{cid:04X}> <{value}>")
    chunks = ["/CIDInit /ProcSet findresource begin", "12 dict begin", "begincmap",
              "/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def",
              "/CMapName /TuzkaToUnicode def", "/CMapType 2 def",
              "1 begincodespacerange", "<0000> <FFFF>", "endcodespacerange"]
    for start in range(0, len(entries), 100):
        group = entries[start:start + 100]
        chunks.append(f"{len(group)} beginbfchar")
        chunks.extend(group)
        chunks.append("endbfchar")
    chunks.extend(["endcmap", "CMapName currentdict /CMap defineresource pop", "end", "end"])
    return "\n".join(chunks).encode("ascii")


def _jpeg_info(data):
    if not data.startswith(b"\xff\xd8"):
        return None
    pos = 2
    components = None
    adobe = False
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
        if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7 or marker == 0x01:
            continue
        if pos + 2 > len(data):
            break
        length = int.from_bytes(data[pos:pos + 2], "big")
        if length < 2 or pos + length > len(data):
            break
        block = data[pos + 2:pos + length]
        if marker == 0xEE and block.startswith(b"Adobe"):
            adobe = True
        if marker in {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF} and len(block) >= 6:
            components = block[5]
        if marker == 0xDA:
            break
        pos += length
    if components not in {1, 3, 4}:
        return None
    return components, adobe and components == 4


def _raw_image(page, lossless, jpeg_quality):
    payload = page.get("image_payload")
    if payload is None:
        payload = page.get("image")
    if isinstance(payload, dict):
        raw_jpeg = payload.get("jpeg_bytes") or payload.get("data")
        kind = payload.get("encoding", payload.get("format", ""))
        if isinstance(raw_jpeg, (bytes, bytearray, memoryview)) and (kind == "jpeg" or bytes(raw_jpeg).startswith(b"\xff\xd8")):
            info = _jpeg_info(bytes(raw_jpeg))
            if info is None:
                raise ValueError("JPEG image payload has an unsupported component count")
            components, adobe = info
            if payload.get("components") in {1, 3, 4}:
                components = int(payload["components"])
            adobe = bool(payload.get("adobe_cmyk", adobe))
            return bytes(raw_jpeg), components, 8, "DCTDecode", adobe, int(payload.get("width", 0)), int(payload.get("height", 0))
        image = payload.get("image")
    elif isinstance(payload, (bytes, bytearray, memoryview)):
        raw_jpeg = bytes(payload)
        info = _jpeg_info(raw_jpeg)
        if info is None:
            raise ValueError("Byte image payload must contain a JPEG")
        components, adobe = info
        return raw_jpeg, components, 8, "DCTDecode", adobe, 0, 0
    else:
        image = payload
    if image is None:
        raise ValueError("PDF page has no image payload")
    image = np.asarray(image)
    if image.ndim == 2:
        pixels = image
        components = 1
    elif image.ndim == 3 and image.shape[2] in {3, 4}:
        if image.shape[2] == 4:
            image = cv2.cvtColor(image, cv2.COLOR_BGRA2BGR)
        if np.array_equal(image[:, :, 0], image[:, :, 1]) and np.array_equal(image[:, :, 1], image[:, :, 2]):
            pixels = image[:, :, 0]
            components = 1
        else:
            pixels = cv2.cvtColor(image, cv2.COLOR_BGR2RGB)
            components = 3
    else:
        raise ValueError("Image payload must be grayscale or BGR")
    if pixels.dtype != np.uint8:
        raise ValueError("Image payload must use 8-bit pixels")
    height, width = pixels.shape[:2]
    binary = components == 1 and np.all((pixels == 0) | (pixels == 255))
    if lossless and binary:
        bit_image = (pixels == 255).astype(np.uint8)
        packed = np.packbits(bit_image, axis=1, bitorder="big")
        raw = zlib.compress(packed.tobytes())
        return raw, components, 1, "FlateDecode", False, width, height
    raw = pixels.tobytes()
    if lossless:
        return zlib.compress(raw), components, 8, "FlateDecode", False, width, height
    encode_pixels = pixels if components == 1 else cv2.cvtColor(pixels, cv2.COLOR_RGB2BGR)
    ok, buffer = cv2.imencode(".jpg", encode_pixels, [cv2.IMWRITE_JPEG_QUALITY, int(jpeg_quality)])
    if not ok:
        raise ValueError("Could not encode page image as JPEG")
    encoded = buffer.tobytes()
    return encoded, components, 8, "DCTDecode", False, width, height


def _stream(dictionary, data):
    return b"<< " + dictionary + f" /Length {len(data)} >>\nstream\n".encode("ascii") + data + b"\nendstream"


def _num(value):
    if not math.isfinite(float(value)):
        raise ValueError("PDF coordinates must be finite")
    return f"{float(value):.6f}".rstrip("0").rstrip(".") or "0"


def write_pdf(pages, out_path, *, lossless=False, jpeg_quality=90, producer="TuzkaOCR", include_images=True):
    pages = list(pages)
    if not pages:
        raise ValueError("At least one page is required")
    if not 1 <= int(jpeg_quality) <= 100:
        raise ValueError("jpeg_quality must be between 1 and 100")
    text_codepoints = set()
    for page in pages:
        _, _, alto_words = _alto_lines(page.get("alto"))
        for line in alto_words:
            for word, *_ in line:
                text_codepoints.update(ord(ch) for ch in word)
    text_codepoints.add(0x20)
    if len(text_codepoints) > 65534:
        text_codepoints = set(sorted(text_codepoints)[:65534])
        text_codepoints.add(0x20)
    cids = {codepoint: index + 1 for index, codepoint in enumerate(sorted(text_codepoints))}
    font_file = _empty_truetype_font()
    objects = [None] * 9
    objects[0] = b"<< /Type /Catalog /Pages 2 0 R >>"
    objects[2] = f"<< /Producer ({producer}) >>".encode("ascii")
    objects[3] = _stream(b"/Length1 " + str(len(font_file)).encode("ascii"), font_file)
    objects[4] = b"<< /Type /FontDescriptor /FontName /TuzkaGlyphless /Flags 4 /FontBBox [0 0 1000 1000] /ItalicAngle 0 /Ascent 1000 /Descent -200 /CapHeight 1000 /StemV 0 /FontFile2 4 0 R >>"
    gid_map = b"\0\0" + b"\0\1" * len(cids)
    objects[5] = _stream(b"", gid_map)
    widths = " ".join("1000" for _ in range(len(cids) + 1))
    objects[6] = f"<< /Type /Font /Subtype /CIDFontType2 /BaseFont /TuzkaGlyphless /CIDSystemInfo << /Registry (Adobe) /Ordering (Identity) /Supplement 0 >> /FontDescriptor 5 0 R /DW 1000 /W [0 [{widths}]] /CIDToGIDMap 6 0 R >>".encode("ascii")
    cmap = _to_unicode(cids)
    objects[7] = _stream(b"", cmap)
    objects[8] = b"<< /Type /Font /Subtype /Type0 /BaseFont /TuzkaGlyphless /Encoding /Identity-H /DescendantFonts [7 0 R] /ToUnicode 8 0 R >>"
    page_ids = []
    page_objects = []
    for page in pages:
        width_pt, height_pt = map(float, page["size_pt"])
        if width_pt <= 0 or height_pt <= 0:
            raise ValueError("Page size must be positive")
        if include_images:
            image_data, components, bits, filter_name, adobe, image_w, image_h = _raw_image(page, lossless, jpeg_quality)
            if image_w < 1 or image_h < 1:
                image = page.get("image")
                if isinstance(image, dict):
                    image = image.get("image")
                image = np.asarray(image)
                image_h, image_w = image.shape[:2]
            if components == 1:
                colorspace = b"/DeviceGray"
            elif components == 4:
                colorspace = b"/DeviceCMYK"
            else:
                colorspace = b"/DeviceRGB"
            image_dict = b"/Type /XObject /Subtype /Image /Width " + str(image_w).encode() + b" /Height " + str(image_h).encode() + b" /ColorSpace " + colorspace + b" /BitsPerComponent " + str(bits).encode() + b" /Filter /" + filter_name.encode()
            if adobe:
                image_dict += b" /Decode [1 0 1 0 1 0 1 0]"
            image_obj = _stream(image_dict, image_data)
        page_w, page_h, lines = _alto_lines(page.get("alto"))
        sx = width_pt / page_w
        sy = height_pt / page_h
        text_ops = []
        for line in lines:
            for word_index, (word, x, y, word_w, word_h, actual) in enumerate(line):
                usable = "".join(ch for ch in word if ord(ch) in cids)
                if not usable:
                    continue
                box_x = x * sx
                box_y = height_pt - (y + word_h) * sy
                box_w = word_w * sx
                box_h = word_h * sy
                inset = min(1.9, box_w * 0.25)
                font_size = max(0.1, box_h)
                glyph_width = max(0.1, box_w - 2 * inset)
                horizontal = max(0.01, glyph_width / (len(usable) * font_size) * 100.0)
                char_width = font_size * horizontal / 100.0
                shift_adjustment = -inset * 1000.0 / char_width
                encoded = "".join(f"{cids[ord(ch)]:04X}" for ch in usable)
                text_ops.extend(["BT", f"/F0 {_num(font_size)} Tf", "3 Tr", f"{_num(horizontal)} Tz", f"1 0 0 1 {_num(box_x)} {_num(box_y)} Tm"])
                space_ops = ""
                if word_index + 1 < len(line):
                    space_cid = cids.get(0x20)
                    target_space = 2.5
                    space_adjustment = (char_width - target_space) * 1000.0 / char_width
                    space_ops = f" <{space_cid:04X}> {_num(space_adjustment)}"
                if actual is None:
                    text_ops.append(f"[{_num(shift_adjustment)} <{encoded}> {_num(shift_adjustment)}{space_ops}] TJ")
                else:
                    text_ops.append(f"/Span << /ActualText <FEFF{actual.encode('utf-16-be').hex().upper()}> >> BDC")
                    text_ops.append(f"[{_num(shift_adjustment)} <{encoded}> {_num(shift_adjustment)}] TJ")
                    text_ops.append("EMC")
                    if space_ops:
                        text_ops.append(f"[{space_ops.strip()}] TJ")
                text_ops.append("ET")
        if include_images:
            matrix = page.get("image_matrix", (width_pt, 0, 0, height_pt, 0, 0))
            if len(matrix) != 6:
                raise ValueError("image_matrix must contain six PDF matrix values")
            content = f"q {_num(matrix[0])} {_num(matrix[1])} {_num(matrix[2])} {_num(matrix[3])} {_num(matrix[4])} {_num(matrix[5])} cm /Im0 Do Q\n" + " ".join(text_ops)
        else:
            content = " ".join(text_ops)
        content_data = content.encode("ascii")
        page_id = len(objects) + len(page_objects) + 1
        page_ids.append(page_id)
        resources = " /XObject << /Im0 " + str(page_id + 1) + " 0 R >>" if include_images else ""
        content_id = page_id + (2 if include_images else 1)
        page_objects.append((f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {_num(width_pt)} {_num(height_pt)}] /Resources <<{resources} /Font << /F0 9 0 R >> >> /Contents {content_id} 0 R" + (f" /Rotate {int(page['rotation'])}" if int(page.get("rotation", 0)) % 360 else "") + " >>").encode("ascii"))
        if include_images:
            page_objects.append(image_obj)
        page_objects.append(_stream(b"", content_data))
    objects[1] = ("<< /Type /Pages /Count " + str(len(page_ids)) + " /Kids [" + " ".join(f"{obj_id} 0 R" for obj_id in page_ids) + "] >>").encode("ascii")
    objects.extend(page_objects)
    chunks = [b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n"]
    offsets = [0]
    cursor = len(chunks[0])
    for number, obj in enumerate(objects, 1):
        if obj is None:
            raise RuntimeError("PDF object allocation gap")
        offsets.append(cursor)
        payload = f"{number} 0 obj\n".encode("ascii") + obj + b"\nendobj\n"
        chunks.append(payload)
        cursor += len(payload)
    xref_offset = cursor
    xref = [f"xref\n0 {len(offsets)}\n".encode("ascii"), b"0000000000 65535 f \n"]
    xref.extend(f"{offset:010d} 00000 n \n".encode("ascii") for offset in offsets[1:])
    chunks.extend(xref)
    digest = hashlib.sha256(b"".join(chunks)).hexdigest()[:32]
    trailer = f"trailer\n<< /Size {len(offsets)} /Root 1 0 R /Info 3 0 R /ID [<{digest}> <{digest}>] >>\nstartxref\n{xref_offset}\n%%EOF\n".encode("ascii")
    chunks.append(trailer)
    output = Path(out_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(b"".join(chunks))
    return output
