"""Convert a PDF into a reflowable EPUB that reads like a book on a Kobo.

PDFs have a fixed page layout, so on an e-reader the text is tiny and you
have to pan around. This rebuilds the document as flowing HTML instead:

  * body text becomes paragraphs, with headings detected from font size and
    bold/italic preserved, so the Kobo can resize and repaginate it
  * embedded photos are extracted as images
  * vector diagrams (wiring diagrams, labelled illustrations) are rendered
    to images so nothing drawn with lines is lost
  * ruled tables become real HTML tables
  * running headers/footers and page numbers are dropped
  * the PDF's bookmarks (or its large headings) become the chapter list
  * pages with no text at all (scans) are kept as full-page images

Usage as a script:  python pdf_epub.py manual.pdf [output.epub]
"""

import collections
import html
import io
import re
import sys
import uuid
from pathlib import Path

import pymupdf
from ebooklib import epub

import converter

# Silence pymupdf's one-time stdout tip about an optional add-on package.
if hasattr(pymupdf, "no_recommend_layout"):
    pymupdf.no_recommend_layout()

PDF_EXTRA_CSS = """
table { border-collapse: collapse; width: 100%; margin: 1em 0; }
td, th { border: 1px solid #999; padding: 0.2em 0.4em; font-size: 0.85em; vertical-align: top; text-align: left; }
th { background: #eee; }
p.small { font-size: 0.85em; }
li { margin: 0.3em 0; }
"""

# Longest edge of extracted/rendered images, in pixels. Kobo screens are
# ~1264-1680px tall, so anything bigger only bloats the file.
MAX_IMAGE_PX = 1400
# Fraction of the page height treated as header/footer margin.
MARGIN_FRAC = 0.08
# Pages per chapter when the PDF has neither bookmarks nor big headings.
FALLBACK_PAGES_PER_CHAPTER = 15

BULLETS = "•●○▪■□◦‣–-*"
_BULLET_RE = re.compile(r"^\s*[%s]\s+" % re.escape(BULLETS))
# Authoring-tool leftovers that aren't real titles.
_JUNK_TITLE_RE = re.compile(r"^(untitled|microsoft \w+ - |document\d*$)|\.(docx?|indd|qxd|pdf|ps|eps|tiff?)$", re.I)
_PAGE_NUMBER_RE = re.compile(r"^(page\s*)?[\divxlc]+(\s*(of|/)\s*\d+)?$", re.I)


def _norm_key(text):
    """Normalise a header/footer line so 'Page 3' and 'Page 4' compare equal."""
    return re.sub(r"\d+", "#", text.strip().lower())


def _in_margin(bbox, page_rect):
    margin = page_rect.height * MARGIN_FRAC
    return bbox[3] <= page_rect.y0 + margin or bbox[1] >= page_rect.y1 - margin


def _center_in(bbox, rect):
    cx, cy = (bbox[0] + bbox[2]) / 2, (bbox[1] + bbox[3]) / 2
    return rect.x0 <= cx <= rect.x1 and rect.y0 <= cy <= rect.y1


def _is_bold(span):
    return bool(span["flags"] & 16) or "bold" in span["font"].lower() or "black" in span["font"].lower()


def _is_italic(span):
    return bool(span["flags"] & 2) or "italic" in span["font"].lower() or "oblique" in span["font"].lower()


def _line_text(line):
    return "".join(s["text"] for s in line["spans"])


# ---------------------------------------------------------------------------
# Whole-document analysis
# ---------------------------------------------------------------------------

def _analyse(doc):
    """Find the body font size and the repeating header/footer lines."""
    sizes = collections.Counter()
    margin_keys = collections.Counter()
    text_only = pymupdf.TEXTFLAGS_DICT & ~pymupdf.TEXT_PRESERVE_IMAGES
    for page in doc:
        data = page.get_text("dict", flags=text_only)
        seen = set()
        for block in data["blocks"]:
            if block["type"] != 0:
                continue
            for line in block["lines"]:
                for span in line["spans"]:
                    sizes[round(span["size"] * 2) / 2] += len(span["text"].strip())
                text = _line_text(line).strip()
                if text and _in_margin(line["bbox"], page.rect):
                    seen.add(_norm_key(text))
        margin_keys.update(seen)

    body_size = sizes.most_common(1)[0][0] if sizes else 10.0
    n = doc.page_count
    threshold = min(3, max(2, n // 2))
    furniture = {k for k, c in margin_keys.items() if c >= threshold} if n > 1 else set()
    return body_size, furniture


def _is_furniture(text, bbox, page_rect, furniture):
    if not _in_margin(bbox, page_rect):
        return False
    text = text.strip()
    return _norm_key(text) in furniture or bool(_PAGE_NUMBER_RE.match(text))


# ---------------------------------------------------------------------------
# Images
# ---------------------------------------------------------------------------

def _prepare_image(data):
    """Downscale and normalise image bytes to JPEG/PNG. Returns (data, mime)."""
    if converter._PIL_AVAILABLE:
        try:
            im = converter.Image.open(io.BytesIO(data))
            im.load()
            if max(im.size) > MAX_IMAGE_PX:
                im.thumbnail((MAX_IMAGE_PX, MAX_IMAGE_PX))
                if im.mode == "CMYK":
                    im = im.convert("RGB")
                buf = io.BytesIO()
                im.save(buf, format="PNG")
                data = buf.getvalue()
        except Exception:
            return None, None
    data, mime = converter._normalize_image(data)
    return data, mime or "image/png"


def _render_clip(page, rect):
    """Rasterise part of a page (used for vector diagrams and scanned pages)."""
    longest = max(rect.width, rect.height)
    zoom = min(3.0, max(1.0, MAX_IMAGE_PX / longest))
    pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), clip=rect, alpha=False)
    return pix.tobytes("png"), "image/png"


class _ImageStore:
    def __init__(self, book):
        self.book = book
        self.count = 0
        self.by_digest = {}

    def add(self, data, mime):
        """Add image to the book (deduplicated) and return its <img> tag."""
        digest = hash(data)
        if digest not in self.by_digest:
            self.count += 1
            ext = "png" if mime == "image/png" else "jpg"
            name = f"images/pdf_img_{self.count:04d}.{ext}"
            self.book.add_item(epub.EpubItem(uid=f"pdfimg{self.count}", file_name=name,
                                             media_type=mime, content=data))
            self.by_digest[digest] = name
        return f'<img src="{self.by_digest[digest]}" alt=""/>'


# ---------------------------------------------------------------------------
# Tables
# ---------------------------------------------------------------------------

def _find_tables(page):
    try:
        found = page.find_tables(strategy="lines").tables
    except Exception:
        return []
    tables = []
    for tab in found:
        try:
            rows = tab.extract()
        except Exception:
            continue
        if len(rows) < 2 or max(len(r) for r in rows) < 2:
            continue
        tables.append((pymupdf.Rect(tab.bbox), rows))
    return tables


def _table_html(rows):
    out = ["<table>"]
    for i, row in enumerate(rows):
        tag = "th" if i == 0 else "td"
        cells = "".join(
            f"<{tag}>{html.escape(' '.join((c or '').split()))}</{tag}>" for c in row
        )
        out.append(f"<tr>{cells}</tr>")
    out.append("</table>")
    return "".join(out)


# ---------------------------------------------------------------------------
# Per-page conversion
# ---------------------------------------------------------------------------

def _spans_html(spans):
    """Render spans to inline HTML, merging runs with the same formatting."""
    out = []
    run_fmt, run_text = None, []

    def flush():
        if not run_text:
            return
        text = html.escape("".join(run_text))
        bold, italic = run_fmt
        if italic:
            text = f"<i>{text}</i>"
        if bold:
            text = f"<b>{text}</b>"
        out.append(text)

    for span in spans:
        fmt = (span["bold"], span["italic"])
        if fmt != run_fmt and span["text"].strip():
            flush()
            run_fmt, run_text = fmt, []
        run_text.append(span["text"])
    flush()
    return "".join(out)


def _paragraph_spans(lines):
    """Join a paragraph's lines into one span list, undoing end-of-line hyphenation."""
    spans = []
    for line in lines:
        line_spans = [dict(s) for s in line["spans"] if s["text"]]
        if not line_spans:
            continue
        if spans:
            prev = spans[-1]
            first = line_spans[0]["text"].lstrip()
            if prev["text"].endswith("-") and first[:1].islower():
                prev["text"] = prev["text"][:-1]
                line_spans[0]["text"] = first
            elif not prev["text"].endswith(" "):
                prev["text"] += " "
        spans.extend(line_spans)
    return spans


def _classify(spans, body_size):
    chars = collections.Counter()
    for s in spans:
        chars[s["size"]] += len(s["text"].strip())
    size = chars.most_common(1)[0][0] if chars else body_size
    text_len = sum(chars.values())
    if size >= body_size * 1.6 and text_len < 150:
        return "h1"
    if size >= body_size * 1.25 and text_len < 200:
        return "h2"
    if size >= body_size * 1.1 and text_len < 120 and all(s["bold"] for s in spans if s["text"].strip()):
        return "h3"
    if size <= body_size * 0.85:
        return "small"
    return "p"


def _split_paragraphs(block_lines):
    """Split a text block's lines into paragraphs at bullets and font-size changes."""
    paras, current, current_size = [], [], None
    for line in block_lines:
        text = _line_text(line)
        size = round(max(s["size"] for s in line["spans"]))
        starts_bullet = bool(_BULLET_RE.match(text)) or text.strip() in BULLETS
        if current and (starts_bullet or size != current_size):
            paras.append(current)
            current = []
        current.append(line)
        current_size = size
    if current:
        paras.append(current)
    return paras


def _convert_page(page, data, body_size, furniture, images):
    """Return a list of (kind, html) items for one page in reading order."""
    page_rect = page.rect
    page_area = page_rect.width * page_rect.height
    text_blocks = [b for b in data["blocks"] if b["type"] == 0]
    has_text = any(_line_text(l).strip() for b in text_blocks for l in b["lines"])

    if not has_text:
        # Scanned page or pure artwork: keep the whole page as an image.
        if page.get_images() or page.get_drawings():
            return [("img", images.add(*_render_clip(page, page_rect)))]
        return []

    visuals = []  # (rect, html)
    tables = _find_tables(page) if page.get_drawings() else []
    for rect, rows in tables:
        visuals.append((rect, _table_html(rows)))

    # Raster images, skipping page backgrounds, tiny icons and repeating logos.
    raster = []
    for block in data["blocks"]:
        if block["type"] != 1:
            continue
        bbox = pymupdf.Rect(block["bbox"])
        if bbox.width < 20 or bbox.height < 20:
            continue
        if bbox.width * bbox.height > 0.85 * page_area:
            continue  # background / scanned page under an OCR text layer
        if _in_margin(block["bbox"], page_rect) and bbox.height < page_rect.height * MARGIN_FRAC:
            continue  # logo in the running header/footer
        raster.append([bbox, block])

    # Vector drawings: render each sizeable cluster (plus any photo it
    # overlaps, e.g. callout arrows drawn over a picture) as one image.
    try:
        clusters = page.cluster_drawings() if page.get_drawings() else []
    except Exception:
        clusters = []
    for rect in clusters:
        rect = pymupdf.Rect(rect)
        if rect.width < 40 or rect.height < 40:
            continue  # rules, underlines, small boxes
        if rect.width * rect.height > 0.9 * page_area:
            continue  # page border / background
        if any(rect.intersects(t) and (rect & t).get_area() > 0.5 * rect.get_area() for t, _ in tables):
            continue
        inside_chars = sum(
            len(_line_text(l).strip())
            for b in text_blocks for l in b["lines"] if _center_in(l["bbox"], rect)
        )
        if inside_chars > 400:
            continue  # a box around paragraphs (warning/notice frame): keep it as text
        for item in raster:
            if item[0].intersects(rect):
                rect |= item[0]
                item[0] = None
        raster = [r for r in raster if r[0] is not None]
        visuals.append((rect, images.add(*_render_clip(page, rect))))

    for bbox, block in raster:
        data_bytes, mime = _prepare_image(block["image"])
        if data_bytes:
            visuals.append((bbox, images.add(data_bytes, mime)))

    visual_rects = [r for r, _ in visuals]
    visuals.sort(key=lambda v: (v[0].y0, v[0].x0))

    items = []
    pending = list(visuals)

    def flush_visuals(upto_y):
        while pending and pending[0][0].y0 <= upto_y:
            rect, frag = pending.pop(0)
            items.append(("table" if frag.startswith("<table") else "img", frag))

    for block in text_blocks:
        lines = []
        for line in block["lines"]:
            text = _line_text(line)
            if not text.strip():
                continue
            if _is_furniture(text, line["bbox"], page_rect, furniture):
                continue
            if any(_center_in(line["bbox"], r) for r in visual_rects):
                continue  # already shown inside a table or rendered diagram
            for span in line["spans"]:
                span["bold"] = _is_bold(span)
                span["italic"] = _is_italic(span)
            lines.append(line)
        if not lines:
            continue
        flush_visuals(block["bbox"][1])
        for para in _split_paragraphs(lines):
            spans = _paragraph_spans(para)
            kind = _classify(spans, body_size)
            items.append((kind, _spans_html(spans).strip()))
    flush_visuals(float("inf"))
    return items


# ---------------------------------------------------------------------------
# Assembling chapters
# ---------------------------------------------------------------------------

def _items_to_html(items):
    out, in_list = [], False
    i = 0
    while i < len(items):
        kind, frag = items[i]
        # A lone bullet glyph followed by its text (common PDF layout)
        if kind in ("p", "small") and _plain(frag).strip() in BULLETS and i + 1 < len(items):
            nxt_kind, nxt = items[i + 1]
            if nxt_kind in ("p", "small"):
                kind, frag = "li", nxt
                i += 1
        elif kind in ("p", "small") and _BULLET_RE.match(_plain(frag)):
            kind, frag = "li", re.sub(r"^((?:<[bi]>)*)\s*[%s]\s+" % re.escape(BULLETS), r"\1", frag)

        if kind == "li" and not in_list:
            out.append("<ul>")
            in_list = True
        elif kind != "li" and in_list:
            out.append("</ul>")
            in_list = False

        if kind in ("img", "table"):
            out.append(frag)
        elif kind == "small":
            out.append(f'<p class="small">{frag}</p>')
        elif kind in ("h1", "h2", "h3"):
            # Headings are bold already; PDF fonts mark them bold too.
            out.append(f"<{kind}>{re.sub(r'</?b>', '', frag)}</{kind}>")
        elif frag:
            out.append(f"<{kind}>{frag}</{kind}>")
        i += 1
    if in_list:
        out.append("</ul>")
    return "\n".join(out)


def _plain(frag):
    return html.unescape(re.sub(r"<[^>]+>", "", frag))


def _join_split_paragraphs(page_items):
    """Merge paragraphs split by a column or page break back into one."""
    flat = []
    for items in page_items:
        for kind, frag in items:
            if (kind == "p" and flat and flat[-1][0] == "p" and _plain(frag)[:1].islower()
                    and not _plain(flat[-1][1]).rstrip().endswith((".", ":", "!", "?"))):
                prev = flat[-1][1]
                prev = prev[:-1] if prev.endswith("-") else prev + " "
                flat[-1] = ("p", prev + frag)
            else:
                flat.append((kind, frag))
    return flat


def _chapter_starts(doc, page_items):
    """Return [(page_index, title)] where each chapter starts."""
    toc = [(lvl, title.strip(), page - 1) for lvl, title, page in doc.get_toc(simple=True)
           if page >= 1 and title.strip()]
    top = [(p, t) for lvl, t, p in toc if lvl == 1]
    if len(top) >= 2:
        starts = sorted({p: t for p, t in reversed(top)}.items())
        if starts[0][0] != 0:
            starts.insert(0, (0, "Start"))
        return starts

    # No usable bookmarks: start a chapter at each page beginning with a big heading.
    starts = []
    for idx, items in enumerate(page_items):
        heads = [f for k, f in items if k == "h1"]
        if heads:
            starts.append((idx, _plain(heads[0])))
    if len(starts) >= 2:
        if starts[0][0] != 0:
            starts.insert(0, (0, "Start"))
        return starts

    n = len(page_items)
    if n <= FALLBACK_PAGES_PER_CHAPTER:
        return [(0, None)]
    return [(i, f"Pages {i + 1}–{min(n, i + FALLBACK_PAGES_PER_CHAPTER)}")
            for i in range(0, n, FALLBACK_PAGES_PER_CHAPTER)]


def pdf_to_epub(pdf_bytes, title, output_path, source_url=None):
    """Convert PDF bytes into a reflowable EPUB at output_path.

    Returns (title, n_images). Raises if the PDF can't be opened.
    """
    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    meta_title = ((doc.metadata or {}).get("title") or "").strip()
    if len(meta_title) >= 4 and not _JUNK_TITLE_RE.search(meta_title):
        title = meta_title

    body_size, furniture = _analyse(doc)

    book = epub.EpubBook()
    book.set_identifier(str(uuid.uuid4()))
    book.set_title(title)
    book.set_language("en")
    if source_url:
        book.add_metadata("DC", "source", source_url)

    style = epub.EpubItem(uid="style", file_name="style.css", media_type="text/css",
                          content=(converter.EPUB_CSS + PDF_EXTRA_CSS).encode("utf-8"))
    book.add_item(style)

    images = _ImageStore(book)
    page_items = []
    # One page at a time so only that page's image bytes are held in memory.
    for page in doc:
        data = page.get_text("dict")
        page_items.append(_convert_page(page, data, body_size, furniture, images))

    starts = _chapter_starts(doc, page_items)
    bounds = [s[0] for s in starts] + [len(page_items)]
    chapters = []
    escaped_title = html.escape(title)
    for n, (start, chap_title) in enumerate(starts):
        flat = _join_split_paragraphs(page_items[start:bounds[n + 1]])
        body = _items_to_html(flat)
        if n == 0:
            source = (f'<p><small>Source: <a href="{html.escape(source_url)}">'
                      f"{html.escape(source_url)}</a></small></p>") if source_url else ""
            body = f"<h1>{escaped_title}</h1>{source}\n{body}"
        chap_title = chap_title or title
        chapter_html = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml"><head>'
            f"<title>{html.escape(chap_title)}</title>"
            '<link rel="stylesheet" href="style.css" type="text/css"/>'
            f"</head><body>{body}</body></html>"
        )
        chapter = epub.EpubHtml(title=chap_title, file_name=f"chapter_{n + 1:03d}.xhtml", lang="en")
        chapter.content = converter._XML_ILLEGAL_CHARS.sub("", chapter_html).encode("utf-8")
        chapter.add_item(style)
        book.add_item(chapter)
        chapters.append(chapter)

    book.toc = tuple(epub.Link(c.file_name, c.title, f"ch{i}") for i, c in enumerate(chapters))
    book.add_item(epub.EpubNcx())
    book.add_item(epub.EpubNav())
    book.spine = ["nav"] + chapters
    epub.write_epub(str(output_path), book)
    return title, images.count


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit("usage: python pdf_epub.py FILE.pdf [OUTPUT.epub]")
    src = Path(sys.argv[1])
    out = Path(sys.argv[2]) if len(sys.argv) > 2 else src.with_suffix(".epub")
    t, n_img = pdf_to_epub(src.read_bytes(), src.stem, out)
    print(f"{out}  ({out.stat().st_size // 1024} KB, {n_img} image(s)) — {t}")
