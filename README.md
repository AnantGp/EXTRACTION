# EXTRACTION — Hybrid PDF→HTML Pipeline (pdf2htmlEX)

This workspace is a small evaluation harness for converting PDFs to HTML using **pdf2htmlEX** and comparing the produced HTML against a **ground-truth HTML** set.

The typical loop is:
1. Take a PDF from `PDF V1(input)/`
2. Convert to HTML via `pdf2htmlEX` (and optionally post-process / “hybrid” it)
3. Compare the generated HTML against the ground truth in `HTML V1(ground truth)/`

## Workspace layout

- `PDF V1(input)/`
  - Input PDFs (one per test).
- `HTML V1(ground truth)/`
  - Ground-truth HTML/HTM files for each test (authoritative reference output).
- `PDF V1(input)/pdf2htmlEX/`
  - Baseline outputs produced by pdf2htmlEX (if present for a test).
- `pdf2htmlEX_hybrid/`
  - Outputs produced by a hybrid pipeline variant.
- `pdf2htmlEX_llm_hybrid/`
  - Outputs produced by the “LLM hybrid” variant (the folder used by the command below).

## Key scripts

- `hybrid_pdf2html_pipeline.py`
  - Main driver script that runs conversion + optional post-processing and writes outputs into an output directory.
- `inspect_docling.py`
  - Helper/inspection script (used for debugging or exploration).
- `inspect_image_option.py`
  - Helper for inspecting image-related options/behaviors.
- `list_options.py`
  - Utility to list supported options/config.

## How to run

### Run the pipeline for a single test (example: `Test6`)

From the repo root (`EXTRACTION/`), you can run:

```bash
python3 hybrid_pdf2html_pipeline.py \
  --only Test6 \
  --extractor none \
  --strip-images \
  --strip-css-data-images \
  --out-dir pdf2htmlEX_llm_hybrid
```

What this does (high level):
- `--only Test6`: run the pipeline only for the `Test6` case.
- `--extractor none`: disables an additional extractor stage (keeps the run as close to raw pdf2htmlEX output as configured).
- `--strip-images`: removes embedded/linked image content from the generated HTML (to reduce noise in diffs).
- `--strip-css-data-images`: removes `data:` images embedded inside CSS (common in pdf2htmlEX output) so comparisons focus on text/layout.
- `--out-dir pdf2htmlEX_llm_hybrid`: writes output HTML into `pdf2htmlEX_llm_hybrid/`.

After the run, the generated file for `Test6` should be located at:
- `pdf2htmlEX_llm_hybrid/Test6.html`

### Where the ground truth is

For the same test case, the ground-truth reference is:
- `HTML V1(ground truth)/Test6.htm`

## How to compare generated HTML vs ground truth

### Quick manual comparison

Open both files side-by-side in VS Code:
- Generated: `pdf2htmlEX_llm_hybrid/Test6.html`
- Ground truth: `HTML V1(ground truth)/Test6.htm`

Notes:
- pdf2htmlEX output typically contains large embedded CSS/fonts/JS and absolutely-positioned text.
- Ground-truth HTM files may be Word-exported HTML with tables and semantic structure.
- Comparisons usually focus on **content correctness** (text/numbers) and **table/structure fidelity**, not on identical HTML markup.

### Terminal diff (simple)

```bash
diff -u "HTML V1(ground truth)/Test6.htm" "pdf2htmlEX_llm_hybrid/Test6.html" | less
```

Because the two formats are structurally very different, a raw diff is often noisy. Stripping images and CSS data URLs helps reduce that noise.

## Notes on pdf2htmlEX output

A typical pdf2htmlEX HTML file includes:
- Embedded fonts (`@font-face` with base64-encoded WOFF)
- Large CSS blocks and PDF.js viewer scripts
- Absolutely positioned text nodes (`<div class="t ...">...`) that represent PDF text placement

This is expected and not necessarily an error—downstream normalization or extraction often happens after conversion.

## Reproducing the `Test6` example in this repo

- Generated output: `pdf2htmlEX_llm_hybrid/Test6.html`
- Ground truth: `HTML V1(ground truth)/Test6.htm`

`Test6.html` contains 3 financial statement pages for entity `PQR`:
- Profit and Loss (Accrual, 01 Jan 2023 – 31 Dec 2023)
- Balance Sheet (Accrual, as of 31 Dec 2023)
- Cash Flow Statement (01 Jan 2023 – 31 Dec 2023)

(These headings appear in the generated HTML as positioned text nodes.)

## Troubleshooting

- If output is missing or empty, confirm:
  - the input PDF exists under `PDF V1(input)/`
  - `--only <TestName>` matches the naming convention used by the script
  - `--out-dir` exists or can be created
- If diffs are too noisy:
  - keep `--strip-images` and `--strip-css-data-images` enabled
  - consider comparing extracted text instead of raw HTML
