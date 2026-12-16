"""Write the redline as a .docx with fixed formatting and real footnotes.

The file is built directly as Office Open XML, because the formatting is simple
and the common Python Word libraries don't support footnotes.
"""

from __future__ import annotations

import zipfile
from dataclasses import dataclass, field
from xml.sax.saxutils import escape

from .bill import Bill
from .engine import Flag, Outcome
from .statute import DEL, INS, MOVED, ORIG, Document, Node, Text

W_NS = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" ' \
       'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
GREEN, RED, PURPLE = "00803C", "C00000", "7030A0"
# The old place of moved text. It's only in the document, not a status of the statute's text.
MOVED_FROM = "moved_from"
_INDENT = {"section": 0, "subsection": 0, "paragraph": 1, "subparagraph": 2,
           "clause": 3, "subclause": 4, "item": 5, "subitem": 6, "subsubitem": 7}
SCOPE_NOTE = ("This redline shows only the text that the bill directly changes. It does not detect other laws "
              "whose cross-references are affected, so a clean redline is not the bill's full effect.")


def _run(text: str, props: str = "") -> str:
    if not text:
        return ""
    pieces = text.split("\n")
    body = "<w:br/>".join(f'<w:t xml:space="preserve">{escape(p)}</w:t>' for p in pieces)
    return f"<w:r>{f'<w:rPr>{props}</w:rPr>' if props else ''}{body}</w:r>"


APPENDIX_BOOKMARK = "Appendix"
UNREDLINED_BOOKMARK = "Unredlined"
# The words in a "not applied" flag that link, the first time they appear, to the list of instructions not redlined.
UNREDLINED_LINK_TEXT = "list of instructions not redlined"


def _internal_link(bookmark: str, text: str, props: str = "") -> str:
    """A link to a bookmark in this document."""
    return f'<w:hyperlink w:anchor="{bookmark}"><w:r><w:rPr><w:rStyle w:val="Hyperlink"/>{props}</w:rPr>' \
           f'<w:t xml:space="preserve">{escape(text)}</w:t></w:r></w:hyperlink>'


def _status_props(status: str) -> str:
    if status == INS:
        return f'<w:color w:val="{GREEN}"/><w:u w:val="single"/>'
    if status == DEL:
        return f'<w:strike/><w:color w:val="{RED}"/>'
    if status == MOVED:
        return f'<w:color w:val="{PURPLE}"/><w:u w:val="double"/>'
    if status == MOVED_FROM:
        return f'<w:dstrike/><w:color w:val="{PURPLE}"/>'
    return ""


# Paragraph style for fedline's own introductory text, in a sans-serif font so it stands apart
# from the statutory and bill text, which stays in the default serif font.
INTRO = "Intro"


def _para(content: str, style: str = "", indent: int = 0, keep: bool = False) -> str:
    props = ""
    if style:
        props += f'<w:pStyle w:val="{style}"/>'
    if keep:
        props += "<w:keepNext/>"
    if indent:
        props += f'<w:ind w:left="{indent * 360}"/>'
    return f"<w:p>{f'<w:pPr>{props}</w:pPr>' if props else ''}{content}</w:p>"


@dataclass
class _Piece:
    text: str
    status: str
    sources: tuple[str, ...] = ()
    bold: bool = False


@dataclass
class _Line:
    """A paragraph of redlined statutory text, or a flag callout when flag is set."""
    pieces: list[_Piece] = field(default_factory=list)
    indent: int = 0
    flag: Flag | None = None


class Writer:
    def __init__(self, bill: Bill, outcome: Outcome, source_url: str, version: str):
        self.bill, self.outcome, self.source_url, self.version = bill, outcome, source_url, version
        self.footnotes: list[str] = []
        self.first_note: dict[tuple[str, ...], int] = {}
        self.links: list[str] = []
        self.linked_unredlined = False

    def _message(self, text: str, props: str = "") -> str:
        """Runs for a flag's text, linking its first mention of the list of instructions not redlined."""
        at = text.find(UNREDLINED_LINK_TEXT)
        if self.linked_unredlined or at < 0 or not self.outcome.unredlined:
            return _run(text, props)
        self.linked_unredlined = True
        end = at + len(UNREDLINED_LINK_TEXT)
        return (_run(text[:at], props) + _internal_link(UNREDLINED_BOOKMARK, UNREDLINED_LINK_TEXT, props)
                + _run(text[end:], props))

    def _link(self, url: str, text: str) -> str:
        if url not in self.links:
            self.links.append(url)
        rid = f"rIdLink{self.links.index(url)}"
        return f'<w:hyperlink r:id="{rid}"><w:r><w:rPr><w:rStyle w:val="Hyperlink"/></w:rPr>' \
               f'<w:t xml:space="preserve">{escape(text)}</w:t></w:r></w:hyperlink>'

    def _footnote(self, sources: tuple[str, ...]) -> str:
        number = len(self.footnotes) + 1
        if sources in self.first_note:
            body = _run("See supra", "<w:i/>") + _run(f" note {self.first_note[sources]}.")
        else:
            self.first_note[sources] = number
            cites = [s.removeprefix("§ ") for s in sources]
            mark = "§§" if len(cites) > 1 else "§"
            body = _run(f"{self.bill.legis_num} {mark} {', '.join(cites)}.")
        self.footnotes.append(
            f'<w:footnote w:id="{number}"><w:p><w:pPr><w:pStyle w:val="FootnoteText"/></w:pPr>'
            f'<w:r><w:rPr><w:rStyle w:val="FootnoteReference"/></w:rPr><w:footnoteRef/></w:r>'
            f'{_run(" ")}{body}</w:p></w:footnote>')
        return f'<w:r><w:rPr><w:rStyle w:val="FootnoteReference"/></w:rPr>' \
               f'<w:footnoteReference w:id="{number}"/></w:r>'

    # Turning statutory text into lines

    def _pieces(self, text: Text, bold: bool = False) -> list[_Piece]:
        return [_Piece(s.text, s.status, s.sources, bold) for s in text.segments if s.text]

    def _lines(self, node: Node, flags: dict[int, list[Flag]], lines: list[_Line], root: bool = False,
               parent_indent: int = -1) -> None:
        # A generic "level" goes one step in from its parent.
        indent = 0 if root else _INDENT.get(node.kind, parent_indent + 1)
        pieces: list[_Piece] = []
        for part, bold in ((node.label, True), (node.heading, True), (node.body, False)):
            new = self._pieces(part, bold)
            if new:
                if pieces:
                    pieces.append(_Piece(" ", ORIG, (), False))
                pieces.extend(new)
        if pieces:
            lines.append(_Line(pieces, indent))
        lines.extend(_Line(flag=f) for f in flags.get(id(node), []))
        for child, ghost in _display_order(node):
            if ghost:
                self._ghost_lines(child, lines, indent, child.moved_by)
                continue
            if child.run_in and lines and lines[-1].flag is None and lines[-1].pieces:
                # Its designation is struck, and its text finishes the sentence before it.
                before = len(lines)
                self._lines(child, flags, lines, parent_indent=indent)
                own, lines[before:] = lines[before:], []
                for line in own:
                    if line.flag is None and line.pieces:
                        lines[before - 1].pieces += [_Piece(" ", ORIG, (), False)] + line.pieces
                    else:
                        lines.append(line)
                continue
            if child.kind == "continuation":
                # Text between subdivisions lines up with the text that introduced them.
                text = self._pieces(child.body)
                if text:
                    lines.append(_Line(text, indent))
                continue
            self._lines(child, flags, lines, parent_indent=indent)
        tail = self._pieces(node.tail)
        if tail:
            lines.append(_Line(tail, indent))

    def _ghost_lines(self, node: Node, lines: list[_Line], parent_indent: int, source: str) -> None:
        """A moved provision at its old place: its text as it stood before the bill, struck through in purple."""
        indent = _INDENT.get(node.original_kind or node.kind, parent_indent + 1)
        pieces: list[_Piece] = []
        for part, bold in ((node.label, True), (node.heading, True), (node.body, False)):
            text = part.before()
            if text:
                if pieces:
                    pieces.append(_Piece(" ", ORIG, (), False))
                pieces.append(_Piece(text, MOVED_FROM, (source,), bold))
        line = _Line(pieces, indent)
        lines.append(line)
        for child in node.original_order if node.original_order is not None else node.children:
            if not child.before_text():
                continue
            if child.kind == "continuation":
                line = _Line([_Piece(child.body.before(), MOVED_FROM, (source,))], indent)
                lines.append(line)
            elif not child.label.before():
                # Original text the bill moved into a provision it added, as when it splits a paragraph into
                # subparagraphs: where it was, it ran on in this provision's text.
                line.pieces.append(_Piece(child.before_text(), MOVED_FROM, (source,)))
            else:
                self._ghost_lines(child, lines, indent, source)
                line = _Line([], indent)
                lines.append(line)
        if node.tail.before():
            line.pieces.append(_Piece(node.tail.before(), MOVED_FROM, (source,)))
        lines[:] = [l for l in lines if l.flag is not None or l.pieces]

    def _render_lines(self, lines: list[_Line]) -> str:
        """Render lines, with one footnote per run of adjacent changes from the same provisions."""
        notes = self._note_placement(lines)
        out = []
        for line in lines:
            if line.flag is not None:
                out.append(self._flag_para(line.flag))
                continue
            content = ""
            for piece in line.pieces:
                props = ("<w:b/>" if piece.bold else "") + _status_props(piece.status)
                content += _run(piece.text, props)
                if id(piece) in notes:
                    content += self._footnote(notes[id(piece)])
            out.append(_para(content, indent=line.indent))
        return "".join(out)

    def _note_placement(self, lines: list[_Line]) -> dict[int, tuple[str, ...]]:
        """Map the piece that ends each change to the provisions it cites.

        Adjacent changes sharing a provision count as one change, such as a deletion and
        its replacement, or all the parts of a new subsection.
        """
        notes: dict[int, tuple[str, ...]] = {}
        last: _Piece | None = None
        cited: list[str] = []

        def close() -> None:
            nonlocal last, cited
            if last is not None:
                notes[id(last)] = tuple(dict.fromkeys(cited))
            last, cited = None, []

        for line in lines:
            for piece in line.pieces:
                if piece.status == ORIG:
                    if piece.text.strip():
                        close()
                    continue
                if last is not None and not set(piece.sources) & set(last.sources):
                    close()
                last = piece
                cited.extend(piece.sources)
        close()
        return notes

    def _flag_para(self, flag: Flag) -> str:
        return _para(self._message(f"[Flag {flag.number}, {flag.cite}: {flag.message}]",
                                   '<w:highlight w:val="yellow"/><w:sz w:val="18"/>'))

    # Document parts

    def _summary(self, passed: list[str]) -> str:
        o, b = self.outcome, self.bill
        blocking = [f for f in o.flags if f.blocking]
        notes = [f for f in o.flags if not f.blocking]
        out = [_para(_run(f"Redline of {b.legis_num}: {b.title}"), "Title")]
        out.append(_para(self._link(self.source_url, self.source_url), INTRO))
        out.append(_para(_run(f"Bill version: {self.version}. Baseline: US Code, current through "
                              f"{self._release()}."), INTRO))
        out.append(_para(_run(f"{o.applied} of {o.total} instructions applied. {len(blocking)} not applied or "
                              f"unverified, {len(notes)} to review.", "<w:b/>"), INTRO))
        out.append(_para(_run("Key: ") + _run("added text", _status_props(INS)) + _run("; ") +
                         _run("deleted text", _status_props(DEL)) + _run("; ") +
                         _run("moved text", _status_props(MOVED)) + _run(" where the bill moves it, and ") +
                         _run("where it was", _status_props(MOVED_FROM)) + _run(". Unchanged text is black."), INTRO))
        out.append(_para(_run(SCOPE_NOTE), INTRO))
        if b.provisions:
            cites = ", ".join(p.cite.removeprefix("§ ") for p in b.provisions)
            out.append(_para(_run(f"This bill also has provisions that do not amend statutory text (§§ {cites}). "
                                  "They are in the ") + _internal_link(APPENDIX_BOOKMARK, "appendix") + _run("."), INTRO))
        if any(d.basis == "note" for d in o.documents):
            out.append(_para(_run("Redlines marked as based on a Code note use the text printed in the Code's "
                                  "notes, which may be incomplete or out of date."), INTRO))
        for doc in o.documents:
            for where, node in _superseded(doc.root):
                out.append(_para(_run(f"{doc.title}{where} is not shown. The Code keeps it only to note a repeal, "
                                      f"and {node.superseded_by} of the bill gives its designation to another "
                                      f"{node.kind}."), INTRO))
        out.append(_para(_run("Verification"), "Heading2"))
        out.extend(_para(_run(p), "ListBullet") for p in passed)
        if blocking:
            out.append(_para(_run("Not applied or unverified"), "Heading2"))
            out.extend(self._exception(f) for f in blocking)
        if notes:
            out.append(_para(_run("To review"), "Heading2"))
            out.extend(self._exception(f) for f in notes)
        return "".join(out)

    def _exception(self, flag: Flag) -> str:
        return _para(self._message(f"Flag {flag.number} ({flag.cite}): {flag.message}"), "ListBullet")

    def _release(self) -> str:
        points = sorted(set(self.outcome.release_points.values()))
        return ", ".join(f"P.L. {p}" for p in points) if points else "an unknown release point"

    def _document(self, doc: Document, flags: dict[int, list[Flag]]) -> str:
        out = [_para(_run(f"{self.bill.legis_num}: {self.bill.title}"), INTRO, keep=True)]
        out.append(_para(self._link(self.source_url, self.source_url), INTRO, keep=True))
        out.append(_para(_run(doc.title), "Heading1", keep=True))
        if doc.basis == "note":
            out.append(_para(_run("Based on a Code note, which may be incomplete or out of date. " + doc.intro),
                             "Note"))
        elif doc.basis == "new":
            out.append(_para(_run("New section added by this bill. The Code's editors assign its Code number "
                                  "if it is enacted."), "Note"))
        else:
            out.append(_para(_run(f"Source: Office of the Law Revision Counsel, release point "
                                  f"{self._release().removeprefix('P.L. ')}."), "Note"))
        out.extend(self._flag_para(f) for f in self.outcome.flags
                   if f.doc is doc and (f.node is None))
        lines: list[_Line] = []
        self._lines(doc.root, flags, lines, root=True)
        out.append(self._render_lines(lines))
        if doc.credit:
            out.append(_para(_run(doc.credit), "Note"))
        return "".join(out)

    def _unredlined(self) -> str:
        heading = _run("Instructions not redlined")
        out = [_para(f'<w:bookmarkStart w:id="1" w:name="{UNREDLINED_BOOKMARK}"/>{heading}<w:bookmarkEnd w:id="1"/>',
                     "Heading1")]
        out.append(_para(_run("The tool could not apply these instructions to statutory text. Each is reproduced "
                              "from the bill."), INTRO))
        for item in self.outcome.unredlined:
            out.append(_para(_run(f"{item.cite}: ", "<w:b/>") + _run(item.raw)))
            out.append(_para(_run(f"Reason: {item.reason}."), "Note"))
        return "".join(out)

    def _appendix(self) -> str:
        heading = _run("Appendix: provisions that do not amend statutory text")
        out = [_para(f'<w:bookmarkStart w:id="0" w:name="{APPENDIX_BOOKMARK}"/>{heading}<w:bookmarkEnd w:id="0"/>',
                     "Heading1")]
        for provision in self.bill.provisions:
            out.append(_para(_run(f"{provision.cite}. {provision.header}", "<w:b/>"), keep=True))
            out.extend(_para(_run(line)) for line in provision.text.split("\n") if line)
        return "".join(out)

    def body(self, passed: list[str]) -> str:
        o = self.outcome
        for number, flag in enumerate(sorted(o.flags, key=lambda f: not f.blocking), 1):
            flag.number = number
        flags: dict[int, list[Flag]] = {}
        for flag in o.flags:
            if flag.node is not None:
                flags.setdefault(id(flag.node), []).append(flag)
        blocks = [self._summary(passed)]
        blocks.extend(self._document(doc, flags) for doc in o.documents)
        if o.unredlined:
            blocks.append(self._unredlined())
        if self.bill.provisions:
            blocks.append(self._appendix())
        return _SECTION_BREAK.join(blocks) + _PAGE_SETUP


def _superseded(node: Node, where: str = ""):
    """Placeholders left out of the redline because the bill gave their designations to other provisions,
    as (where, node), where is like "(a)" or "(b)(2)"."""
    for child in node.children:
        if child.kind == "continuation":
            continue
        here = f"{where}({child.value})" if child.value else where
        if child.superseded_by:
            yield here, child
        else:
            yield from _superseded(child, here)


def _display_order(node: Node) -> list[tuple[Node, bool]]:
    """node's children in order, each with whether it's the old place of a moved one. Old places go just
    before the first child that didn't move and followed them in the original order."""
    if node.original_order is None:
        return [(c, False) for c in node.children if not c.superseded_by]
    original = {id(c): i for i, c in enumerate(node.original_order)}
    ghosts = [c for c in node.original_order if c.moved_by]
    out: list[tuple[Node, bool]] = []
    for child in node.children:
        if child.superseded_by:
            continue
        if id(child) in original and not child.moved_by:
            while ghosts and original[id(ghosts[0])] < original[id(child)]:
                out.append((ghosts.pop(0), True))
        out.append((child, False))
    out.extend((g, True) for g in ghosts)
    return out


_FOOTER_REF = '<w:footerReference w:type="default" r:id="rIdFooter"/>'
_PAGE_LAYOUT = '<w:pgSz w:w="12240" w:h="15840"/>' \
               '<w:pgMar w:top="1440" w:right="1440" w:bottom="1440" w:left="1440" ' \
               'w:header="720" w:footer="720" w:gutter="0"/>'
# Word requires the footer reference first, then the section type, then the page layout.
_PAGE_SETUP = f'<w:sectPr>{_FOOTER_REF}{_PAGE_LAYOUT}</w:sectPr>'
_SECTION_BREAK = f'<w:p><w:pPr><w:sectPr>{_FOOTER_REF}<w:type w:val="nextPage"/>{_PAGE_LAYOUT}</w:sectPr></w:pPr></w:p>'

_STYLES = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:styles {W_NS}>
<w:docDefaults><w:rPrDefault><w:rPr><w:rFonts w:ascii="Times New Roman" w:hAnsi="Times New Roman" w:cs="Times New Roman"/><w:sz w:val="22"/></w:rPr></w:rPrDefault>
<w:pPrDefault><w:pPr><w:spacing w:after="120"/></w:pPr></w:pPrDefault></w:docDefaults>
<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/></w:style>
<w:style w:type="paragraph" w:styleId="Intro"><w:name w:val="Intro"/><w:basedOn w:val="Normal"/><w:rPr><w:rFonts w:ascii="Arial" w:hAnsi="Arial" w:cs="Arial"/><w:sz w:val="20"/></w:rPr></w:style>
<w:style w:type="paragraph" w:styleId="Title"><w:name w:val="Title"/><w:basedOn w:val="Intro"/><w:pPr><w:spacing w:after="200"/></w:pPr><w:rPr><w:b/><w:sz w:val="32"/></w:rPr></w:style>
<w:style w:type="paragraph" w:styleId="Heading1"><w:name w:val="heading 1"/><w:basedOn w:val="Intro"/><w:pPr><w:keepNext/><w:spacing w:before="200" w:after="120"/><w:outlineLvl w:val="0"/></w:pPr><w:rPr><w:b/><w:sz w:val="28"/></w:rPr></w:style>
<w:style w:type="paragraph" w:styleId="Heading2"><w:name w:val="heading 2"/><w:basedOn w:val="Intro"/><w:pPr><w:keepNext/><w:spacing w:before="200" w:after="80"/><w:outlineLvl w:val="1"/></w:pPr><w:rPr><w:b/><w:sz w:val="24"/></w:rPr></w:style>
<w:style w:type="paragraph" w:styleId="ListBullet"><w:name w:val="List Bullet"/><w:basedOn w:val="Intro"/><w:pPr><w:ind w:left="360" w:hanging="360"/></w:pPr></w:style>
<w:style w:type="paragraph" w:styleId="Note"><w:name w:val="Note"/><w:basedOn w:val="Intro"/><w:rPr><w:color w:val="595959"/><w:sz w:val="18"/></w:rPr></w:style>
<w:style w:type="paragraph" w:styleId="FootnoteText"><w:name w:val="footnote text"/><w:basedOn w:val="Normal"/><w:pPr><w:spacing w:after="0"/></w:pPr><w:rPr><w:sz w:val="18"/></w:rPr></w:style>
<w:style w:type="character" w:styleId="FootnoteReference"><w:name w:val="footnote reference"/><w:rPr><w:vertAlign w:val="superscript"/></w:rPr></w:style>
<w:style w:type="character" w:styleId="Hyperlink"><w:name w:val="Hyperlink"/><w:rPr><w:color w:val="0563C1"/><w:u w:val="single"/></w:rPr></w:style>
</w:styles>"""

# Every page's footer: "Page N of M", centered, in fedline's own font.
_FOOTER = (f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<w:ftr {W_NS}>'
           f'<w:p><w:pPr><w:pStyle w:val="{INTRO}"/><w:jc w:val="center"/><w:spacing w:after="0"/></w:pPr>'
           '<w:r><w:t xml:space="preserve">Page </w:t></w:r><w:fldSimple w:instr=" PAGE "><w:r><w:t>1</w:t></w:r></w:fldSimple>'
           '<w:r><w:t xml:space="preserve"> of </w:t></w:r><w:fldSimple w:instr=" NUMPAGES "><w:r><w:t>1</w:t></w:r></w:fldSimple>'
           '</w:p></w:ftr>')

_SETTINGS = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:settings {W_NS}><w:footnotePr><w:footnote w:id="-1"/><w:footnote w:id="0"/></w:footnotePr></w:settings>"""

_CONTENT_TYPES = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
<Default Extension="xml" ContentType="application/xml"/>
<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
<Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>
<Override PartName="/word/settings.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.settings+xml"/>
<Override PartName="/word/footer1.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.footer+xml"/>
<Override PartName="/word/footnotes.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.footnotes+xml"/>
</Types>"""

_ROOT_RELS = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>
</Relationships>"""

_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def write_docx(path: str, bill: Bill, outcome: Outcome, source_url: str, version: str, passed: list[str]) -> None:
    writer = Writer(bill, outcome, source_url, version)
    body = writer.body(passed)
    document = f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<w:document {W_NS}><w:body>{body}</w:body></w:document>'
    separators = ('<w:footnote w:type="separator" w:id="-1"><w:p><w:r><w:separator/></w:r></w:p></w:footnote>'
                  '<w:footnote w:type="continuationSeparator" w:id="0"><w:p><w:r><w:continuationSeparator/></w:r></w:p></w:footnote>')
    footnotes = f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<w:footnotes {W_NS}>{separators}{"".join(writer.footnotes)}</w:footnotes>'
    rels = [
        f'<Relationship Id="rIdStyles" Type="{_REL}/styles" Target="styles.xml"/>',
        f'<Relationship Id="rIdSettings" Type="{_REL}/settings" Target="settings.xml"/>',
        f'<Relationship Id="rIdFootnotes" Type="{_REL}/footnotes" Target="footnotes.xml"/>',
        f'<Relationship Id="rIdFooter" Type="{_REL}/footer" Target="footer1.xml"/>',
    ]
    for i, url in enumerate(writer.links):
        rels.append(f'<Relationship Id="rIdLink{i}" Type="{_REL}/hyperlink" Target="{escape(url)}" TargetMode="External"/>')
    doc_rels = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                + "".join(rels) + "</Relationships>")
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as package:
        package.writestr("[Content_Types].xml", _CONTENT_TYPES)
        package.writestr("_rels/.rels", _ROOT_RELS)
        package.writestr("word/document.xml", document)
        package.writestr("word/styles.xml", _STYLES)
        package.writestr("word/settings.xml", _SETTINGS)
        package.writestr("word/footnotes.xml", footnotes)
        package.writestr("word/footer1.xml", _FOOTER)
        package.writestr("word/_rels/document.xml.rels", doc_rels)
