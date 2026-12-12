# Command line

```
tuzkaocr <input> [options]
```

`<input>` is an image or PDF file, or a directory when `--batch` is given. Recognized
extensions in batch mode are `.jpg`, `.jpeg`, `.png`, `.tif`, `.tiff`, and `.pdf`.

From a checkout without installing, use `python cli.py` in place of `tuzkaocr`.

The information flags do not need an input image:

```bash
tuzkaocr --version
tuzkaocr --list-domains
tuzkaocr --check-domains
```

## Browser app

```
tuzkaocr app [--port N] [--no-browser]
```

Starts a small web server on `127.0.0.1` and opens it in the default browser: browse
folders, tick pages, choose the document type and the formats (plain text, ALTO, PAGE XML,
searchable PDF), read, and
view each scan next to its text. It is the [beginners' route](beginners.md#step-3-start-the-app)
and needs no options.

| Option | Effect |
|---|---|
| `--port N` | Listen on port `N` instead of a free port chosen at random |
| `--no-browser` | Do not open a browser; open the printed address yourself |

- It listens on `127.0.0.1` only, so other computers cannot reach it. The printed address
  carries a random key; requests without it, or with another `Host` header, are refused.
- Results go to a `TuzkaOCR` folder inside the scans folder, or to a folder chosen in the
  app. When the scans folder is read-only, they go to `Documents/TuzkaOCR/<folder name>`.
  Files are named as in batch mode: `page.txt`, `page.alto.xml`, `page.page.xml`, `page.pdf`.
- Pages are read one at a time in the app's process, with up to 4 ONNX and line threads.
  The output is the same as `tuzkaocr page.jpg --format multi` with the same domain, and
  PAGE XML the same as `--format page`. Every ticked format comes from one OCR pass.
- The document types are the built-in `print`, `handwritten` and `kramarky` domains plus
  every loaded [custom domain pack](custom-domains.md), shown with its `title` and
  `description`. Packs are read when the app starts.
- It reads the same environment variables as the CLI. Progress is printed to the terminal
  as `[i/total] name time ETA`.

PDF files can be selected in the app. Choosing **Searchable PDF** keeps the original PDF and
adds a searchable text layer. For every PDF input the app also saves the combined text, which
its preview shows. ALTO and PAGE XML from a PDF are saved once per page, as
`scan_p0001.alto.xml` and `scan_p0001.page.xml`. While a PDF is read the progress bar names the page in progress, and
**Stop** takes effect after that page without saving a partial result for the file.

## Single page

=== "ALTO XML"

    ```bash
    tuzkaocr page.jpg --out result.alto.xml
    ```

    ```
    Done in 2.4s — 412 words → result.alto.xml
    ```

=== "Plain text"

    ```bash
    tuzkaocr page.jpg --format txt --out result.txt
    ```

    ```
    Done in 2.3s — 37 lines → result.txt
    ```

=== "PAGE XML"

    ```bash
    tuzkaocr page.jpg --format page --out result.page.xml
    ```

    ```
    Done in 1.4s — 412 words → result.page.xml
    ```

=== "ALTO and text at once"

    ```bash
    tuzkaocr page.jpg --format multi --out page
    ```

    ```
    Done in 2.4s — 412 words, 37 lines → page.alto.xml, page.txt
    ```

    With `--format multi`, `--out` is a **stem** — the suffixes `.alto.xml` and `.txt` are
    appended. Both outputs come from a single OCR pass.

=== "Several formats"

    ```bash
    tuzkaocr page.jpg --format alto,page,txt --out page
    ```

    ```
    Done in 2.5s — 37 lines → page.alto.xml, page.page.xml, page.txt
    ```

    Any of `alto`, `page`, `txt` and `pdf`, joined by commas, from a single OCR pass.
    `--out` is a stem here too.

When `--out` is omitted, the output is written next to the input image with the suffix
replaced: `page.jpg` becomes `page.alto.xml`, `page.page.xml`, `page.txt`, `page.pdf`, or ALTO
and text with `multi`. For a PDF input with `--format pdf`, if the derived PDF name would be
the input itself, the result is written as `<name>.ocr.pdf` instead, for example
`scan.pdf` becomes `scan.ocr.pdf`.

### Searchable PDF and PDF input

```bash
tuzkaocr scan.jpg --format pdf
tuzkaocr scan.pdf --format pdf --pdf-dpi 300
tuzkaocr scan.pdf --format txt
tuzkaocr scan.pdf --format alto
```

PDF input is OCR'd page by page. `pdf` overlays invisible searchable text on the original
pages. `txt` combines page text with form-feed separators. `alto` and `page` create one file
per page, for example `scan_p0001.alto.xml`; `multi` creates per-page ALTO and one combined
text file. Existing text in a PDF is ignored for OCR. The default rendering resolution is
`TUZKAOCR_PDF_DPI` (300); use `--pdf-dpi` to override it. A PDF over the configured page limit
is rejected. With no `--out`, `scan.pdf --format pdf` writes `scan.ocr.pdf` so the source is
preserved. An explicit `--out` equal to the input PDF is refused; choose a different path.

## Choosing a domain

`--domain` selects the model pair and matters more than any other setting — see
[Models and domains](models.md). Built-in and installed pack names are accepted. See
[Custom domain packs](custom-domains.md) for installation and version reporting.

```bash
tuzkaocr letter.jpg --domain handwritten --format txt --out letter.txt
```

| `--domain` | Material |
|---|---|
| `default`, `print` | Printed books and general scans |
| `kramarky` | Kramarky broadsheet prints (a narrow, specialised domain) |
| `handwritten` | Czech handwriting and German Kurrent / Sütterlin script |
| `<pack-name>` | A loaded custom domain pack |

When a pack is marked as the default, `default` selects it. `print` and `printed` always
select the built-in print domain, so `--domain print` bypasses a default pack.

## Batch processing

```bash
tuzkaocr input_pages/ \
  --batch \
  --format txt \
  --domain kramarky \
  --out-dir results/ \
  --workers 2
```

```
Processing 148 images with 2 worker(s)...
[   1/ 148] 0001.jpg 3.4s  ETA 4.2m
[   2/ 148] 0002.jpg 3.1s  ETA 4.0m
...
Done: 147/148 OK, 1 errors, total 268.1s (1.8s/page)
```

Outputs are named after each input's stem. Budget about **1.3 GiB per worker** (see
[memory](configuration.md#memory)). A failing page is reported and the batch continues.

## Options

### Input and output

| Option | Default | Effect |
|---|---|---|
| `--out` | *derived from input* | Output file for a single input; a stem when `--format multi` or a list of formats; an explicit path equal to a PDF input is refused |
| `--out-dir` | `results` | Output directory in batch mode |
| `--format` | `alto` | `alto`, `page` (PAGE XML), `pdf` (searchable PDF), `txt`, `multi` (ALTO and text), or several of `alto`, `page`, `txt`, `pdf` joined by commas |
| `--pdf-dpi` | `TUZKAOCR_PDF_DPI` or `300` | Render PDF pages at this resolution |
| `--batch` | off | Treat the input as a directory of images and PDFs |

### ALTO output

| Option | Default | Effect |
|---|---|---|
| `--alto-profile` | `ndk` | `ndk` (Czech NDK ingest profile) or `basic` (simpler layout for existing consumers) |
| `--alto-agency` | *unset* | Institution running the OCR, written as `processingAgency` |
| `--alto-lang` | *detected* | Force the `LANG` value |
| `--alto-dpi` | *from the image* | Force the resolution used for `FONTSIZE` |
| `--alto-page-width-mm` | *unset* | Physical page width; the resolution is derived from it when the image records none |
| `--source-identifier` | *none* | Identifier of the source image, written as `fileIdentifier` (single image only) |
| `--physical-img-nr` | *from the filename* | Page number within the volume, >=1 (single image only) |
| `--ndk-warn` | off | Report NDK fields that could not be filled |

```bash
tuzkaocr page.jpg --out result.alto.xml \
    --alto-agency "Moravian Library" \
    --source-identifier page-0007
```

None of these are needed for ordinary OCR. See [Configuration](configuration.md#alto-output).

### Model selection

| Option | Default | Effect |
|---|---|---|
| `--domain` | `default` | Built-in domain or loaded custom pack name; see [custom domain packs](custom-domains.md) |
| `--layout-model` | *per domain* | Override the layout model, by bundled filename or path |
| `--ocr-model` | *per domain* | Override the recognition model, by bundled filename or path |
| `--vocab` | `vocab.json` | Override the recognizer character set |

`--layout-model` and `--ocr-model` replace one half of the chosen domain's pair.

### Performance

| Option | Default | Effect |
|---|---|---|
| `--workers` | `2` | Parallel page processes (batch mode only) |
| `--ocr-threads` | `4` | ONNX Runtime intra-op threads |
| `--line-workers` | `4` | Parallel line-recognition threads within one page |
| `--device` | `cpu` | `cpu`, `cuda`, or `auto` |

`--device auto` uses CUDA only when `onnxruntime-gpu` is installed.

### Quality

| Option | Default | Effect |
|---|---|---|
| `--height-scale` | `TUZKAOCR_HEIGHT_SCALE` (`1.0`) | Multiply predicted line heights; try `1.5` if crops clip ascenders |
| `--no-adaptive` | `TUZKAOCR_ADAPTIVE_DOWNSAMPLE` (on) | Use the fixed layout downsample instead of sizing it to the page's text |
| `--reading-order` | `columns` | Block order on printed pages: `columns` or `basic` |
| `--no-large-text` | *large text on* | Skip the extra layout pass for mastheads and other very large text |
| `--no-showthrough` | *show-through removal on* | Keep faint mirrored text showing through from the reverse side; see [show-through](configuration.md#show-through) |
| `--role-classifier` | off | Tag each line with a structural role in the ALTO output |
| `--articles` | off | **Beta.** Detect newspaper articles and their titles and write `<name>.articles.json` next to the ALTO; see [articles](output-formats.md#articles-beta) |
| `--contrast` | `off` | `off`, `on`, `auto` or `line`; see [contrast normalisation](configuration.md#contrast-normalisation) |

`--no-adaptive`, `--reading-order`, `--no-large-text` and `--no-showthrough` affect the printed
domain only; see
[Configuration](configuration.md#adaptive-downsampling). For roles see
[Output formats](output-formats.md#line-roles).

### Page orientation

| Option | Default | Effect |
|---|---|---|
| `--orientation` | `off` | `auto` rotates sideways and upside-down pages upright |
| `--orientation-threshold` | `0.9` | Below this classifier confidence, all four angles are tried |
| `--orientation-probe` | `on` | `off` trusts the classifier alone |

The CLI prints the chosen angle and method after each page. See
[page orientation](configuration.md#page-orientation).

## Environment variables

An environment variable sets the default; a flag overrides it for that run:

```bash
TUZKAOCR_OCR_THREADS=8 tuzkaocr page.jpg --out result.alto.xml
```

The full list is in [Configuration](configuration.md).

### Domain information

| Flag | Effect |
|---|---|
| `--version` | Show the core version and active default pack, if any |
| `--list-domains` | List built-in, loaded, and skipped domains |
| `--check-domains` | Validate pack manifests, checksums, recognizers, and vocabularies; exits non-zero for invalid packs |
