"""Run: <venv python> test_docx.py — writes chapter .docx files from real bitexts, merges them, re-reads them."""
import json, sys, tempfile, zipfile
from pathlib import Path
from xml.dom import minidom

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "utils"))
from bitext_docx import write_docx, merge_docx, docx_paragraphs, docx_problems, bitext_paragraphs
from book_tasks import plan, chapter_slug

FIX = HERE.parent / "widgets/bitext/test/fixtures"
bitexts = [json.loads(p.read_text()) for p in sorted(FIX.glob("*.bitext.json"))]
book = HERE.parents[3] / "assets/traduceri/https-www-hetushu-com-book-38-index-html-please"
bitexts += [json.loads(p.read_text()) for p in sorted(book.glob("*-cap-00[1-3].bitext.json"))]
assert len(bitexts) >= 3, len(bitexts)

with tempfile.TemporaryDirectory() as d:
    d = Path(d)
    files = [write_docx([b], d / f"ch{i}.docx") for i, b in enumerate(bitexts)]
    for f, b in zip(files, bitexts):
        with zipfile.ZipFile(f) as z:
            for name in z.namelist():
                if name.endswith(".xml") or name.endswith(".rels"):
                    minidom.parseString(z.read(name))      # every part is well-formed XML
        assert docx_problems(f, [b]) == [], docx_problems(f, [b])
        paras = docx_paragraphs(f)
        # source then target for every segment, in order
        seg = b["segments"][0]
        assert paras[1] == (("SourceHeading" if seg.get("kind") == "heading" else "Source"), seg["source"]), paras[1]
    group = merge_docx(files[:2], d / "group.docx")
    whole = merge_docx([group, *files[2:]], d / "book.docx")        # a merge merges again
    assert docx_problems(whole, bitexts) == [], docx_problems(whole, bitexts)
    assert docx_problems(whole, bitexts[::-1]) != []                # order is checked
    try:
        (d / "foreign.docx").write_bytes(b"not a zip"); merge_docx([d / "foreign.docx"], d / "x.docx")
        raise SystemExit("merged a foreign file")
    except Exception as e:
        assert "zip" in str(e).lower() or "written" in str(e)
    print("docx ok:", len(bitexts), "bitexts,", len(docx_paragraphs(whole)), "paragraphs in merged book")

# plan
small = plan("fanrenxiuxianzhuan", [f"u{i}" for i in range(40)])
assert [c["slug"] for c in small["children"]][:2] == ["fanrenxiuxianzhuan-c0001", "fanrenxiuxianzhuan-c0002"]
big = plan("凡人 fanren-book", [f"u{i}" for i in range(2445)])
assert len(big["children"]) == 49 and big["children"][-1]["first"] == 2401 and big["children"][-1]["last"] == 2445
assert big["children"][0]["slug"] == "fanrenbook-g001" and all(len(g["chapters"]) <= 50 for g in big["children"])
assert chapter_slug("fanren-book", 2401, 2445) == "fanrenbook-c2401"
assert len(plan("b", list(range(51)))["children"]) == 2
try:
    plan("b", list(range(2501))); raise SystemExit("no refusal past 2500")
except ValueError:
    pass
print("plan ok")
