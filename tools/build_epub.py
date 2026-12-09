"""Build wolfhound-labs.epub from the Markdown labs, for phone e-book readers.

    python -m pip install markdown-it-py mdit-py-plugins
    python tools/build_epub.py            # writes wolfhound-labs.epub at the repo root

The labs are GitHub-flavoured Markdown, so they're parsed as CommonMark with
tables. On the way:
- links between labs (LAB_MEM_04_REGIONS.md#part-2) become links between
  chapters of the book;
- <details> answer blocks, which most readers can't open, are shown as a
  heading and their text;
- code blocks wrap instead of running off the screen.
"""

import datetime
import html
import re
import sys
import uuid
import zipfile
from pathlib import Path
from xml.etree import ElementTree

from markdown_it import MarkdownIt
from mdit_py_plugins.anchors import anchors_plugin

ROOT = Path(__file__).resolve().parent.parent

# The book's order: (part title, [files]). A part titled None has no title
# page: the README, which opens the book before its table of contents.
PARTS = [
    (None, [ROOT / "README.md"]),
    ("Loader", [ROOT / "loader" / n for n in (
        "LAB_C2_TLS.md", "LAB_C2_PARTS_3_4.md", "LAB_PROTECT.md",
        "LAB_CRASH_START.md", "LAB_STEP2_HLE.md")]),
    ("Memory system", sorted((ROOT / "memory").glob("LAB_MEM_*.md"))),
    ("DirectStorage", sorted((ROOT / "dstorage").glob("LAB_DS_*.md"))),
    ("GPU layer", sorted((ROOT / "gpu").glob("LAB_GPU_*.md"))),
    ("Shaders", sorted((ROOT / "shaders").glob("LAB_SH_*.md"))),
    ("First run", sorted((ROOT / "firstrun").glob("LAB_FR_*.md"))),
    ("Changes", [ROOT / "changes" / "CHANGES.md"]),
    ("Reference", [ROOT / "reference" / n for n in (
        "RESEARCH.md", "MEMORY_ARCHITECTURE.md", "ANYPS5_SHARED_MEMORY.md")]),
]

CSS = """
body { font-family: serif; line-height: 1.45; margin: 0 0.4em; }
h1 { font-size: 1.5em; margin-top: 0.5em; }
h2 { font-size: 1.25em; margin-top: 1.4em; }
h3 { font-size: 1.1em; margin-top: 1.2em; }
h1, h2, h3, h4 { font-family: sans-serif; page-break-after: avoid; }
code, pre { font-family: monospace; }
code { font-size: 0.9em; }
pre { font-size: 0.75em; line-height: 1.3; white-space: pre-wrap; word-wrap: break-word;
      background: #f2f2f2; border-left: 3px solid #999; padding: 0.5em; margin: 0.8em 0; }
pre code { font-size: 1em; }
table { border-collapse: collapse; font-size: 0.85em; margin: 0.8em 0; }
th, td { border: 1px solid #999; padding: 0.25em 0.4em; vertical-align: top; }
th { background: #e6e6e6; }
blockquote { margin: 0.8em 0; padding: 0.2em 0.8em; border-left: 3px solid #666; font-style: italic; }
p.answer { font-family: sans-serif; font-weight: bold; margin-top: 1em; }
hr { border: 0; border-top: 1px solid #999; margin: 1.5em 0; }
.part { text-align: center; margin-top: 30%; }
"""


def slug(text: str) -> str:
    """GitHub's heading ids, so #part-2-the-table links keep working."""
    s = re.sub(r"[^\w\- ]", "", text.strip().lower())
    return s.replace(" ", "-")


md = (MarkdownIt("commonmark", {"html": True, "xhtmlOut": True})
      .enable("table").enable("strikethrough")
      .use(anchors_plugin, min_level=1, max_level=4, slug_func=slug))


def details_to_text(text: str) -> str:
    # <summary>Exercise 2.1</summary> -> a bold paragraph; the tags go.
    text = re.sub(r"<summary>(.*?)</summary>",
                  lambda m: f'\n<p class="answer">{m.group(1)}</p>\n', text)
    return re.sub(r"</?details>", "\n", text)


def xhtml(title: str, body: str) -> str:
    return ('<?xml version="1.0" encoding="utf-8"?>\n<!DOCTYPE html>\n'
            '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">\n'
            f'<head><meta charset="utf-8"/><title>{html.escape(title)}</title>'
            '<link rel="stylesheet" type="text/css" href="style.css"/></head>\n'
            f'<body>\n{body}\n</body>\n</html>\n')


def main() -> int:
    chapters = []   # (file name in the book, title, source path, part title)
    n = 0
    for part, files in PARTS:
        for f in files:
            n += 1
            first = f.read_text(encoding="utf-8").lstrip().splitlines()[0]
            title = re.sub(r"^#+\s*", "", first).replace("`", "")
            chapters.append((f"ch{n:02}.xhtml", title, f, part))
    target = {c[2].name: c[0] for c in chapters}   # LAB_X.md -> chNN.xhtml

    def relink(m: re.Match) -> str:
        name, anchor = Path(m.group(1)).name, m.group(2) or ""
        return f'href="{target[name]}{anchor}"' if name in target else m.group(0)

    files, toc, problems = {}, [], 0
    part_pages = {}
    for i, (part, _) in enumerate(PARTS, 1):
        if part is None:
            continue
        part_pages[part] = f"part{i}.xhtml"
        files[f"part{i}.xhtml"] = xhtml(part, f'<h1 class="part">{html.escape(part)}</h1>')

    for name, title, src, part in chapters:
        body = md.render(details_to_text(src.read_text(encoding="utf-8")))
        body = re.sub(r'href="([^"#:]+\.md)(#[^"]*)?"', relink, body)
        page = xhtml(title, body)
        try:
            ElementTree.fromstring(page.encode("utf-8"))
        except ElementTree.ParseError as e:
            problems += 1
            print(f"{src.name}: not well-formed XHTML: {e}", file=sys.stderr)
        files[name] = page
        # Second-level headings, for the reader's table of contents.
        subs = re.findall(r'<h2 id="([^"]+)">(.*?)</h2>', body)
        toc.append((part, name, title, [(i, re.sub("<[^>]+>", "", t)) for i, t in subs]))
    if problems:
        return 1

    # Navigation: EPUB 3 nav, plus an NCX for older readers.
    nav, ncx, play = ["<nav epub:type=\"toc\" id=\"toc\"><h1>Contents</h1><ol>"], [], 0
    for part, _ in PARTS:
        if part is not None:
            nav.append(f'<li><a href="{part_pages[part]}">{html.escape(part)}</a><ol>')
            play += 1
            ncx.append(f'<navPoint id="p{play}" playOrder="{play}"><navLabel><text>{html.escape(part)}</text>'
                       f'</navLabel><content src="{part_pages[part]}"/>')
        for p, name, title, subs in toc:
            if p != part:
                continue
            nav.append(f'<li><a href="{name}">{html.escape(title)}</a>')
            play += 1
            ncx.append(f'<navPoint id="p{play}" playOrder="{play}"><navLabel><text>{html.escape(title)}</text>'
                       f'</navLabel><content src="{name}"/>')
            if subs:
                nav.append("<ol>" + "".join(f'<li><a href="{name}#{i}">{t}</a></li>' for i, t in subs) + "</ol>")
                for i, t in subs:
                    play += 1
                    ncx.append(f'<navPoint id="p{play}" playOrder="{play}"><navLabel><text>{t}</text>'
                               f'</navLabel><content src="{name}#{i}"/></navPoint>')
            nav.append("</li>")
            ncx.append("</navPoint>")
        if part is not None:
            nav.append("</ol></li>")
            ncx.append("</navPoint>")
    nav.append("</ol></nav>")
    files["nav.xhtml"] = xhtml("Contents", "".join(nav))

    book_id = f"urn:uuid:{uuid.uuid5(uuid.NAMESPACE_URL, 'wolfhound-labs')}"
    files["toc.ncx"] = ('<?xml version="1.0" encoding="utf-8"?>\n'
                        '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">'
                        f'<head><meta name="dtb:uid" content="{book_id}"/></head>'
                        '<docTitle><text>Wolfhound labs</text></docTitle>'
                        f'<navMap>{"".join(ncx)}</navMap></ncx>')

    # The README first, then the table of contents, then the parts.
    order, opening = [], [c[0] for c in chapters if c[3] is None]
    for part, _ in PARTS:
        if part is None:
            continue
        order.append(part_pages[part])
        order += [c[0] for c in chapters if c[3] == part]
    order = opening + order
    manifest = "".join(f'<item id="{Path(f).stem}" href="{f}" media-type="application/xhtml+xml"/>' for f in order)
    spine = "".join(f'<itemref idref="{Path(f).stem}"/>' for f in opening) + '<itemref idref="nav"/>' + \
        "".join(f'<itemref idref="{Path(f).stem}"/>' for f in order[len(opening):])
    modified = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    opf = ('<?xml version="1.0" encoding="utf-8"?>\n'
           '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="id">'
           '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
           f'<dc:identifier id="id">{book_id}</dc:identifier>'
           '<dc:title>Wolfhound labs</dc:title><dc:language>en</dc:language>'
           f'<meta property="dcterms:modified">{modified}</meta></metadata>'
           '<manifest><item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>'
           '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>'
           '<item id="css" href="style.css" media-type="text/css"/>'
           f'{manifest}</manifest><spine toc="ncx">{spine}</spine></package>')

    out = ROOT / "wolfhound-labs.epub"
    with zipfile.ZipFile(out, "w") as z:
        # The mimetype entry must come first and be stored uncompressed.
        z.writestr(zipfile.ZipInfo("mimetype"), "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        z.writestr("META-INF/container.xml",
                   '<?xml version="1.0"?><container version="1.0" '
                   'xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>'
                   '<rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>'
                   '</rootfiles></container>', compress_type=zipfile.ZIP_DEFLATED)
        z.writestr("OEBPS/content.opf", opf, compress_type=zipfile.ZIP_DEFLATED)
        z.writestr("OEBPS/style.css", CSS, compress_type=zipfile.ZIP_DEFLATED)
        for name, text in files.items():
            z.writestr(f"OEBPS/{name}", text, compress_type=zipfile.ZIP_DEFLATED)
    print(f"{out.name}: {len(chapters)} chapters (the README first), {out.stat().st_size // 1024} KiB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
