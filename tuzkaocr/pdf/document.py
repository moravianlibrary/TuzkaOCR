from __future__ import annotations

import os
import struct
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from tuzkaocr.images import decode_image_path, read_image_dpi

from .overlay import write_overlay_pdf
from .reader import PdfReadError, iter_pdf_pages, pdf_page_count
from .writer import write_pdf


@dataclass
class DocumentResult:
    outputs: dict[str, str | bytes | Path]
    metadata: dict


def is_pdf_path(path: str | Path) -> bool:
    try:
        with open(path, "rb") as stream:
            return stream.read(5) == b"%PDF-"
    except OSError:
        return False


def _requested_formats(formats: str | list[str] | tuple[str, ...]) -> set[str]:
    values = [formats] if isinstance(formats, str) else list(formats)
    expanded = set()
    for value in values:
        if value == "multi":
            expanded.update(("alto", "txt"))
        elif value in {"alto", "page", "txt", "pdf"}:
            expanded.add(value)
        else:
            raise ValueError(f"Unknown output format {value!r}")
    if not expanded:
        raise ValueError("At least one output format is required")
    return expanded


def parse_formats(value: str) -> tuple[str, ...]:
    names = [part.strip().lower() for part in str(value).split(",")]
    if not all(names):
        raise ValueError(f"Unknown output format {value!r}")
    requested = _requested_formats(names)
    return tuple(name for name in ("alto", "page", "txt", "pdf") if name in requested)


def _base_path(input_path: Path, output_path: str | Path | None) -> Path:
    candidate = Path(output_path) if output_path is not None else input_path.with_suffix("")
    name = candidate.name
    for suffix in (".alto.xml", ".page.xml", ".txt", ".pdf"):
        if name.lower().endswith(suffix):
            return candidate.with_name(name[:-len(suffix)])
    return candidate


def _text_pages(page_texts: list[str]) -> str:
    return "\f".join(text.rstrip("\n") + "\n" for text in page_texts)


def _metadata(page_metadata: list[dict]) -> dict:
    if not page_metadata:
        return {"mean_conf": None, "n_lines": 0}
    total_lines = sum(item.get("n_lines", 0) for item in page_metadata)
    scored = [item for item in page_metadata if item.get("mean_conf") is not None]
    weight = sum(item.get("n_lines", 0) for item in scored)
    if weight:
        mean_conf = sum(item["mean_conf"] * item.get("n_lines", 0) for item in scored) / weight
    elif scored:
        mean_conf = sum(item["mean_conf"] for item in scored) / len(scored)
    else:
        mean_conf = None
    result = {
        "mean_conf": mean_conf,
        "n_lines": total_lines,
    }
    for key in ("orientation_angle", "orientation_confidence",
                "orientation_classifier_confidence", "orientation_method"):
        result[key] = page_metadata[0].get(key)
    return result


def _jpeg_orientation(data: bytes) -> int:
    pos = 2
    while pos + 4 <= len(data) and data[pos] == 0xFF:
        marker = data[pos + 1]
        if marker in (0xDA, 0xD9):
            break
        length = int.from_bytes(data[pos + 2:pos + 4], "big")
        if length < 2:
            break
        if marker == 0xE1 and data[pos + 4:pos + 10] == b"Exif\0\0":
            tiff = data[pos + 10:pos + 2 + length]
            if tiff[:2] not in (b"II", b"MM") or len(tiff) < 8:
                return 1
            order = "<" if tiff[:2] == b"II" else ">"
            ifd = struct.unpack(order + "I", tiff[4:8])[0]
            if ifd + 2 > len(tiff):
                return 1
            count = struct.unpack(order + "H", tiff[ifd:ifd + 2])[0]
            for index in range(count):
                entry = tiff[ifd + 2 + 12 * index:ifd + 14 + 12 * index]
                if len(entry) < 12:
                    break
                if struct.unpack(order + "H", entry[:2])[0] == 0x0112:
                    return struct.unpack(order + "H", entry[8:10])[0]
            return 1
        pos += 2 + length
    return 1


def _image_payload(path: Path, image) -> dict:
    height, width = image.shape[:2]
    payload = {"image": image, "encoding": "pixels"}
    try:
        data = path.read_bytes()
    except OSError:
        data = b""
    if data.startswith(b"\xff\xd8") and _jpeg_orientation(data) in (0, 1):
        payload.update({"jpeg_bytes": data, "encoding": "jpeg",
                        "width": width, "height": height})
    return payload


def _pdf_output_path(base: Path, requested: set[str], output_path: str | Path | None) -> Path:
    if output_path is not None and requested == {"pdf"}:
        return Path(output_path)
    return base.with_name(base.name + ".pdf")


def _same_file(left: Path, right: Path) -> bool:
    try:
        if left.resolve() == right.resolve():
            return True
    except OSError:
        pass
    if left.exists() and right.exists():
        try:
            return os.path.samefile(left, right)
        except OSError:
            pass
    return False


def _write_outputs(base: Path, requested: set[str], is_pdf: bool,
                   alto_pages: list[tuple[int, str]], page_pages: list[tuple[int, str]],
                   text_pages: list[str], pdf_path: Path | None,
                   output_path: str | Path | None,
                   pdf_output_path: Path | None = None) -> dict[str, Path]:
    outputs: dict[str, Path] = {}
    if is_pdf:
        if "alto" in requested:
            for number, content in alto_pages:
                target = base.with_name(f"{base.name}_p{number:04d}.alto.xml")
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")
                outputs[target.name] = target
        if "page" in requested:
            for number, content in page_pages:
                target = base.with_name(f"{base.name}_p{number:04d}.page.xml")
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")
                outputs[target.name] = target
        if "txt" in requested:
            target = (Path(output_path) if output_path is not None and requested == {"txt"}
                      else base.with_name(base.name + ".txt"))
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(_text_pages(text_pages), encoding="utf-8")
            outputs[target.name] = target
        if "pdf" in requested and pdf_path is not None:
            target = pdf_output_path or _pdf_output_path(base, requested, output_path)
            target.parent.mkdir(parents=True, exist_ok=True)
            if target != pdf_path:
                target.write_bytes(pdf_path.read_bytes())
            outputs[target.name] = target
        return outputs

    if "alto" in requested and alto_pages:
        target = (Path(output_path) if output_path is not None and requested == {"alto"}
                  else base.with_name(base.name + ".alto.xml"))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(alto_pages[0][1], encoding="utf-8")
        outputs[target.name] = target
    if "page" in requested and page_pages:
        target = (Path(output_path) if output_path is not None and requested == {"page"}
                  else base.with_name(base.name + ".page.xml"))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(page_pages[0][1], encoding="utf-8")
        outputs[target.name] = target
    if "txt" in requested and text_pages:
        target = (Path(output_path) if output_path is not None and requested == {"txt"}
                  else base.with_name(base.name + ".txt"))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text_pages[0], encoding="utf-8")
        outputs[target.name] = target
    if "pdf" in requested and pdf_path is not None:
        target = pdf_output_path or _pdf_output_path(base, requested, output_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        if target != pdf_path:
            target.write_bytes(pdf_path.read_bytes())
        outputs[target.name] = target
    return outputs


def _contents(paths: dict[str, Path]) -> dict[str, str | bytes]:
    result = {}
    for name, path in paths.items():
        result[name] = path.read_bytes() if path.suffix.lower() == ".pdf" else path.read_text(encoding="utf-8")
    return result


def _temporary_pdf_path() -> Path:
    descriptor, name = tempfile.mkstemp(suffix=".pdf")
    os.close(descriptor)
    Path(name).unlink(missing_ok=True)
    return Path(name)


def process_document(input_path: str | Path, processor, formats: str | list[str] | tuple[str, ...],
                     *, output_path: str | Path | None = None, pdf_dpi: int = 300,
                     max_pdf_pages: int = 1000, max_image_pixels: int = 300_000_000,
                     progress=None, process_options: dict | None = None,
                     return_content: bool = True,
                     source_name: str | None = None,
                     rename_on_collision: bool = False) -> DocumentResult:
    path = Path(input_path)
    source_label = source_name or path.name
    document_stem = Path(source_label).stem
    requested = _requested_formats(formats)
    pdf_input = is_pdf_path(path)
    options = dict(process_options or {})
    page_metadata = []
    alto_pages: list[tuple[int, str]] = []
    page_pages: list[tuple[int, str]] = []
    text_pages = []
    base = _base_path(path, output_path)
    pdf_output_path = (_pdf_output_path(base, requested, output_path)
                       if "pdf" in requested and output_path is not None else None)
    if pdf_input and pdf_output_path is not None and _same_file(pdf_output_path, path):
        if not rename_on_collision:
            raise ValueError(f"Output PDF {pdf_output_path} would overwrite input PDF {path}; "
                             "specify a different --out.")
        pdf_output_path = pdf_output_path.with_name(f"{pdf_output_path.stem}.ocr.pdf")
        if _same_file(pdf_output_path, path):
            raise ValueError(f"Output PDF {pdf_output_path} would overwrite input PDF {path}; "
                             "specify a different --out.")

    if pdf_input:
        if pdf_dpi <= 0:
            raise ValueError("PDF DPI must be positive")
        total = pdf_page_count(path)
        if total > max_pdf_pages:
            raise PdfReadError(f"PDF has {total} pages, exceeding TUZKAOCR_MAX_PDF_PAGES={max_pdf_pages}")
        if total < 1:
            raise PdfReadError("PDF contains no pages")
        pdf_pages = []
        started = time.monotonic()
        for index, page in enumerate(iter_pdf_pages(path, dpi=pdf_dpi, max_pixels=max_image_pixels), 1):
            page_id = f"{document_stem}_p{page.page_number:04d}"
            page_options = dict(options)
            page_options["physical_img_nr"] = page.page_number
            if requested == {"page"}:
                page_result, meta = processor.process(
                    page.image, page_id=page_id, fmt="page", source_file=source_label,
                    dpi=page.dpi, with_meta=True, **page_options,
                )
                page_pages.append((page.page_number, page_result))
            else:
                if "page" in requested:
                    page_options["with_page"] = True
                page_result, meta = processor.process(
                    page.image, page_id=page_id, fmt="multi", source_file=source_label,
                    dpi=page.dpi, with_meta=True, **page_options,
                )
                alto_pages.append((page.page_number, page_result["alto"]))
                text_pages.append(page_result["txt"])
                if "page" in requested:
                    page_pages.append((page.page_number, page_result["page"]))
            page_metadata.append(meta)
            if "pdf" in requested:
                pdf_pages.append({"page_number": page.page_number,
                                  "size_pt": page.size_pt,
                                  "alto": (alto_pages[-1][1] if alto_pages else "")})
            if progress is not None:
                progress(index, total, page.page_number, time.monotonic() - started)
        if "pdf" in requested:
            if output_path is not None:
                pdf_target = pdf_output_path
                pdf_target.parent.mkdir(parents=True, exist_ok=True)
            else:
                pdf_target = _temporary_pdf_path()
            try:
                write_overlay_pdf(path, pdf_pages, pdf_target,
                                  progress_name=path.name if progress is not None else None)
            except Exception:
                pdf_target.unlink(missing_ok=True)
                raise
    else:
        if "pdf" in requested:
            image = decode_image_path(path, max_image_pixels)
        if requested == {"page"}:
            selected = "page"
        elif "pdf" in requested or "page" in requested or len(requested & {"alto", "txt"}) > 1:
            selected = "multi"
        elif "alto" in requested:
            selected = "alto"
        else:
            selected = "txt"
        if selected == "multi" and "page" in requested:
            options["with_page"] = True
        result = processor.process_file(path, fmt=selected, with_meta=True,
                                        source_file=source_label, **options)
        result, meta = result
        page_metadata.append(meta)
        if selected == "page":
            page_pages.append((1, result))
        elif selected == "multi":
            alto_pages.append((1, result["alto"]))
            text_pages.append(result["txt"])
            if "page" in requested:
                page_pages.append((1, result["page"]))
        elif selected == "alto":
            alto_pages.append((1, result))
        elif selected == "txt":
            text_pages.append(result)
        if "pdf" in requested:
            height, width = image.shape[:2]
            dpi = read_image_dpi(path) or pdf_dpi
            image_payload = _image_payload(path, image)
            pdf_page = {"image_payload": image_payload,
                        "size_pt": (width * 72.0 / dpi, height * 72.0 / dpi),
                        "alto": alto_pages[0][1]}
            if output_path is not None:
                pdf_target = pdf_output_path or _pdf_output_path(base, requested, output_path)
                pdf_target.parent.mkdir(parents=True, exist_ok=True)
            else:
                pdf_target = _temporary_pdf_path()
            try:
                write_pdf([pdf_page], pdf_target, jpeg_quality=90)
            except Exception:
                pdf_target.unlink(missing_ok=True)
                raise

    if output_path is None:
        with tempfile.TemporaryDirectory(prefix="tuzkaocr_document_") as temporary_dir:
            temp_base = Path(temporary_dir) / base.name
            paths = _write_outputs(temp_base, requested, pdf_input, alto_pages,
                                   page_pages, text_pages, None, None)
            outputs = _contents(paths)
        if "pdf" in requested:
            try:
                outputs[f"{base.name}.pdf"] = pdf_target.read_bytes()
            finally:
                pdf_target.unlink(missing_ok=True)
    else:
        paths = _write_outputs(base, requested, pdf_input, alto_pages,
                               page_pages, text_pages,
                               pdf_target if "pdf" in requested else None,
                               output_path, pdf_output_path)
        outputs = paths
        if "pdf" in requested and pdf_target not in outputs.values():
            pdf_target.unlink(missing_ok=True)
    return DocumentResult(outputs=outputs, metadata=_metadata(page_metadata))
