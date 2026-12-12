"""Write a bitext as a .docx — each source paragraph followed by its translation — and merge those files.

The .docx is the reader's copy of a bitext: the title, then for every segment
the source chunk and, directly under it, the target. It is generated from the
`.bitext.json`, like the markdown, and never edited.

Standard library only (`zipfile` and string XML): there is no python-docx,
pandoc or LibreOffice on this machine. `merge_docx` relies on that: it accepts
only files this module wrote, every one with the same styles, so merging is
joining their bodies with a page break between — which is how a book task puts
its chapter tasks' files together, and a group task its fifty chapters'.
"""

import re
import zipfile
from pathlib import Path
from xml.sax.saxutils import escape

# The marker in place of a missing target, formatted with the segment's `n`.
DEFAULT_DOCX_UNTRANSLATED = "⚠️ netradus (seg. {n})"
# Written into docProps/app.xml; `merge_docx` refuses a file without it.
GENERATOR = "traduceri-bitext"

_INVALID_XML = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f￾￿]")
_BODY = re.compile(r"<w:body>(.*?)(<w:sectPr\b.*?</w:sectPr>|<w:sectPr\b[^>]*/>)?</w:body>", re.S)
_PARAGRAPH = re.compile(r"<w:p\b[^>]*>(.*?)</w:p>", re.S)
_STYLE = re.compile(r'<w:pStyle w:val="([^"]+)"/>')
_TEXT = re.compile(r"<w:t\b[^>]*>(.*?)</w:t>|<w:br/>", re.S)

_NS = ('xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
       'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"')
_SECT = ('<w:sectPr><w:pgSz w:w="11906" w:h="16838"/><w:pgMar w:top="1134" w:right="1134" '
         'w:bottom="1134" w:left="1134" w:header="567" w:footer="567" w:gutter="0"/></w:sectPr>')
_PAGE_BREAK = '<w:p><w:r><w:br w:type="page"/></w:r></w:p>'

_CONTENT_TYPES = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
<Default Extension="xml" ContentType="application/xml"/>
<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
<Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>
<Override PartName="/docProps/app.xml" ContentType="application/vnd.openxmlformats-officedocument.extended-properties+xml"/>
</Types>"""
_RELS = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>
<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/extended-properties" Target="docProps/app.xml"/>
</Relationships>"""
_DOC_RELS = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>
</Relationships>"""
_APP = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties"><Application>{GENERATOR}</Application></Properties>"""


def _style(sid: str, name: str, ppr: str = "", rpr: str = "") -> str:
    return (f'<w:style w:type="paragraph" w:customStyle="1" w:styleId="{sid}"><w:name w:val="{name}"/>'
            f'<w:basedOn w:val="Normal"/><w:qFormat/><w:pPr>{ppr}</w:pPr><w:rPr>{rpr}</w:rPr></w:style>')


_STYLES = ("""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>"""
           f"<w:styles {_NS}>"
           '<w:docDefaults><w:rPrDefault><w:rPr><w:rFonts w:ascii="Calibri" w:hAnsi="Calibri" '
           'w:eastAsia="SimSun" w:cs="Calibri"/><w:sz w:val="22"/></w:rPr></w:rPrDefault>'
           '<w:pPrDefault><w:pPr><w:spacing w:after="120"/></w:pPr></w:pPrDefault></w:docDefaults>'
           '<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/></w:style>'
           + _style("Title", "Title", '<w:spacing w:after="240"/>', '<w:b/><w:sz w:val="36"/>')
           + "".join(_style(f"Heading{i}", f"heading {i}", f'<w:keepNext/><w:spacing w:before="240"/>'
                            f'<w:outlineLvl w:val="{i - 1}"/>', f'<w:b/><w:sz w:val="{34 - 4 * i}"/>')
                     for i in (1, 2, 3, 4))
           + _style("Source", "Source", '<w:keepNext/><w:spacing w:after="40"/>', '<w:color w:val="595959"/>')
           + _style("SourceHeading", "Source heading", '<w:keepNext/><w:spacing w:before="240" w:after="40"/>',
                    '<w:b/><w:color w:val="595959"/>')
           + _style("Target", "Target", '<w:spacing w:after="200"/>')
           + _style("Suggestion", "Suggestion", '<w:ind w:left="360"/>', '<w:color w:val="1F6F3F"/>')
           + _style("Note", "Note", '<w:ind w:left="360"/><w:spacing w:after="200"/>',
                    '<w:i/><w:color w:val="7F6000"/><w:sz w:val="20"/>')
           + "</w:styles>")


def _para(style: str, text: str) -> str:
    lines = _INVALID_XML.sub("", text).split("\n")
    runs = "<w:br/>".join(f'<w:t xml:space="preserve">{escape(line)}</w:t>' for line in lines)
    return f'<w:p><w:pPr><w:pStyle w:val="{style}"/></w:pPr><w:r>{runs}</w:r></w:p>'


def bitext_paragraphs(bitext: dict, untranslated: str = DEFAULT_DOCX_UNTRANSLATED) -> list[tuple[str, str]]:
    """Return the (style, text) paragraphs a bitext becomes, in order.

    The title, then per segment: the source (`Source`, or `SourceHeading` for a
    heading), the target (`Target`, or `Heading<level>`; `untranslated` where it
    is empty), then `Suggestion` and `Note` when the segment has them.
    """
    out = [("Title", bitext.get("title") or "")]
    for seg in bitext["segments"]:
        heading = seg.get("kind") == "heading"
        level = min(max(int(seg.get("level", 2)), 1), 4)
        out.append(("SourceHeading" if heading else "Source", seg.get("source", "")))
        target = seg.get("target") or untranslated.format(n=seg["n"])
        out.append((f"Heading{level}" if heading else "Target", target))
        if seg.get("suggestion"):
            out.append(("Suggestion", seg["suggestion"]))
        if seg.get("note"):
            out.append(("Note", seg["note"]))
    return out


def _write(path: Path, body: str) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    document = (f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                f"<w:document {_NS}><w:body>{body}{_SECT}</w:body></w:document>")
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", _CONTENT_TYPES)
        z.writestr("_rels/.rels", _RELS)
        z.writestr("docProps/app.xml", _APP)
        z.writestr("word/_rels/document.xml.rels", _DOC_RELS)
        z.writestr("word/styles.xml", _STYLES)
        z.writestr("word/document.xml", document)
    return path


def write_docx(bitexts: list[dict], path: Path, untranslated: str = DEFAULT_DOCX_UNTRANSLATED) -> Path:
    """Write one or more bitexts, in the order given, to one .docx; a page break between documents."""
    bodies = ["".join(_para(s, t) for s, t in bitext_paragraphs(b, untranslated)) for b in bitexts]
    return _write(path, _PAGE_BREAK.join(bodies))


def _body(path: Path) -> str:
    with zipfile.ZipFile(path) as z:
        if GENERATOR not in z.read("docProps/app.xml").decode("utf-8"):
            raise ValueError(f"{path} was not written by {GENERATOR}; regenerate it from its bitext")
        match = _BODY.search(z.read("word/document.xml").decode("utf-8"))
    if match is None:
        raise ValueError(f"{path} has no document body")
    return match.group(1)


def merge_docx(paths: list[Path], out: Path) -> Path:
    """Join .docx files written by this module, in the order given, into `out`; a page break between.

    Raises ValueError for a file another program wrote (its styles are not these).
    A merged file merges again, so a group's file joins a book's like a chapter's.
    """
    if not paths:
        raise ValueError("nothing to merge")
    return _write(out, _PAGE_BREAK.join(_body(Path(p)) for p in paths))


def docx_paragraphs(path: Path) -> list[tuple[str, str]]:
    """Return the (style, text) paragraphs of a .docx this module wrote; page breaks are skipped."""
    out = []
    for inner in _PARAGRAPH.findall(_body(Path(path))):
        style = _STYLE.search(inner)
        if style is None:
            continue
        text = "".join("\n" if m.group(1) is None else m.group(1) for m in _TEXT.finditer(inner))
        text = text.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
        out.append((style.group(1), text))
    return out


def docx_problems(path: Path, bitexts: list[dict], untranslated: str = DEFAULT_DOCX_UNTRANSLATED) -> list[str]:
    """Report where a .docx does not hold exactly these bitexts' paragraphs, in this order."""
    want = [(s, _INVALID_XML.sub("", t)) for b in bitexts for s, t in bitext_paragraphs(b, untranslated)]
    try:
        have = docx_paragraphs(path)
    except (OSError, KeyError, ValueError, zipfile.BadZipFile) as exc:
        return [f"{path}: {exc}"]
    problems = []
    for i, (w, h) in enumerate(zip(want, have)):
        if w != h:
            problems.append(f"{path}: paragraph {i + 1} is {h[0]} {h[1][:40]!r}, expected {w[0]} {w[1][:40]!r}")
            break
    if len(want) != len(have):
        problems.append(f"{path}: {len(have)} paragraphs, expected {len(want)}")
    return problems
