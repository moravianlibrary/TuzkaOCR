# TuzkaOCR

Lightweight OCR pipeline for scanned page and document images, optimized for CPU inference.
It detects page layout and text lines, runs line-level recognition, maps recognized words
back to source-image coordinates, and returns ALTO XML or PAGE XML with word bounding boxes,
plain text, or searchable PDFs.

Around 13 MB of model artifacts per domain, no GPU required, and it runs anywhere ONNX
Runtime runs.

## What it does

- Page OCR for scanned books, archival material, and historical documents.
- Three material domains: printed, kramarky broadsheets, and handwriting (Czech, and
  German Kurrent/Sütterlin).
- ALTO XML output with page, block, line, and word coordinates, plus explicit model
  provenance.
- PAGE XML output with line baselines and polygons, for Transkribus, eScriptorium and OCR-D.
- Searchable PDF output with an invisible text layer; PDF input keeps the original pages.
- A point-and-click browser app (`tuzkaocr app`) for people who do not use a terminal.
- A command-line tool for single pages and batch directories.
- A FastAPI service with asynchronous job processing, and CPU and GPU container images.
- Optional API-key authentication, single-key or per-caller.

## How a page is processed

1. Load the image with OpenCV.
2. Detect regions, baselines, and line heights with the layout model.
3. Extract perspective-corrected line crops.
4. For handwritten pages, read all line styles first, then recognize each line
   with the page-level style. Other domains recognize each line directly.
5. Assemble ALTO XML, PAGE XML, plain text, or a searchable PDF.

## Quickstart

```bash
git clone https://github.com/moravianlibrary/TuzkaOCR.git
cd TuzkaOCR
python3 -m venv .venv && source .venv/bin/activate
pip install .
tuzkaocr page.jpg --format txt --out page.txt
tuzkaocr scan.pdf --format pdf --out scan-searchable.pdf
```

!!! tip "New to the command line?"
    [Step by step, no experience needed](beginners.md) installs TuzkaOCR with one copied
    line and then works in the browser with `tuzkaocr app` — no typing of file names or
    options.

[Full installation instructions](install.md){ .md-button .md-button--primary }
[CLI reference](cli.md){ .md-button }

## Where to go next

| If you want to | Read |
|---|---|
| Install and run it locally | [Installation](install.md) then [CLI](cli.md) |
| Do that without using a terminal before | [Step by step, no experience needed](beginners.md) · [česky](zacatecnici.md) |
| OCR pages over HTTP | [HTTP API](api.md) |
| Deploy it as a service | [Docker](docker.md) |
| Tune threads, memory, or limits | [Configuration](configuration.md) |
| Pick the right model for your material | [Models and domains](models.md) |
| Parse the output | [Output formats](output-formats.md) |
| Fix something that broke | [Troubleshooting](troubleshooting.md) |

## Contact

TuzkaOCR is developed at the Moravian Library in Brno. Questions, problems and feedback:

- Filip Bím — [filip.bim@mzk.cz](mailto:filip.bim@mzk.cz)
- Martina Dvořáková — [dvorakovam@mzk.cz](mailto:dvorakovam@mzk.cz)

## Licensing

The source code is licensed under the Apache License 2.0. The model artifacts in
`tuzkaocr/models/` are licensed separately under **CC BY-NC-SA 4.0** — non-commercial use
only. See `LICENSE`, `NOTICE`, and `tuzkaocr/models/LICENSE` in the repository.
