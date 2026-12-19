# Output formats

Four formats, chosen with `--format` on the CLI or the `fmt` field on the API: `alto`,
`page`, `pdf` and `txt`. Several can be asked for at once, joined by commas (`alto,page,txt`);
`multi` is short for `alto,txt`.

## Plain text

One line of recognized text per detected line, in reading order, UTF-8 encoded. No
coordinates, no confidence, no structure. Blocks are separated by a blank line.

Hyphenated words keep their hyphen and line break.

For PDF input, `txt` combines every page in one file and separates pages with a form feed
(`\f`).

## Searchable PDF

Choose `--format pdf` for an image or PDF input. The result has the page image as its visible
layer and an invisible text layer positioned from the OCR word boxes. Search and text
extraction use that text layer; it does not change how the page looks. For JPEG input the
original JPEG bytes are embedded unchanged, unless the file carries an EXIF orientation that
rotates or mirrors it; such a JPEG is turned upright and re-encoded. Other image formats are
encoded as JPEG at quality 90. Page size follows image DPI when available and otherwise uses 300 DPI.

For PDF input, TuzkaOCR keeps the original PDF pages, their image quality and page geometry,
then adds the new text as a form overlay. Existing PDF text is ignored during OCR. Existing
invisible text objects are removed before the new layer is added so an old OCR layer does not
duplicate search results. Visible vector text remains part of the original page. The
`TUZKAOCR_MAX_PDF_PAGES` and `TUZKAOCR_PDF_DPI` settings are described in
[Configuration](configuration.md#pdf-input).

ALTO and PAGE output from a PDF is written once per page as `<stem>_p0001.alto.xml` or
`<stem>_p0001.page.xml`, with four-digit, one-based page numbers. `multi` writes one ALTO file
per page and one combined `<stem>.txt` with form-feed page separators. `txt` alone writes only
the combined text file.

Line-end hyphenated words are joined in the searchable layer. Both halves stay selectable
where they are printed, and the first half carries the joined word as PDF `ActualText`.
TuzkaOCR uses ALTO `SUBS_CONTENT` when it is present and joins the two fragments as a fallback
when it is not. Viewers that honour `ActualText` (Chrome, Edge, Evince, Okular) copy the joined
word, followed by an invisible zero-width space where the second half sits; viewers that
ignore it (Firefox) copy the word as printed, with its hyphen. The visible PDF page is
unchanged.

## ALTO XML

[ALTO](https://www.loc.gov/standards/alto/) 4, declaring schema version 4.4. All coordinates
are in **pixels** of the source image and every rectangle is clipped to the page bounds.

### Page orientation

With [orientation](configuration.md#page-orientation) enabled, coordinates stay in the
source image and text on a rotated page is in upright reading order. Its `TextBlock`
elements carry the standard `ROTATION` attribute, counter-clockwise in degrees: a page
scanned turned 90° clockwise gives `ROTATION="270"`.

### Profiles

Selected with `--alto-profile` (CLI), the `alto_profile` form field (API), or
`TUZKAOCR_ALTO_PROFILE` server-wide. An unknown value is rejected.

| Profile | What it is |
|---|---|
| `ndk` **(default)** | Output aimed at the Czech NDK ingest profile: `Processing` provenance, source image information, `Styles`, the four page margins, `LANG`, word and character confidence, hyphenation, `SP` with coordinates. Choosing it does not by itself make a file NDK-compliant — see [Configuration](configuration.md#alto-output) and the [remaining limitations](#ndk-profile-remaining-limitations). |
| `basic` | A simpler layout for existing consumers: `OCRProcessing` provenance, `PrintSpace` covering the whole page, bare `<SP/>`, positional identifiers, `PHYSICAL_IMG_NR="1"` unless given explicitly. |

### Structure

The `ndk` profile:

```
alto SCHEMAVERSION="4.4"
├── Description
│   ├── MeasurementUnit                pixel
│   ├── sourceImageInformation
│   │   ├── fileName                   the source image filename
│   │   └── fileIdentifier             only when a source identifier is given
│   ├── Processing ID="IdPreOperationN" one per image transformation actually applied
│   ├── Processing ID="IdLayout"
│   └── Processing ID="IdRecognition"
├── Styles
│   ├── TextStyle ID="TS1" [FONTFAMILY] FONTSIZE   only when the resolution is known
│   └── ParagraphStyle ID="PS_Left" ALIGN="Left"
├── Tags                               only when roles are enabled
└── Layout
    └── Page ID="P1" WIDTH HEIGHT PHYSICAL_IMG_NR [LANG] ACCURACY PC
        ├── TopMargin    ID="P1_TM0001" HPOS VPOS WIDTH HEIGHT
        ├── LeftMargin   ID="P1_LM0001" …
        ├── RightMargin  ID="P1_RM0001" …
        ├── BottomMargin ID="P1_BM0001" …
        └── PrintSpace   ID="P1_PS0001" HPOS VPOS WIDTH HEIGHT
            └── TextBlock ID="P1_TB0001" STYLEREFS HPOS VPOS WIDTH HEIGHT [LANG]
                ├── Shape → Polygon POINTS      the detected region outline
                └── TextLine ID="P1_TL0001" STYLEREFS HPOS VPOS WIDTH HEIGHT [LANG TAGREFS]
                    ├── String ID="P1_ST0001" CONTENT HPOS VPOS WIDTH HEIGHT
                    │          [WC CC LANG SUBS_TYPE SUBS_CONTENT]
                    ├── SP ID="P1_SP0001" HPOS VPOS WIDTH
                    └── HYP CONTENT [HPOS VPOS WIDTH]   at most one, last in the line
```

The `basic` profile:

```
alto SCHEMAVERSION="4.4"
├── Description
│   ├── MeasurementUnit                pixel
│   ├── OCRProcessing ID="IdLayout"
│   └── OCRProcessing ID="IdRecognition"
├── Tags                               only when roles are enabled
└── Layout
    └── Page ID="page_<stem>" WIDTH HEIGHT PHYSICAL_IMG_NR
        └── PrintSpace                 the whole page
            └── TextBlock ID="block_0"
                └── TextLine ID="line_0_0" [TAGREFS]
                    ├── String ID="word_0_0_0" CONTENT HPOS VPOS WIDTH HEIGHT
                    └── SP
```

If your code matches the `basic` identifiers, pin `--alto-profile basic`. Lines with no
recognized text are dropped.

### Page number

`Page/@PHYSICAL_IMG_NR` is the page's sequential number within the volume, and ALTO requires
it. In the `ndk` profile it comes from, in order:

1. `--physical-img-nr` (CLI) or the `physical_img_nr` form field (API).
2. A trailing number of at most five digits in the source filename: `pr_0007.jp2` → 7,
   `123456_006.tif` → 6. Names like `IMG_20240115.jpg` or `0007_recto.jp2` are not used.
3. `1`.

`--ndk-warn` reports pages that fell back to `1`.

### Print space and margins

`PrintSpace` is the bounding box of the body text; the four margins are the strips around it
and are always present, zero-sized when the text reaches that edge.

With [role classification](#line-roles) enabled, blocks that are mostly `header` lines move
into `TopMargin`, and mostly `footer` or `page_number` lines into `BottomMargin` — but only if
they sit clear of the body text. Without roles, every block stays in the print space.

### Model provenance

Each `Processing` element records one stage: `IdLayout` and `IdRecognition`, with the
package version and the model name, preceded by one numbered `IdPreOperation1`,
`IdPreOperation2`, … for each transformation actually applied to the image before OCR:

- **rotation**, when orientation detection (`TUZKAOCR_ORIENTATION=auto`) turned the page
  upright; the settings give the angle, and coordinates still refer to the original image
- **page contrast**, when `TUZKAOCR_CONTRAST=on`, or `auto` on a faint page, stretched the
  page's gray levels; the settings give the ink and paper levels that were stretched
- **line contrast**, when `TUZKAOCR_CONTRAST=line` stretched each line image before
  recognition

A page with none of these has no `IdPreOperation` element. Downsampling for layout analysis is
internal and is not recorded.

```xml
<Processing ID="IdRecognition">
  <processingCategory>contentGeneration</processingCategory>
  <processingDateTime>2026-09-03T07:55:26+00:00</processingDateTime>
  <processingAgency>Moravian Library</processingAgency>
  <processingStepDescription>recognition</processingStepDescription>
  <processingSoftware>
    <softwareCreator>tuzkaocr</softwareCreator>
    <softwareName>TuzkaOCR</softwareName>
    <softwareVersion>1.15.0</softwareVersion>
    <applicationDescription>recognition model rec-fineliner-v1</applicationDescription>
  </processingSoftware>
</Processing>
```

`processingAgency` is written only when `TUZKAOCR_ALTO_AGENCY` is set. The `basic` profile
writes two `OCRProcessing` elements instead. For output processed with a custom pack,
`softwareVersion` includes the pack name and version as build metadata, for example
`1.15.0+sk-theses.1.0`, and `applicationDescription` also records `domain sk-theses 1.0.0`.
Built-in output keeps the core version alone. PAGE XML uses the combined version in `Creator`
and adds a `domain` metadata item for pack output.

### Confidence

| Attribute | Where | Scale |
|---|---|---|
| `WC` | `String` | 0 = uncertain … 1 = certain |
| `CC` | `String` | one digit per character of `CONTENT`, **0 = certain … 9 = uncertain** |
| `ACCURACY` | `Page` | 0–100 |
| `PC` | `Page` | 0–1 |

These are model confidences, **not** measured accuracy.

### Hyphenation

A word broken across a line end within one text block is recorded as two fragments plus the
whole word:

```xml
<String CONTENT="roz" … SUBS_TYPE="HypPart1" SUBS_CONTENT="rozhodnutí"/>
<HYP CONTENT="-" …/>
</TextLine>
<TextLine …>
  <String CONTENT="hodnutí" … SUBS_TYPE="HypPart2" SUBS_CONTENT="rozhodnutí"/>
```

A hyphen with no continuation (for example on the last line of a block) stays inside
`CONTENT`.

### Styles

`ParagraphStyle/@ALIGN` (`Left`, `Right`, `Center`, `Block`) is measured from each block's
line edges.

`FONTSIZE` is estimated from line height and the scan resolution, one `TextStyle` per point
size. The resolution comes from `TUZKAOCR_ALTO_DPI`, then the image metadata (values below
100 dpi are ignored), then `TUZKAOCR_ALTO_PAGE_WIDTH_MM`. With no resolution, no `TextStyle`
is written.

`FONTFAMILY` is written only when `TUZKAOCR_ALTO_FONTFAMILY` is set.

### Language

In the `ndk` profile, `LANG` is detected from the recognized text of the page by the bundled
`lang-A-v1` model (see [Models](models.md#language-identification)): Czech, German, English,
Slovak, Polish or Latin, as ISO 639-1 codes. One language is chosen per page and written on
`Page`, `TextBlock`, `TextLine` and `String`.

`LANG` is omitted when the page is in another language or has too little text (fewer than 25
words, or fewer than 8 distinct ones). Set `TUZKAOCR_ALTO_LANG` (or `--alto-lang`) to force a
value instead.

### Line roles

With role classification enabled, each line is tagged `body`, `heading`, `header`, `footer`,
or `page_number`. Roles surface as `StructureTag` elements in a top-level `<Tags>` block,
referenced from each `TextLine` by `TAGREFS`:

```xml
<Tags>
  <StructureTag ID="ROLE_heading" LABEL="heading"/>
</Tags>
...
<TextLine ID="P1_TL0001" … TAGREFS="ROLE_heading">
  <String ID="P1_ST0001" CONTENT="KRAMARSKA" …/>
  <SP ID="P1_SP0001" …/>
  <String ID="P1_ST0002" CONTENT="PISEN" …/>
</TextLine>
```

An untagged line means `body`. When the classifier is not confident, the line stays
`body`, so mistakes show up as missing roles rather than wrong ones. In the `ndk` profile roles
also drive [margin placement](#print-space-and-margins).

Enable with `--role-classifier` (CLI), `role_classifier=true` (API), or
`TUZKAOCR_ROLE_CLASSIFIER=true`. For PAGE see [Roles and region types](#roles-and-region-types).

### NDK profile: remaining limitations

These NDK requirements are not produced by TuzkaOCR:

- **`ComposedBlock`, `Illustration`, `GraphicalElement`** — only text is detected. A page that
  is only an illustration gets an empty `PrintSpace`.
- **`FONTSTYLE`** — bold, italic and small caps are not detected.
- **`ALTERNATIVE`** — no alternative readings are produced.
- **`ROTATION`, `POSITION`, `QUALITY` on `Page`** — not detected (rotation goes on `TextBlock`).
- **`StructureTag/@TYPE`** — line roles have no controlled vocabulary; only `ID` and `LABEL`
  are written.
- **`TextBlock` in `LeftMargin` / `RightMargin`** — marginalia stay in the print space.

These are written only when configured or detectable: `processingAgency`, `FONTFAMILY`,
`FONTSIZE` (needs a resolution), `LANG` and `PHYSICAL_IMG_NR` — see
[Configuration](configuration.md#alto-output).

## PAGE XML

[PAGE](https://github.com/PRImA-Research-Lab/PAGE-XML) in the 2019-07-15 schema, the format
read by Transkribus, eScriptorium, Kraken and OCR-D tools. All coordinates are in **pixels**
of the source image and every point is clipped to the page. The output validates against
the official `pagecontent.xsd`.

Unlike ALTO, PAGE keeps the detected line geometry: each `TextLine` carries its baseline and
the oriented quadrilateral it was read from, so skewed and curved lines survive a round trip
into a correction tool. The `--alto-*` options and `alto_profile` have no effect on it.

### Structure

```
PcGts
├── Metadata
│   ├── Creator                        TuzkaOCR <version>
│   ├── Created / LastChange
│   ├── MetadataItem type="processingStep" name="layout"       value=<layout model>
│   ├── MetadataItem type="processingStep" name="recognition"  value=<recognition model>
│   └── MetadataItem type="processingStep" name="domain"       value=<pack name and version>
└── Page imageFilename imageWidth imageHeight [primaryLanguage]
    ├── ReadingOrder → OrderedGroup → RegionRefIndexed index regionRef
    └── TextRegion id="r0001" type custom="readingOrder {index:0;}"
        ├── Coords points                  the detected region outline
        ├── TextLine id="r0001_l0001" custom="readingOrder {index:0;}"
        │   ├── Coords points              the line quadrilateral
        │   ├── Baseline points            the detected baseline
        │   ├── Word id="r0001_l0001_w0001"
        │   │   ├── Coords points          the word rectangle
        │   │   └── TextEquiv conf → Unicode
        │   └── TextEquiv conf → Unicode   the line text
        └── TextEquiv → Unicode            the region's lines joined by newlines
```

Regions appear in [reading order](configuration.md#reading-order). `conf` is the same
0–1 confidence as ALTO `WC`. PAGE has no hyphenation markup. `primaryLanguage` comes from the
same detector as ALTO [`LANG`](#language).

### Roles and region types

With [role classification](#line-roles) enabled, a region's `type` is the dominant role of
its lines — `heading`, `header`, `footer`, or `page-number` — and `paragraph` otherwise.
Each non-body line also carries it in the Transkribus-style `custom` attribute:

```xml
<TextLine id="r0001_l0001" custom="readingOrder {index:0;} structure {type:heading;}">
```

Without roles every region is `paragraph`.

## Both at once

`multi` produces ALTO and text from a **single OCR pass**. On the CLI `--out` becomes a stem
(`page` → `page.alto.xml`, `page.txt`); on the API `?which=alto|txt` selects the download.
PAGE XML is not part of `multi`.

For any other set, join the formats with commas: `--format alto,page,txt` on the CLI (`--out`
is a stem again), `fmt=alto,page,txt` on the API with `?which=alto|page|txt|pdf`, or tick them
in the [browser app](cli.md#browser-app). Everything comes from the same OCR pass. From a PDF,
ALTO and PAGE are one file per page; the API sends them as a
[ZIP archive](api.md#pdf-uploads-with-alto-or-page-xml).

## Articles (beta)

`--articles` on the CLI, or `articles=true` on the [API](api.md#getting-the-articles-beta), groups
the text lines of a newspaper page into articles and links each article to its title. The result is
a separate JSON document: on the CLI a file next to the ALTO (`page.alto.xml` gets
`page.articles.json`), on the API the `?which=articles` download. It refers to ALTO lines by their `TextLine` `ID`, so the two files belong
together.

```json
{
 "format": "tuzkaocr-articles-beta1",
 "model": "art-Byline-v1",
 "page": "page",
 "articles": [
  {"key": "u1", "type": "heading", "heading": null,
   "line_ids": ["P1_TL0001"], "text": "Z říšské rady.", "title": null},
  {"key": "u2", "type": "article", "heading": "u1",
   "line_ids": ["P1_TL0002", "P1_TL0003"], "text": "Ve Vídni, 3. května. …", "title": "Z říšské rady."}
 ]
}
```

| Field | Meaning |
|---|---|
| `key` | Identifier of the unit within the page |
| `type` | `article`, `heading` (an article title or a section rubric), `advertisement` or `page_furniture` (running head, page number, imprint) |
| `heading` | `key` of the title or rubric the unit belongs to, or `null` |
| `line_ids` | ALTO `TextLine` IDs of the unit in reading order |
| `text` | The unit's lines joined by spaces |
| `title` | Text of the linked title, or `null` |

Every line of the page is in exactly one unit. An article's headline is its own `heading` unit;
an advertisement has no title — its headline stays inside the advertisement.

This is a beta and the format may change:

- It works with the print domain, image input and the `alto` or `multi` format only — not with PDF
  input.
- It turns [line roles](#line-roles) on, so the ALTO carries role tags.
- It was built for Czech newspapers. On other layouts and languages expect weaker results.
- It always runs on the CPU and adds one to two seconds per page on four threads and about 1 GB of
  memory per worker.
- Expect errors: an article continuing in another column may come out in two parts, two short
  neighbouring items may be merged, and subtitles or bylines are sometimes marked as titles.
