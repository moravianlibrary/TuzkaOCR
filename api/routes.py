from __future__ import annotations

import io
import json
import re
import tempfile
import threading
import time
import zipfile
from pathlib import Path
from typing import Optional

import yaml
from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, Security, UploadFile, File
from fastapi.responses import FileResponse, PlainTextResponse, Response
from fastapi.security.api_key import APIKeyHeader

from tuzkaocr import _models
from tuzkaocr import __version__
from tuzkaocr.domains import build_domain_config, retired_domain_message
from tuzkaocr.images import (
    ImageDecodeError,
    decode_gray_image_path,
    decode_image_path,
    read_image_dpi,
)
from tuzkaocr.jobs import JobInputError, JobStoreFull
from tuzkaocr.pdf.document import is_pdf_path, parse_formats, process_document
from tuzkaocr.pdf.reader import PdfReadError, pdf_page_count

ALLOWED_FMTS = {"alto", "page", "txt", "multi", "pdf"}
ALLOWED_ALTO_PROFILES = {"ndk", "basic"}
ALLOWED_WHICH = {"alto", "page", "txt", "pdf", "articles"}
_SINGLE_FMT = {("alto",): "alto", ("page",): "page", ("txt",): "txt", ("pdf",): "pdf",
               ("alto", "txt"): "multi"}
SPOOL_PREFIX = "tuzkaocr-upload-"

router = APIRouter()
_api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)


@router.get("/healthz")
async def healthz(request: Request):
    domains = getattr(request.app.state, "domains", None)
    return {"status": "ok", "version": __version__, "custom": bool(domains and domains.custom)}


class _KeyStore:
    TTL = 10

    def __init__(self):
        self._keys: dict[str, str] = {}
        self._path: Optional[str] = None
        self._loaded_at: float = 0.0
        self._lock = threading.Lock()

    def load(self, path: str) -> None:
        with self._lock:
            if path == self._path and time.monotonic() - self._loaded_at < self.TTL:
                return
            try:
                with open(path) as f:
                    raw = yaml.safe_load(f) or {}
                self._keys = {v: k for k, v in raw.items()}
            except FileNotFoundError:
                self._keys = {}
            except yaml.YAMLError as exc:
                print(f"[auth] failed to parse {path}: {exc}", flush=True)
                self._keys = {}
            self._path = path
            self._loaded_at = time.monotonic()

    def lookup(self, key: str) -> Optional[str]:
        return self._keys.get(key)


_key_store = _KeyStore()


def _require_key(request: Request, key: Optional[str] = Security(_api_key_header)) -> Optional[str]:
    cfg = request.app.state.config

    if cfg.api_keys_file:
        _key_store.load(cfg.api_keys_file)
        name = _key_store.lookup(key or "")
        if name is None:
            raise HTTPException(status_code=401, detail="Invalid or missing API key")
        return name

    if cfg.api_key:
        if key != cfg.api_key:
            raise HTTPException(status_code=401, detail="Invalid or missing API key")
        return "default"

    return None


def _validate_domain(request: Request, domain: Optional[str]) -> Optional[str]:
    if domain in (None, "", "default"):
        return None
    if domain in ("print", "printed"):
        return "print"
    retired = retired_domain_message(domain)
    if retired:
        raise HTTPException(status_code=422, detail=retired[0].upper() + retired[1:])
    domains = request.app.state.domains
    if domain not in domains.domains:
        raise HTTPException(
            status_code=422,
            detail=f"Unknown domain '{domain}'. Allowed: {domains.names()}",
        )
    return domain


def _validate_fmt(fmt: Optional[str]) -> tuple[Optional[str], tuple[str, ...]]:
    if fmt in (None, ""):
        fmt = "alto"
    try:
        formats = parse_formats(fmt)
    except ValueError:
        raise HTTPException(
            status_code=400,
            detail=(f"Unknown fmt '{fmt}'. Allowed: {sorted(ALLOWED_FMTS)}, or several of "
                    "alto, page, txt, pdf joined by commas"),
        )
    return _SINGLE_FMT.get(formats), formats


def _bundle_outputs(outputs: dict, stem: str, per_page: bool) -> dict:
    content = {}
    for kind in ("alto", "page"):
        suffix = f".{kind}.xml"
        files = {name: value for name, value in outputs.items() if name.endswith(suffix)}
        if not files:
            continue
        if not per_page:
            content[kind] = next(iter(files.values()))
            continue
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            for name, value in sorted(files.items()):
                number = re.search(r"_p(\d+)" + re.escape(suffix) + "$", name).group(1)
                archive.writestr(f"{stem}_p{number}{suffix}", value)
        content[f"{kind}_zip"] = buffer.getvalue()
    for kind in ("txt", "pdf"):
        for name, value in outputs.items():
            if name.endswith(f".{kind}"):
                content[kind] = value
    return content


def _validate_alto_profile(profile: Optional[str]) -> Optional[str]:
    if profile in (None, ""):
        return None
    if profile not in ALLOWED_ALTO_PROFILES:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown alto_profile '{profile}'. Allowed: {sorted(ALLOWED_ALTO_PROFILES)}",
        )
    return profile


def _validate_orientation(value: Optional[str]) -> Optional[str]:
    if value in (None, ""):
        return None
    if value not in ("off", "auto"):
        raise HTTPException(status_code=400, detail="orientation must be 'off' or 'auto'")
    return value


def _validate_orientation_threshold(value: Optional[float]) -> Optional[float]:
    if value is None:
        return None
    if not 0.0 <= value <= 1.0:
        raise HTTPException(
            status_code=400,
            detail=f"orientation_threshold must be in [0, 1], got {value}",
        )
    return value


def _validate_contrast(value: Optional[str]) -> Optional[str]:
    if value in (None, ""):
        return None
    if value not in ("off", "on", "auto", "line"):
        raise HTTPException(
            status_code=400,
            detail="contrast must be 'off', 'on', 'auto' or 'line'",
        )
    return value


def _validate_physical_img_nr(value: Optional[int]) -> Optional[int]:
    if value is None:
        return None
    if value < 1:
        raise HTTPException(
            status_code=400,
            detail=f"physical_img_nr must be >=1, got {value}",
        )
    return value


def _spool_directory(spool_dir: Optional[str]) -> Path:
    return Path(spool_dir) if spool_dir else Path(tempfile.gettempdir())


def _unlink_spool(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        print(f"[cleanup] failed to remove upload spool {path}: {exc}", flush=True)


def sweep_spool_files(spool_dir: Optional[str]) -> int:
    directory = _spool_directory(spool_dir)
    removed = 0
    try:
        paths = list(directory.glob(f"{SPOOL_PREFIX}*"))
    except OSError:
        return 0
    for path in paths:
        try:
            if path.is_file():
                path.unlink()
                removed += 1
        except OSError:
            continue
    return removed


async def _read_upload(upload: UploadFile, spool_dir: Optional[str] = None) -> Path:
    directory = _spool_directory(spool_dir)
    spool = tempfile.NamedTemporaryFile(
        mode="wb",
        prefix=SPOOL_PREFIX,
        dir=directory,
        delete=False,
    )
    path = Path(spool.name)
    try:
        with spool:
            while True:
                chunk = await upload.read(1024 * 1024)
                if not chunk:
                    break
                spool.write(chunk)
            spool.flush()
        return path
    except Exception:
        _unlink_spool(path)
        raise


def _submit(request: Request, spool_path: Path, page_id: str,
            domain: Optional[str],
            caller: Optional[str], fmt: Optional[str] = None,
            role_classifier: Optional[bool] = None,
            source_identifier: Optional[str] = None,
            alto_profile: Optional[str] = None,
            physical_img_nr: Optional[int] = None,
            orientation: Optional[str] = None,
            orientation_threshold: Optional[float] = None,
            contrast: Optional[str] = None,
            showthrough: Optional[bool] = None,
            articles: Optional[bool] = None) -> str:
    domain = _validate_domain(request, domain)
    fmt, formats = _validate_fmt(fmt)
    alto_profile = _validate_alto_profile(alto_profile)
    physical_img_nr = _validate_physical_img_nr(physical_img_nr)
    orientation = _validate_orientation(orientation)
    orientation_threshold = _validate_orientation_threshold(orientation_threshold)
    contrast = _validate_contrast(contrast)
    cache = request.app.state.cache
    store = request.app.state.store
    max_image_pixels = request.app.state.config.max_image_pixels
    processor = cache.get(domain=domain)

    is_pdf = is_pdf_path(spool_path)
    articles = articles is True
    if articles:
        if "alto" not in formats or "pdf" in formats or is_pdf:
            raise HTTPException(
                status_code=400,
                detail=("articles=true needs an image upload and fmt=alto, fmt=multi or a "
                        "list with alto and without pdf"),
            )
        if request.app.state.domains.resolve(domain).base != "print":
            raise HTTPException(
                status_code=400,
                detail="articles=true works only with the print domain",
            )
    if is_pdf:
        try:
            page_count = pdf_page_count(spool_path)
        except PdfReadError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if page_count > request.app.state.config.max_pdf_pages:
            raise HTTPException(
                status_code=422,
                detail=(f"PDF has {page_count} pages, exceeding "
                        f"TUZKAOCR_MAX_PDF_PAGES={request.app.state.config.max_pdf_pages}"),
            )

    who = f"[{caller}] " if caller else ""
    print(f"{who}submitted job for {page_id!r} domain={domain or 'default'} fmt={fmt or ','.join(formats)}", flush=True)

    def work():
        if not is_pdf and "pdf" not in formats:
            try:
                img = decode_image_path(spool_path, max_image_pixels)
                orientation_image = (
                    decode_gray_image_path(spool_path)
                    if (orientation or request.app.state.config.orientation) == "auto"
                    else None
                )
            except ImageDecodeError as exc:
                raise JobInputError(str(exc)) from exc
            combined = {} if fmt else {"with_page": True}
            content, metadata = processor.process(img, page_id=page_id, fmt=fmt or "multi",
                                     articles=articles, **combined,
                                     role_classifier=role_classifier, with_meta=True,
                                     source_file=page_id,
                                     source_identifier=source_identifier,
                                     profile=alto_profile,
                                     dpi=read_image_dpi(spool_path),
                                     physical_img_nr=physical_img_nr,
                                     orientation=orientation,
                                     orientation_threshold=orientation_threshold,
                                     contrast=contrast,
                                     showthrough=showthrough,
                                     _orientation_image=orientation_image)
            if not fmt:
                content = {key: content[key] for key in formats}
            if articles:
                detected = json.dumps(metadata.pop("articles"), ensure_ascii=False, indent=1)
                content = ({**content, "articles": detected} if isinstance(content, dict)
                           else {"alto": content, "articles": detected})
            return content, metadata
        try:
            result = process_document(
                spool_path,
                processor,
                list(formats),
                pdf_dpi=request.app.state.config.pdf_dpi,
                max_pdf_pages=request.app.state.config.max_pdf_pages,
                max_image_pixels=max_image_pixels,
                process_options={
                    "role_classifier": role_classifier,
                    "source_identifier": source_identifier,
                    "profile": alto_profile,
                    "physical_img_nr": physical_img_nr,
                    "orientation": orientation,
                    "orientation_threshold": orientation_threshold,
                    "contrast": contrast,
                    "showthrough": showthrough,
                },
                source_name=page_id,
            )
        except (ImageDecodeError, PdfReadError) as exc:
            raise JobInputError(str(exc)) from exc
        if fmt in ("pdf", "txt"):
            content = next(iter(result.outputs.values()))
        else:
            content = _bundle_outputs(result.outputs, Path(page_id).stem or "page", is_pdf)
        return content, result.metadata

    result_ext = {"txt": ".txt", "page": ".page.xml", "pdf": ".pdf"}.get(fmt, ".xml")
    try:
        return store.submit(
            work,
            result_ext=result_ext,
            cleanup_fn=lambda: _unlink_spool(spool_path),
        )
    except JobStoreFull as exc:
        raise HTTPException(
            status_code=503,
            detail=str(exc),
            headers={"Retry-After": "5"},
        )


@router.get("/api/v1/models")
async def list_models(request: Request, caller_name: Optional[str] = Depends(_require_key)):
    cfg = request.app.state.config
    registry = request.app.state.domains
    default_cfg = build_domain_config(
        cfg, registry.default_domain,
    )
    builtin = registry.builtins
    models_dir = _models.bundled_dir()
    onnx_files = sorted(p.name for p in models_dir.glob("*.onnx") if p.is_file())
    result = {
        "version": __version__,
        "domains": registry.version_payload()["domains"],
        "defaults": {
            "ocr_model":    Path(default_cfg.ocr_model).name,
            "layout_model": Path(default_cfg.layout_model).name,
            "height_scale": default_cfg.height_scale,
            "orientation": default_cfg.orientation,
            "orientation_model": default_cfg.orientation_model,
            "orientation_threshold": default_cfg.orientation_threshold,
            "orientation_probe": default_cfg.orientation_probe,
            "orientation_recheck": default_cfg.orientation_recheck,
            "orientation_recheck_conf": default_cfg.orientation_recheck_conf,
            "orientation_recheck_chars": default_cfg.orientation_recheck_chars,
            "contrast": default_cfg.contrast,
            "contrast_ink": default_cfg.contrast_ink,
            "showthrough": default_cfg.showthrough,
        },
        "kramarky": {
            "ocr_model":    Path(builtin["kramarky"].ocr_model).name,
            "layout_model": Path(builtin["kramarky"].layout_model).name,
        },
        "handwritten": {
            "ocr_model":    Path(builtin["handwritten"].ocr_model).name,
            "layout_model": Path(builtin["handwritten"].layout_model).name,
        },
        "available": {
            "ocr_models":    [f for f in onnx_files if "rec-" in f and ".style." not in f],
            "layout_models": [f for f in onnx_files if "dec-" in f],
            "orientation_models": [f for f in onnx_files if f.startswith("orient-")],
        },
        "formats": sorted(ALLOWED_FMTS),
        "selectable_via_domain": registry.names(),
    }
    for name, domain in registry.domains.items():
        if domain.pack:
            result[name] = {
                "ocr_model": Path(domain.ocr_model).name,
                "layout_model": Path(domain.layout_model).name,
            }
    return result


@router.get("/api/v1/version")
async def version_info(request: Request, caller_name: Optional[str] = Depends(_require_key)):
    return request.app.state.domains.version_payload()


def _reject_if_full(request: Request) -> None:
    if not request.app.state.store.has_capacity():
        raise HTTPException(
            status_code=503,
            detail=f"queue full (>= {request.app.state.config.max_queue})",
            headers={"Retry-After": "5"},
        )


async def _ingest_upload(request: Request, upload: UploadFile,
                         domain: Optional[str],
                         fmt: Optional[str], role_classifier: Optional[bool],
                         caller_name: Optional[str],
                         source_identifier: Optional[str] = None,
                         alto_profile: Optional[str] = None,
                         physical_img_nr: Optional[int] = None,
                         orientation: Optional[str] = None,
                         orientation_threshold: Optional[float] = None,
                         contrast: Optional[str] = None,
                         showthrough: Optional[bool] = None,
                         articles: Optional[bool] = None) -> str:
    _reject_if_full(request)
    cfg = request.app.state.config
    spool_path = await _read_upload(upload, cfg.spool_dir)
    submitted = False
    try:
        job_id = _submit(
            request,
            spool_path,
            upload.filename or "page",
            domain,
            caller=caller_name,
            fmt=fmt,
            role_classifier=role_classifier,
            source_identifier=source_identifier,
            alto_profile=alto_profile,
            physical_img_nr=physical_img_nr,
            orientation=orientation,
            orientation_threshold=orientation_threshold,
            contrast=contrast,
            showthrough=showthrough,
            articles=articles,
        )
        submitted = True
        return job_id
    finally:
        if not submitted:
            _unlink_spool(spool_path)


@router.post("/api/v1/process")
async def process_image(
    request: Request,
    image: UploadFile = File(...),
    domain: Optional[str] = Form(None),
    fmt: Optional[str] = Form(None),
    role_classifier: Optional[bool] = Form(None),
    source_identifier: Optional[str] = Form(None),
    alto_profile: Optional[str] = Form(None),
    physical_img_nr: Optional[int] = Form(None),
    orientation: Optional[str] = Form(None),
    orientation_threshold: Optional[float] = Form(None),
    contrast: Optional[str] = Form(None),
    showthrough: Optional[bool] = Form(None),
    articles: Optional[bool] = Form(None),
    caller_name: Optional[str] = Depends(_require_key),
):
    job_id = await _ingest_upload(request, image, domain, fmt,
                                  role_classifier, caller_name,
                                  source_identifier=source_identifier,
                                  alto_profile=alto_profile,
                                  physical_img_nr=physical_img_nr,
                                  orientation=orientation,
                                  orientation_threshold=orientation_threshold,
                                  contrast=contrast,
                                  showthrough=showthrough,
                                  articles=articles)
    return {"job_id": job_id, "status": "queued"}


@router.get("/api/v1/status/{job_id}")
async def get_status(job_id: str, request: Request, caller_name: Optional[str] = Depends(_require_key)):
    store = request.app.state.store
    job = store.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    return {
        "job_id":      job.id,
        "status":      job.status,
        "created_at":  job.created_at.isoformat(),
        "started_at":  job.started_at.isoformat() if job.started_at else None,
        "finished_at": job.finished_at.isoformat() if job.finished_at else None,
        "mean_conf":   job.mean_conf,
        "n_lines":     job.n_lines,
        "orientation_angle": job.orientation_angle,
        "orientation_confidence": job.orientation_confidence,
        "orientation_classifier_confidence": job.orientation_classifier_confidence,
        "orientation_method": job.orientation_method,
        "outputs":     job.outputs,
        "error":       job.error,
    }


def _result_response(store, job_id: str, which: Optional[str] = None) -> Response:
    if which is not None and which not in ALLOWED_WHICH:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown which '{which}'. Allowed: {sorted(ALLOWED_WHICH)}",
        )
    job = store.get(job_id)
    if job is not None:
        if job.status == "failed":
            raise HTTPException(status_code=job.error_status, detail=job.error or "Processing failed")
        if job.status not in ("done", "queued", "running"):
            raise HTTPException(status_code=404, detail="Job not found")
        if job.status != "done":
            raise HTTPException(status_code=202, detail=f"Job status: {job.status}")
    path = store.get_result_path(job_id, which)
    if path is None:
        raise HTTPException(status_code=404, detail="Result not found")
    if path.suffix.lower() == ".pdf":
        return FileResponse(path, media_type="application/pdf", filename=path.name)
    if path.suffix.lower() == ".zip":
        return FileResponse(path, media_type="application/zip", filename=path.name)
    content = path.read_text(encoding="utf-8")
    media_type = {".txt": "text/plain; charset=utf-8",
                  ".json": "application/json; charset=utf-8"}.get(path.suffix, "text/xml; charset=utf-8")
    return PlainTextResponse(content, media_type=media_type)


@router.get("/api/v1/result/{job_id}", response_class=PlainTextResponse)
async def get_result(job_id: str, request: Request,
                     which: Optional[str] = Query(None),
                     caller_name: Optional[str] = Depends(_require_key)):
    return _result_response(request.app.state.store, job_id, which)


@router.post("/upload")
async def upload_legacy(
    request: Request,
    file: UploadFile = File(...),
    domain: Optional[str] = Form(None),
    fmt: Optional[str] = Form(None),
    role_classifier: Optional[bool] = Form(None),
    source_identifier: Optional[str] = Form(None),
    alto_profile: Optional[str] = Form(None),
    physical_img_nr: Optional[int] = Form(None),
    orientation: Optional[str] = Form(None),
    orientation_threshold: Optional[float] = Form(None),
    contrast: Optional[str] = Form(None),
    showthrough: Optional[bool] = Form(None),
    articles: Optional[bool] = Form(None),
    caller_name: Optional[str] = Depends(_require_key),
):
    job_id = await _ingest_upload(request, file, domain, fmt,
                                  role_classifier, caller_name,
                                  source_identifier=source_identifier,
                                  alto_profile=alto_profile,
                                  physical_img_nr=physical_img_nr,
                                  orientation=orientation,
                                  orientation_threshold=orientation_threshold,
                                  contrast=contrast,
                                  showthrough=showthrough,
                                  articles=articles)
    return {"id": job_id}


@router.get("/status/{job_id}")
async def status_legacy(job_id: str, request: Request, caller_name: Optional[str] = Depends(_require_key)):
    store = request.app.state.store
    job = store.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    return {
        "id":    job.id,
        "state": "success" if job.status == "done" else job.status,
        "mean_conf": job.mean_conf,
        "n_lines":   job.n_lines,
        "orientation_angle": job.orientation_angle,
        "orientation_confidence": job.orientation_confidence,
        "orientation_classifier_confidence": job.orientation_classifier_confidence,
        "orientation_method": job.orientation_method,
        "error": job.error or "",
    }


@router.get("/download/{job_id}", response_class=PlainTextResponse)
async def download_legacy(job_id: str, request: Request,
                          which: Optional[str] = Query(None),
                          caller_name: Optional[str] = Depends(_require_key)):
    return _result_response(request.app.state.store, job_id, which)
