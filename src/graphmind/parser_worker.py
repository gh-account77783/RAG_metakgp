"""Subprocess worker for document text extraction.

The worker reads one small JSON request from stdin and writes one JSON result to
stdout. It never opens URLs, executes document content, or mutates application
stores.
"""

from __future__ import annotations

import csv
import io
import json
import re
import sys
import unicodedata
import zipfile
from pathlib import Path, PurePosixPath
from xml.etree import ElementTree


class WorkerFailure(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _normalize(text: str) -> str:
    return unicodedata.normalize(
        "NFC", text.replace("\x00", "").replace("\r\n", "\n").replace("\r", "\n")
    )


def _decode_utf8(path: Path) -> str:
    try:
        return _normalize(path.read_bytes().decode("utf-8-sig"))
    except UnicodeDecodeError as exc:
        raise WorkerFailure("document_encoding_error", "Text input must use UTF-8 encoding") from exc
    except OSError as exc:
        raise WorkerFailure("document_parse_error", "Document content could not be read") from exc


def _check_text_limit(segments: list[dict[str, object]], limit: int) -> None:
    if sum(len(str(segment["text"])) for segment in segments) > limit:
        raise WorkerFailure("parser_limit", "Extracted text exceeded its configured limit")


def _extract_txt(path: Path, limits: dict[str, int]) -> dict[str, object]:
    text = _decode_utf8(path)
    if not text.strip():
        raise WorkerFailure("empty_document", "Input contains no text")
    segments = [{"text": text, "locator": "text", "line_start": 1}]
    _check_text_limit(segments, limits["max_extracted_chars"])
    return {
        "media_type": "text/plain",
        "extractor_fingerprint": "txt-utf8-nfc-v1",
        "segments": segments,
        "warnings": [],
    }


def _passages(blocks: list[dict[str, object]], size: int) -> list[dict[str, object]]:
    """Group neighbouring blocks into passages that can be understood on their own.

    A paragraph alone is often one short line that says little without its
    neighbours. A passage holds up to ``size`` characters and ends early where a
    heading follows, once it is half full. A heading always stays with its text,
    and every passage of a long table starts with the table's column names.
    """
    segments: list[dict[str, object]] = []
    group: list[dict[str, object]] = []
    heading = under = None

    def finish() -> None:
        first, last = group[0], group[-1]
        locator = first["locator"] if first is last else f"{first['start']} to {last['end']}"
        if under and not (first is last and first["heading"]):
            locator = f'{locator} under "{under}"'
        text = ""
        for before, item in zip([None, *group], group):
            gap = "" if before is None else "\n" if item.get("table") and item["table"] == before.get("table") else "\n\n"
            text += gap + str(item["text"])
        segments.append({"text": columns(group) + text, "locator": locator})
        group.clear()

    def columns(items: list[dict[str, object]]) -> str:
        return f"{items[0]['columns']}\n" if items and items[0].get("columns") else ""

    for block in blocks:
        length = len(columns(group)) + sum(len(str(item["text"])) + 2 for item in group)
        full = length + len(str(block["text"])) > size or (block["heading"] and length > size // 2)
        if full and not all(item["heading"] or item.get("names") for item in group):
            waiting = []  # A heading or column names whose text does not fit go with that text.
            while group[-1]["heading"] or group[-1].get("names"):
                waiting.insert(0, group.pop())
            finish()
            group.extend(waiting)
            under = next((item["text"] for item in waiting if item["heading"]), under)
        if block["heading"]:
            heading = block["text"]
        if not group:
            under = heading
        group.append(block)
    if group:
        finish()
    return segments


def _line_block(text: str, start: int, end: int, label: str = "", *, heading: bool = False) -> dict[str, object]:
    first, last = f"line {start}", f"line {end}"
    locator = label or (first if start == end else f"lines {start}-{end}")
    return {"text": text, "locator": locator, "start": first, "end": last, "heading": heading}


def _extract_markdown(path: Path, limits: dict[str, int]) -> dict[str, object]:
    text = _decode_utf8(path)
    if not text.strip():
        raise WorkerFailure("empty_document", "Markdown input contains no text")
    lines = text.splitlines()
    blocks: list[dict[str, object]] = []
    index = 0
    while index < len(lines):
        raw = lines[index]
        stripped = raw.strip()
        if not stripped:
            index += 1
            continue
        heading_match = re.match(r"^(#{1,6})\s+(.+?)\s*#*$", stripped)
        if heading_match:
            heading = heading_match.group(2).strip()
            blocks.append(_line_block(heading, index + 1, index + 1,
                                      f'heading "{heading}" line {index + 1}', heading=True))
            index += 1
            continue
        if stripped.startswith(("```", "~~~")):
            marker = stripped[:3]
            start = index
            block = [raw]
            index += 1
            while index < len(lines):
                block.append(lines[index])
                if lines[index].strip().startswith(marker):
                    index += 1
                    break
                index += 1
            blocks.append(_line_block("\n".join(block), start + 1, index, f"code block lines {start + 1}-{index}"))
            continue
        if "|" in raw:
            start = index
            block: list[str] = []
            while index < len(lines) and lines[index].strip() and "|" in lines[index]:
                block.append(lines[index])
                index += 1
            if len(block) > 2 and re.fullmatch(r"[\s|:-]*-[\s|:-]*", block[1]):  # Two lines of column names, then rows.
                names = "\n".join(block[:2])
                blocks.append({**_line_block(names, start + 1, start + 2), "table": start + 1, "names": True})
                blocks += [{**_line_block(row, number, number), "table": start + 1, "columns": names}
                           for number, row in enumerate(block[2:], start + 3)]
            else:
                blocks.append(_line_block("\n".join(block), start + 1, index, f"table lines {start + 1}-{index}"))
            continue
        start = index
        block = []
        while index < len(lines):
            candidate = lines[index]
            value = candidate.strip()
            if not value or value.startswith(("```", "~~~")) or re.match(
                r"^#{1,6}\s+", value
            ):
                break
            if "|" in candidate and block:
                break
            block.append(candidate)
            index += 1
        if block:
            blocks.append(_line_block("\n".join(block), start + 1, start + len(block)))
        else:
            index += 1
    segments = _passages(blocks, limits["passage_chars"])
    _check_text_limit(segments, limits["max_extracted_chars"])
    return {
        "media_type": "text/markdown",
        "extractor_fingerprint": "markdown-utf8-passages-v4",
        "segments": segments,
        "warnings": ["raw_html_is_untrusted_text", "external_links_are_not_fetched"],
    }


def _valid_header(header: list[str]) -> bool:
    normalized = [value.strip() for value in header]
    if not normalized or any(not value for value in normalized):
        return False
    if len(set(value.casefold() for value in normalized)) != len(normalized):
        return False
    return not all(re.fullmatch(r"[-+]?\d+(?:\.\d+)?", value) for value in normalized)


def _extract_csv(
    path: Path, limits: dict[str, int], delimiter_setting: str = "auto"
) -> dict[str, object]:
    text = _decode_utf8(path)
    if not text.strip():
        raise WorkerFailure("empty_document", "CSV input contains no text")
    declared = {"comma": ",", "semicolon": ";", "tab": "\t", "pipe": "|"}
    delimiter = declared.get(delimiter_setting)
    if delimiter is None:
        try:
            dialect = csv.Sniffer().sniff(text[:65536], delimiters=",;\t|")
            delimiter = dialect.delimiter
        except csv.Error:
            delimiter = ","
    try:
        reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=True)
        header = next(reader)
    except (StopIteration, csv.Error) as exc:
        raise WorkerFailure("document_parse_error", "CSV structure is invalid") from exc
    if not _valid_header(header):
        raise WorkerFailure(
            "document_parse_error", "CSV requires a non-empty, unique header row"
        )
    if len(header) > 512:
        raise WorkerFailure("parser_limit", "CSV column count exceeds 512")
    header = [value.strip() for value in header]
    segments: list[dict[str, object]] = []
    try:
        for logical_row, row in enumerate(reader, start=2):
            if not row or not any(value.strip() for value in row):
                continue
            if len(row) != len(header):
                raise WorkerFailure(
                    "document_parse_error",
                    f"CSV row {logical_row} has {len(row)} columns; expected {len(header)}",
                )
            values = [_normalize(value) for value in row]
            rendered = " | ".join(f"{name}: {value}" for name, value in zip(header, values))
            columns = ", ".join(header)
            if len(columns) > 240:
                columns = columns[:237] + "..."
            segments.append(
                {
                    "text": rendered,
                    "locator": f"row {logical_row} columns {columns}",
                }
            )
            _check_text_limit(segments, limits["max_extracted_chars"])
    except csv.Error as exc:
        raise WorkerFailure("document_parse_error", "CSV structure is invalid") from exc
    if not segments:
        raise WorkerFailure("empty_document", "CSV contains a header but no data rows")
    delimiter_name = {",": "comma", ";": "semicolon", "\t": "tab", "|": "pipe"}.get(
        delimiter, "other"
    )
    return {
        "media_type": "text/csv",
        "extractor_fingerprint": f"csv-utf8-v1:delimiter={delimiter_name}",
        "segments": segments,
        "warnings": ["spreadsheet_formulas_are_inert_text"],
    }


_WORD_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_WORD_WRAPPERS = {_WORD_NS + name for name in ("sdt", "sdtContent", "customXml", "ins", "moveTo")}
_NOTE_MARKS = {_WORD_NS + "footnoteReference": "footnote", _WORD_NS + "endnoteReference": "endnote"}
_FALLBACK = "{http://schemas.openxmlformats.org/markup-compatibility/2006}Fallback"


def _word_blocks(parent: ElementTree.Element):
    """Children of a Word element, looking inside the content controls that may wrap them."""
    for child in parent:
        if child.tag in _WORD_WRAPPERS:
            yield from _word_blocks(child)
        else:
            yield child


def _xml_text(element: ElementTree.Element, notes: dict[str, str] | None = None) -> str:
    values: list[str] = []

    def read(node: ElementTree.Element) -> None:
        if node.tag == _FALLBACK:  # A second copy of the text, for old versions of Word.
            return
        if node.tag == _WORD_NS + "t" and node.text:
            values.append(node.text)
        elif node.tag == _WORD_NS + "tab":
            values.append("\t")
        elif node.tag == _WORD_NS + "noBreakHyphen":
            values.append("-")
        elif node.tag in {_WORD_NS + "br", _WORD_NS + "cr"}:
            values.append("\n")
        elif notes and node.tag in _NOTE_MARKS and (note := notes.get(_NOTE_MARKS[node.tag] + node.get(_WORD_NS + "id", ""))):
            values.append(f" [note: {note}]")
        for child in node:
            read(child)
        if node.tag == _WORD_NS + "p":
            values.append("\n")

    read(element)
    return _normalize("".join(values)).strip()


def _word_xml(xml: bytes) -> ElementTree.Element:
    lowered = xml.lower()
    if b"<!doctype" in lowered or b"<!entity" in lowered:
        raise WorkerFailure("document_parse_error", "DOCX XML declarations are not allowed")
    try:
        return ElementTree.fromstring(xml)
    except ElementTree.ParseError as exc:
        raise WorkerFailure("document_parse_error", "DOCX document XML is invalid") from exc


def _word_notes(parts: dict[str, bytes]) -> dict[str, str]:
    """Footnotes and endnotes by kind and number. Damaged ones do not stop the document being read."""
    notes = {}
    for kind, xml in parts.items():
        try:
            for note in _word_xml(xml):
                notes[kind + note.get(_WORD_NS + "id", "")] = " ".join(_xml_text(note).split())
        except WorkerFailure:
            continue
    return notes


def _safe_docx_archive(archive: zipfile.ZipFile, limits: dict[str, int]) -> None:
    infos = archive.infolist()
    if len(infos) > limits["max_archive_entries"]:
        raise WorkerFailure("parser_limit", "DOCX archive has too many entries")
    total = 0
    for info in infos:
        name = PurePosixPath(info.filename)
        if name.is_absolute() or ".." in name.parts:
            raise WorkerFailure("document_parse_error", "DOCX archive contains an unsafe path")
        if info.flag_bits & 0x1:
            raise WorkerFailure("encrypted_document", "Encrypted DOCX files are not supported")
        total += info.file_size
        if total > limits["max_archive_uncompressed_bytes"]:
            raise WorkerFailure("parser_limit", "DOCX expanded size exceeds its configured limit")
        if info.file_size > 0 and info.compress_size == 0:
            raise WorkerFailure("parser_limit", "DOCX entry has an invalid compression ratio")
        if info.compress_size and info.file_size / info.compress_size > 200:
            raise WorkerFailure("parser_limit", "DOCX entry compression ratio exceeds 200")


def _extract_docx(path: Path, limits: dict[str, int]) -> dict[str, object]:
    try:
        with zipfile.ZipFile(path) as archive:
            _safe_docx_archive(archive, limits)
            try:
                xml = archive.read("word/document.xml")
            except KeyError as exc:
                raise WorkerFailure(
                    "document_parse_error", "DOCX is missing word/document.xml"
                ) from exc
            present = set(archive.namelist())
            notes = _word_notes({kind: archive.read(name) for kind in ("footnote", "endnote")
                                 if (name := f"word/{kind}s.xml") in present})
    except WorkerFailure:
        raise
    except (OSError, zipfile.BadZipFile, RuntimeError) as exc:
        raise WorkerFailure("document_parse_error", "DOCX archive is invalid") from exc
    root = _word_xml(xml)
    body = root.find(f".//{_WORD_NS}body")
    if body is None:
        raise WorkerFailure("document_parse_error", "DOCX document body is missing")
    blocks: list[dict[str, object]] = []
    paragraph_number = 0
    table_number = 0
    for child in _word_blocks(body):
        if child.tag == _WORD_NS + "p":
            paragraph_number += 1
            text = _xml_text(child, notes)
            if text:
                style = child.find(f"./{_WORD_NS}pPr/{_WORD_NS}pStyle")
                style_name = style.get(_WORD_NS + "val") if style is not None else None
                suffix = f" ({style_name})" if style_name else ""
                place = f"paragraph {paragraph_number}"
                blocks.append({"text": text, "locator": place + suffix, "start": place, "end": place,
                               "heading": bool(re.match(r"(?i)(heading|title)", style_name or ""))})
        elif child.tag == _WORD_NS + "tbl":
            table_number += 1
            rows = (item for item in _word_blocks(child) if item.tag == _WORD_NS + "tr")
            names = ""  # The first row: the columns' names, or at worst a harmless repeat.
            for row_number, row in enumerate(rows, start=1):
                cells = [_xml_text(cell, notes) for cell in _word_blocks(row) if cell.tag == _WORD_NS + "tc"]
                if any(cells):
                    rendered = " | ".join(cells)
                    place = f"table {table_number} row {row_number}"
                    blocks.append({"text": rendered, "locator": f"{place} columns 1-{len(cells)}",
                                   "start": place, "end": place, "heading": False,
                                   "table": f"table {table_number}", "columns": names,
                                   "names": not names and len(cells) > 1})
                    names = names or " ".join(rendered.split()) if len(cells) > 1 else names
        _check_text_limit(blocks, limits["max_extracted_chars"])
    segments = _passages(blocks, limits["passage_chars"])
    if not segments:
        raise WorkerFailure("empty_document", "DOCX contains no extractable text")
    return {
        "media_type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "extractor_fingerprint": "docx-openxml-passages-v4",
        "segments": segments,
        "warnings": ["embedded_objects_and_external_relationships_are_not_processed"],
    }


_LIGATURES = str.maketrans({"\ufb00": "ff", "\ufb01": "fi", "\ufb02": "fl", "\ufb03": "ffi", "\ufb04": "ffl"})


def readable_pdf_text(text: str) -> str:
    """Undo what typesetting does to words, so that searching for a word finds it."""
    text = _normalize(text).translate(_LIGATURES)
    return re.sub(r"\u00ad\n?|(?<=[a-z])-\n(?=[a-z])", "", text).strip()


def _extract_pdf(path: Path, limits: dict[str, int]) -> dict[str, object]:
    try:
        import pypdf

        reader = pypdf.PdfReader(path, strict=True)
        if reader.is_encrypted:
            raise WorkerFailure("encrypted_document", "Encrypted PDF files are not supported")
        if len(reader.pages) == 0:
            raise WorkerFailure("empty_document", "PDF contains no pages")
        if len(reader.pages) > limits["max_pdf_pages"]:
            raise WorkerFailure("parser_limit", "PDF page count exceeds its configured limit")
        segments: list[dict[str, object]] = []
        for page_number, page in enumerate(reader.pages, start=1):
            text = readable_pdf_text(page.extract_text() or "")
            if text:
                segments.append({"text": text, "locator": f"page {page_number}"})
                _check_text_limit(segments, limits["max_extracted_chars"])
    except WorkerFailure:
        raise
    except Exception as exc:
        raise WorkerFailure("document_parse_error", "PDF structure is invalid") from exc
    if not segments:
        raise WorkerFailure(
            "ocr_required", "PDF has pages but no extractable text; OCR is not supported"
        )
    return {
        "media_type": "application/pdf",
        "extractor_fingerprint": f"pdf-pypdf-{pypdf.__version__}-text-v2",
        "segments": segments,
        "warnings": ["pdf_layout_and_reading_order_may_not_be_preserved", "ocr_is_not_supported"],
    }


def _extract(request: dict[str, object]) -> dict[str, object]:
    try:
        path = Path(str(request["path"]))
        suffix = str(request["suffix"]).casefold()
        raw_limits = request["limits"]
        if not isinstance(raw_limits, dict):
            raise TypeError
        limits = {str(key): int(value) for key, value in raw_limits.items()}
    except (KeyError, TypeError, ValueError) as exc:
        raise WorkerFailure("document_parse_error", "Parser request is invalid") from exc
    extractors = {
        ".txt": _extract_txt,
        ".md": _extract_markdown,
        ".markdown": _extract_markdown,
        ".docx": _extract_docx,
        ".pdf": _extract_pdf,
    }
    if suffix == ".csv":
        return _extract_csv(path, limits, str(request.get("csv_delimiter", "auto")))
    extractor = extractors.get(suffix)
    if extractor is None:
        raise WorkerFailure("document_parse_error", "Document format is unsupported")
    return extractor(path, limits)


def main() -> None:
    try:
        request = json.loads(sys.stdin.read())
        if not isinstance(request, dict):
            raise WorkerFailure("document_parse_error", "Parser request is invalid")
        result = _extract(request)
        response = {"ok": True, **result}
    except WorkerFailure as exc:
        response = {"ok": False, "code": exc.code, "message": str(exc)}
    except Exception:
        response = {
            "ok": False,
            "code": "document_parse_error",
            "message": "Document extraction failed",
        }
    # ASCII JSON is portable across Windows code pages; the parent decodes it as UTF-8.
    sys.stdout.write(json.dumps(response, ensure_ascii=True))


if __name__ == "__main__":
    main()
