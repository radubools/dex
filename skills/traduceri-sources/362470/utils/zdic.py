"""Cut a cached 汉典 (zdic.net) character page into its dictionary sections.

Mechanism only: `page_text` turns the saved HTML into readable lines, and
`sections` groups those lines under the site's own headings (基本解释, 详细解释,
國語辭典, 康熙字典, 说文解字, 音韵方言, 字源字形, …) so a caller can pull the
gloss, the 段注 or the fanqie it wants. Nothing here fetches a page — use
`utils.fetching.cached_page` for the bytes — and nothing decides what a section
means: a character study writes its own notes from whatever the section says.

The site repeats each heading in its navigation menu, echoes the headword and the
section name inside every block, and closes blocks with 「反馈」; all three are
dropped, so a body contains only the dictionary's own text.
"""

HEADINGS = ("基本解释", "详细解释", "國語辭典", "汉语辞典", "康熙字典", "说文解字",
            "说文解字注", "音韵方言", "字源字形", "百科")
DROP = {"反馈", "纠错反馈", "展开", "显示更多..."}
# 说文解字·【卷十】·【赤部】 and its 注 block; also 「↳ 獨 说文解字」 style echoes.
import re

_SECTION = re.compile(r"^(↳\s*)?(" + "|".join(HEADINGS) + r")(注?)\s*(·【.*】)?$")


def page_text(html: str) -> str:
    """Return a zdic page's visible text, one item per line, blanks collapsed."""
    import bs4  # imported lazily so the module loads without a parser
    soup = bs4.BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    text = re.sub(r"[ \t\u3000]+", " ", soup.get_text("\n"))
    return "\n".join(line.strip() for line in text.splitlines() if line.strip())


def sections(html: str, headword: str = "") -> dict[str, str]:
    """Return {section heading: body} for one zdic page, in document order.

    Repeated headings (a 说文 block for the headword and another for its 正字)
    are merged in order; a section with no body of its own is skipped. Pass the
    character as `headword` to also drop the line each block ends with, where the
    page repeats it before 「反馈」.
    """
    lines = page_text(html).splitlines()
    out: dict[str, list[str]] = {}
    current: str | None = None
    for line in lines:
        match = _SECTION.match(line)
        if match:
            name = match.group(2) + (match.group(3) or "")
            suffix = re.search(r"·【(.+?)】·【(.+?)】", line)
            if suffix:
                name = f"{name}·{suffix.group(1)}·{suffix.group(2)}"
            current = name
            out.setdefault(current, [])
            continue
        if current is None or line in DROP or line == headword or line == current.split("·")[0]:
            continue
        body = out[current]
        if body and body[-1] == line:  # the site echoes the heading text
            continue
        body.append(line)
    return {name: "\n".join(body).strip() for name, body in out.items() if body}
