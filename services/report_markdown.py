"""
report.md for any Markdown viewer.

The Sleep Study report carries HTML blocks that report.html lays out with CSS
(the System card, the overall summary's stat cards and matrices, the standby
context, the platform advice). A viewer that drops the styles (an MCP front
end, a chat window, a Markdown preview) runs their labels and values together
("ComputerMAA13U7DVBB26"). plain_markdown() turns those blocks into plain
Markdown: one "**Label:** value" line per field, Markdown tables with a header
row, bullet lists, and headings. report.html keeps the styled original.

Standard library only.
"""
from __future__ import annotations

import re
from html.parser import HTMLParser

_BLOCKS = {"div", "section", "header", "footer", "article", "p", "ul", "ol", "li", "details",
           "summary", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "pre"}
_NO_SPACE_BEFORE = set(",.;:)%/·—-]")


class _Converter(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.lines: list[str] = []
        self.cur: list[str] = []
        self.prefix = ""
        self.table = None          # rows of (text, is_header) cells
        self.row = None
        self.cell = None
        self.bold: list[int] = []  # where each open **…** starts in the target
        self.lists: list[list] = []
        self.label_cell = None     # a System-card cell: its first span is a label
        self.depth = 0
        self.after_close = False
        self.links: list = []      # open <a href>: (target list, href)

    # ── text ──
    def _target(self) -> list:
        return self.cell if self.cell is not None else self.cur

    def _put(self, text: str, raw: bool = False) -> None:
        target = self._target()
        if not raw and target:
            prev = "".join(target)[-1:]
            closed = self.after_close
            if prev and not prev.isspace() and text and not text[0].isspace() \
                    and text[0] not in _NO_SPACE_BEFORE and (closed or prev not in "(*`["):
                target.append(" ")
        self.after_close = False
        target.append(text)

    def handle_data(self, data):
        if not data.strip():
            if data and self._target():
                self._target().append(" ")
            return
        if data[0].isspace() and self._target():
            self._target().append(" ")
        self._put(" ".join(data.split()))

    def _flush(self, heading: str = "") -> None:
        text = " ".join("".join(self.cur).split()).replace("** **", " ").replace("****", "")
        if text:
            self.lines.append(heading + self.prefix + text)
        self.cur, self.prefix = [], ""

    # ── tags ──
    def handle_starttag(self, tag, attrs):
        cls = dict(attrs).get("class") or ""
        if tag == "table":
            self._flush()
            self.table = []
        elif tag == "tr" and self.table is not None:
            self.row = []
        elif tag in ("th", "td") and self.row is not None:
            self.cell, self.cell_header = [], tag == "th"
        elif tag in ("b", "strong"):
            target = self._target()
            self._put("**")
            self.bold.append(len(target) - 1)
        elif tag == "code":
            self._put("`")
        elif tag == "a":
            href = dict(attrs).get("href") or ""
            self._put("[" if href else "")
            self.links.append(href)
        elif tag == "br":
            if self.cell is not None:
                self._put("; ", raw=True)
            else:
                self._flush()
        elif tag in ("ul", "ol"):
            self._flush()
            self.lists.append([tag, 0])
        elif tag == "li":
            self._flush()
            if self.lists:
                self.lists[-1][1] += 1
                kind, n = self.lists[-1]
                self.prefix = f"{n}. " if kind == "ol" else "- "
            else:
                self.prefix = "- "
        elif tag in _BLOCKS:
            if self.cell is None:
                self._flush()
            if "ssx-cell" in cls:
                self.label_cell = "open"
            if "ssx-title" in cls:
                self.prefix = "#### "
        elif tag == "span" and self.label_cell == "open":
            self.label_cell = "label"

    def handle_endtag(self, tag):
        if tag in ("th", "td") and self.cell is not None:
            text = " ".join("".join(self.cell).split()).replace("****", "").replace("|", "\\|")
            self.row.append((text, self.cell_header))
            self.cell = None
        elif tag == "tr" and self.row is not None:
            if any(t for t, _ in self.row):
                self.table.append(self.row)
            self.row = None
        elif tag == "table" and self.table is not None:
            self._emit_table(self.table)
            self.table = None
        elif tag in ("b", "strong"):
            target = self._target()
            start = self.bold.pop() if self.bold else None
            if start is not None and not "".join(target[start + 1:]).strip():
                del target[start:]          # an empty <b></b> (a colour swatch)
            else:
                target.append("**")
                self.after_close = True
        elif tag == "code":
            self._target().append("`")
            self.after_close = True
        elif tag == "a" and self.links:
            href = self.links.pop()
            if href:
                self._target().append(f"]({href})")
                self.after_close = True
        elif tag == "span" and self.label_cell == "label":
            self._target().append(":")
            self.label_cell = "value"
        elif tag in ("ul", "ol"):
            self._flush()
            if self.lists:
                self.lists.pop()
        elif tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self._flush("### ")
        elif tag == "summary":
            text = " ".join("".join(self.cur).split())
            self.cur = [f"**{text}**"] if text else []
            self._flush()
        elif tag in _BLOCKS:
            if self.cell is None:
                self._flush()
            if tag == "div" and self.label_cell == "value":
                self.label_cell = None

    def _emit_table(self, rows: list) -> None:
        if not rows:
            return
        width = max(len(r) for r in rows)
        rows = [r + [("", False)] * (width - len(r)) for r in rows]
        if all(h for _, h in rows[0]) and len(rows) > 1:
            header, body = [t for t, _ in rows[0]], rows[1:]
        elif width == 2:
            header, body = ["Item", "Value"], rows
        else:
            header, body = [t for t, _ in rows[0]], rows[1:]
        header = [h or " " for h in header]
        self.lines += ["", "| " + " | ".join(header) + " |", "|" + "---|" * width]
        self.lines += ["| " + " | ".join(t for t, _ in r) + " |" for r in body]
        self.lines.append("")

    def result(self) -> str:
        self._flush()
        out = []

        def kind(line):
            s = line.lstrip()
            return "table" if s.startswith("|") else "list" if re.match(r"(- |\d+\. )", s) else "text"
        for line in self.lines:
            if not line.strip():
                if out and out[-1] != "":
                    out.append("")
                continue
            # One "- **Label:** value" item per System field.
            line = re.sub(r"^(\w[\w ()/-]{0,30}): \*\*(.+)\*\*$", r"- **\1:** \2", line)
            # Separate paragraphs: a viewer joins plain lines that touch.
            if out and out[-1] != "" and not (kind(line) == kind(out[-1]) != "text"):
                out.append("")
            out.append(line)
        return "\n".join(out).strip()


def html_to_markdown(fragment: str) -> str:
    """One HTML block of the report as plain Markdown."""
    conv = _Converter()
    conv.feed(fragment)
    conv.close()
    return conv.result()


_DETAILS = re.compile(r"^\s*<details[^>]*>\s*<summary>(.*?)</summary>\s*$")
_FENCE = re.compile(r"^\s*(`{3,}|~{3,})")
# <https://…>, <mailto:…>, <name@host>: Markdown autolinks, not HTML.
_AUTOLINK = re.compile(r"^\s*<(?:[A-Za-z][A-Za-z0-9+.-]{1,31}:[^\s<>]*|[^\s<>@]+@[^\s<>]+)>")
_INLINE_TAG = re.compile(r"</?(?:b|strong|i|em|u|br|code|a|span|small|sub|sup|mark|kbd)\b[^>]*>", re.I)
# A line that opens with one of these is a block of HTML; any other tag at
# the start of a line (<b>, <a>, …) is inline text in a Markdown line.
_BLOCK_START = re.compile(r"^\s*</?(?:div|section|header|footer|article|table|thead|tbody|tr|td|th|p|ul|ol|li|"
                          r"h[1-6]|blockquote|pre|details|summary|dl|dt|dd|figure|hr|nav|aside|main)\b", re.I)


def inline_markdown(line: str) -> str:
    """Inline HTML in one Markdown line (e.g. an agent's "- <b>Cause:</b> x",
    a table cell with <br>) as Markdown; `code spans` are left as they are."""
    parts = re.split(r"(`[^`]*`)", line)
    for i, part in enumerate(parts):
        if i % 2 or not _INLINE_TAG.search(part):
            continue
        part = re.sub(r"<br\s*/?>", " ", part, flags=re.I)
        part = re.sub(r'<a\b[^>]*href="([^"]*)"[^>]*>(.*?)</a>', r"[\2](\1)", part, flags=re.I)
        part = re.sub(r"</?(?:b|strong)\b[^>]*>", "**", part, flags=re.I)
        part = re.sub(r"</?(?:i|em)\b[^>]*>", "*", part, flags=re.I)
        part = re.sub(r"</?code\b[^>]*>", "`", part, flags=re.I)
        parts[i] = _INLINE_TAG.sub("", part)
    return "".join(parts)


def plain_markdown(markdown: str) -> str:
    """The report's Markdown with its HTML turned into plain Markdown. A block
    is a run of lines that opens with a block-level tag and keeps starting
    with "<"; <details><summary>…</summary> becomes a bold line and
    </details> goes; inline tags in other lines are converted. Fenced code
    blocks (``` / ~~~, any length) are left exactly as they are, blank lines
    included."""
    lines = markdown.split("\n")
    out, i, fence = [], 0, None      # fence: (char, length) of the open fence

    def blank():
        if out and out[-1] != "":
            out.append("")
    while i < len(lines):
        line = lines[i]
        m = _FENCE.match(line)
        if fence is not None:
            out.append(line)
            # Closed only by a delimiter-only line of the same character, at
            # least as long as the opening one.
            if m and m.group(1)[0] == fence[0] and len(m.group(1)) >= fence[1] \
                    and not line.strip()[len(m.group(1)):].strip():
                fence = None
            i += 1
            continue
        if m:
            fence = (m.group(1)[0], len(m.group(1)))
            out.append(line)
            i += 1
            continue
        if not line.strip():
            blank()
            i += 1
            continue
        m = _DETAILS.match(line)
        if m:
            out.append(f"**{html_to_markdown(m.group(1))}**")
            i += 1
            continue
        if line.strip() == "</details>":
            i += 1
            continue
        if _BLOCK_START.match(line):
            block = []
            while i < len(lines) and lines[i].lstrip().startswith("<") and not _FENCE.match(lines[i]) \
                    and not _AUTOLINK.match(lines[i]):
                block.append(lines[i])
                i += 1
            converted = html_to_markdown("\n".join(block))
            if converted:
                blank()
                out += [converted, ""]
            continue
        out.append(inline_markdown(line))
        i += 1
    return "\n".join(out).strip("\n") + "\n"
