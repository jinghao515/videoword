from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import zipfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable
from xml.etree import ElementTree


CONVERTER_VERSION = "native-3"
NATIVE_EXTENSIONS = {".md", ".markdown", ".txt", ".csv", ".xlsx", ".docx"}
MINERU_EXTENSIONS = {".pdf", ".pptx", ".png", ".jpg", ".jpeg", ".tif", ".tiff"}
SUPPORTED_EXTENSIONS = NATIVE_EXTENSIONS | MINERU_EXTENSIONS


class ConversionError(RuntimeError):
    pass


@dataclass
class Block:
    block_id: str
    text: str
    heading: str | None
    locator: dict[str, Any]


@dataclass
class ConvertedDocument:
    source_hash: str
    parser: str
    parser_version: str
    markdown: str
    blocks: list[Block]
    quality: str = "ok"
    warnings: list[str] = field(default_factory=list)
    parser_artifacts: dict[str, list[str]] = field(default_factory=dict)

    def metadata(self) -> dict[str, Any]:
        return {
            "source_hash": self.source_hash,
            "parser": self.parser,
            "parser_version": self.parser_version,
            "quality": self.quality,
            "warnings": self.warnings,
            "parser_artifacts": self.parser_artifacts,
            "block_count": len(self.blocks),
            "blocks": [asdict(block) for block in self.blocks],
        }


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def content_hash(text: str) -> str:
    return hashlib.sha256(text.strip().encode("utf-8")).hexdigest()


def pdf_has_text_layer(
    path: Path,
    *,
    minimum_chars: int = 80,
    minimum_ratio: float = 0.6,
    sample_pages: int = 8,
    probe_python: Path | None = None,
) -> tuple[bool, dict[str, Any]]:
    """Sample a PDF and decide whether native extraction is suitable."""
    try:
        import fitz
    except ImportError:
        if probe_python is None or not probe_python.is_file():
            return False, {"reason": "PDF text probe is unavailable", "sampled_pages": 0}
        process = subprocess.run(
            [
                str(probe_python),
                str(Path(__file__).with_name("pdf_probe.py")),
                "probe",
                str(path),
                "--sample-pages",
                str(sample_pages),
                "--minimum-chars",
                str(minimum_chars),
                "--minimum-ratio",
                str(minimum_ratio),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if process.returncode != 0:
            return False, {"reason": f"PDF text probe failed: {process.stderr.strip()[:500]}", "sampled_pages": 0}
        try:
            detail = json.loads(process.stdout)
        except json.JSONDecodeError:
            return False, {"reason": "PDF text probe returned invalid JSON", "sampled_pages": 0}
        result = bool(detail.pop("has_text_layer", False))
        detail["reason"] = "usable text layer" if result else "scanned or sparse text layer"
        detail["probe"] = "pypdfium2"
        return result, detail
    try:
        document = fitz.open(path)
    except Exception as exc:
        return False, {"reason": f"PDF sampling failed: {exc}", "sampled_pages": 0}
    try:
        page_count = len(document)
        if page_count == 0:
            return False, {"reason": "PDF has no pages", "sampled_pages": 0}
        count = min(max(1, sample_pages), page_count)
        if count == 1:
            indexes = [0]
        else:
            indexes = sorted({round(index * (page_count - 1) / (count - 1)) for index in range(count)})
        lengths: list[int] = []
        for index in indexes:
            text = document[index].get_text("text") or ""
            lengths.append(len(re.sub(r"\s+", "", text)))
        usable = sum(length >= minimum_chars for length in lengths)
        ratio = usable / max(1, len(lengths))
        result = ratio >= minimum_ratio
        return result, {
            "reason": "usable text layer" if result else "scanned or sparse text layer",
            "page_count": page_count,
            "sampled_pages": len(indexes),
            "usable_pages": usable,
            "usable_ratio": round(ratio, 3),
            "minimum_chars": minimum_chars,
        }
    finally:
        document.close()


def read_text_file(path: Path) -> str:
    for encoding in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return path.read_text(encoding=encoding)
        except UnicodeDecodeError:
            continue
    return path.read_text(encoding="utf-8", errors="replace")


def _clean_text(value: Any) -> str:
    if value is None:
        return ""
    return re.sub(r"\s+", " ", str(value)).strip()


def _paragraph_blocks(text: str, prefix: str = "p") -> list[Block]:
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    blocks: list[Block] = []
    heading: str | None = None
    paragraph: list[str] = []
    start_line = 1

    def flush(end_line: int) -> None:
        nonlocal paragraph, start_line
        value = "\n".join(paragraph).strip()
        if value:
            blocks.append(
                Block(
                    block_id=f"{prefix}{len(blocks) + 1}",
                    text=value,
                    heading=heading,
                    locator={"line_start": start_line, "line_end": end_line},
                )
            )
        paragraph = []

    for number, line in enumerate(lines, start=1):
        stripped = line.strip()
        match = re.match(r"^(#{1,6})\s+(.+)$", stripped)
        if match:
            flush(number - 1)
            heading = match.group(2).strip()
            blocks.append(
                Block(
                    block_id=f"{prefix}{len(blocks) + 1}",
                    text=heading,
                    heading=heading,
                    locator={"line_start": number, "line_end": number, "kind": "heading"},
                )
            )
            start_line = number + 1
        elif not stripped:
            flush(number - 1)
            start_line = number + 1
        else:
            if not paragraph:
                start_line = number
            paragraph.append(stripped)
    flush(len(lines))
    return blocks


def _add_mineru_page_locators(blocks: list[Block], content_list_path: Path) -> None:
    try:
        payload = json.loads(content_list_path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return
    if not isinstance(payload, list):
        return

    candidates: list[dict[str, Any]] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        text = _clean_text(item.get("text"))
        page_index = item.get("page_idx")
        if not text or not isinstance(page_index, int) or page_index < 0:
            continue
        candidates.append({"text": text, "page_index": page_index, "bbox": item.get("bbox")})

    used: set[int] = set()
    for block in blocks:
        block_text = _clean_text(block.text)
        if not block_text or block_text.startswith("![]("):
            continue
        match_index = next(
            (index for index, item in enumerate(candidates) if index not in used and item["text"] == block_text),
            None,
        )
        if match_index is None:
            continue
        used.add(match_index)
        match = candidates[match_index]
        page_number = match["page_index"] + 1
        block.locator.update({"page_start": page_number, "page_end": page_number})
        bbox = match.get("bbox")
        if isinstance(bbox, list) and len(bbox) == 4:
            block.locator["bbox"] = bbox


def _render_blocks(blocks: Iterable[Block]) -> str:
    parts: list[str] = []
    current_heading: str | None = None
    for block in blocks:
        if block.heading and block.heading != current_heading and block.locator.get("kind") != "heading":
            parts.append(f"## {block.heading}")
            current_heading = block.heading
        if block.locator.get("kind") == "heading":
            parts.append(f"## {block.text}")
            current_heading = block.heading
        else:
            parts.append(block.text)
    return "\n\n".join(part for part in parts if part.strip()).strip() + "\n"


def convert_markdown_or_text(path: Path, source_hash: str) -> ConvertedDocument:
    text = read_text_file(path)
    blocks = _paragraph_blocks(text)
    quality = "ok" if text.strip() else "warning"
    warnings = [] if text.strip() else ["No text was extracted"]
    return ConvertedDocument(source_hash, "native-text", CONVERTER_VERSION, _render_blocks(blocks), blocks, quality, warnings)


def convert_csv(path: Path, source_hash: str) -> ConvertedDocument:
    text = read_text_file(path)
    sample = text[:8192]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",\t;|")
    except csv.Error:
        dialect = csv.excel
    rows = list(csv.reader(io.StringIO(text, newline=""), dialect=dialect))
    if not rows:
        return ConvertedDocument(source_hash, "native-csv", CONVERTER_VERSION, "", [], "warning", ["CSV is empty"])
    headers = [_clean_text(value) or f"column_{index + 1}" for index, value in enumerate(rows[0])]
    blocks: list[Block] = []
    for row_number, row in enumerate(rows[1:], start=2):
        values = [_clean_text(value) for value in row]
        if not any(values):
            continue
        pairs = [f"{headers[index] if index < len(headers) else f'column_{index + 1}'}: {value}" for index, value in enumerate(values) if value]
        blocks.append(
            Block(
                block_id=f"row-{row_number}",
                text="\n".join(f"- {pair}" for pair in pairs),
                heading=path.stem,
                locator={"row_start": row_number, "row_end": row_number},
            )
        )
    return ConvertedDocument(source_hash, "native-csv", CONVERTER_VERSION, _render_blocks(blocks), blocks)


def convert_xlsx(path: Path, source_hash: str) -> ConvertedDocument:
    try:
        from openpyxl import load_workbook
        from openpyxl.utils import get_column_letter
    except ImportError as exc:
        raise ConversionError("openpyxl is required for XLSX conversion") from exc
    workbook = load_workbook(path, read_only=True, data_only=True)
    blocks: list[Block] = []
    warnings: list[str] = []
    try:
        for sheet in workbook.worksheets:
            rows = sheet.iter_rows(values_only=True)
            first = next(rows, None)
            if first is None:
                continue
            headers = [_clean_text(value) or f"column_{index + 1}" for index, value in enumerate(first)]
            for row_number, row in enumerate(rows, start=2):
                values = [_clean_text(value) for value in row]
                if not any(values):
                    continue
                pairs = [
                    f"{headers[index] if index < len(headers) else f'column_{index + 1}'}: {value}"
                    for index, value in enumerate(values)
                    if value
                ]
                last_column = get_column_letter(max(1, len(row)))
                blocks.append(
                    Block(
                        block_id=f"{sheet.title}-row-{row_number}",
                        text="\n".join(f"- {pair}" for pair in pairs),
                        heading=sheet.title,
                        locator={"sheet": sheet.title, "cell_range": f"A{row_number}:{last_column}{row_number}"},
                    )
                )
    finally:
        workbook.close()
    quality = "ok" if blocks else "warning"
    if not blocks:
        warnings.append("Workbook contains no non-empty data rows")
    return ConvertedDocument(source_hash, "native-openpyxl", CONVERTER_VERSION, _render_blocks(blocks), blocks, quality, warnings)


def _word_text(element: ElementTree.Element, namespace: dict[str, str]) -> str:
    return "".join(node.text or "" for node in element.findall(".//w:t", namespace)).strip()


def convert_docx(path: Path, source_hash: str) -> ConvertedDocument:
    with zipfile.ZipFile(path) as archive:
        root = ElementTree.fromstring(archive.read("word/document.xml"))
    namespace = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
    body = root.find("w:body", namespace)
    if body is None:
        raise ConversionError("DOCX document body is missing")
    blocks: list[Block] = []
    paragraph_number = 0
    table_number = 0
    heading: str | None = None
    for element in list(body):
        tag = element.tag.rsplit("}", 1)[-1]
        if tag == "p":
            paragraph_number += 1
            text = _word_text(element, namespace)
            if not text:
                continue
            style_node = element.find("./w:pPr/w:pStyle", namespace)
            style = style_node.get(f"{{{namespace['w']}}}val", "") if style_node is not None else ""
            is_heading = style.lower().startswith("heading") or style.startswith("标题")
            if is_heading:
                heading = text
            blocks.append(
                Block(
                    block_id=f"p-{paragraph_number}",
                    text=text,
                    heading=heading,
                    locator={"paragraph": paragraph_number, "kind": "heading" if is_heading else "paragraph"},
                )
            )
        elif tag == "tbl":
            table_number += 1
            rows = element.findall("./w:tr", namespace)
            for row_number, row in enumerate(rows, start=1):
                cells = [_word_text(cell, namespace) for cell in row.findall("./w:tc", namespace)]
                if not any(cells):
                    continue
                blocks.append(
                    Block(
                        block_id=f"table-{table_number}-row-{row_number}",
                        text=" | ".join(cells),
                        heading=heading or f"Table {table_number}",
                        locator={"table": table_number, "row": row_number},
                    )
                )
    quality = "ok" if blocks else "warning"
    warnings = [] if blocks else ["DOCX contains no extractable text"]
    return ConvertedDocument(source_hash, "native-docx-xml", CONVERTER_VERSION, _render_blocks(blocks), blocks, quality, warnings)


def convert_pdf_native(path: Path, source_hash: str, probe_python: Path | None = None) -> ConvertedDocument:
    try:
        import fitz
    except ImportError:
        if probe_python is None or not probe_python.is_file():
            raise ConversionError("No PDF text extraction runtime is available")
        with tempfile.TemporaryDirectory(prefix="videoword-pdf-text-") as temporary:
            output = Path(temporary) / "pages.json"
            process = subprocess.run(
                [str(probe_python), str(Path(__file__).with_name("pdf_probe.py")), "extract", str(path), str(output)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            if process.returncode != 0 or not output.is_file():
                raise ConversionError(f"PDF text extraction failed: {process.stderr.strip()[:500]}")
            payload = json.loads(output.read_text(encoding="utf-8"))
        blocks = [
            Block(
                block_id=f"page-{page['page']}",
                text=page["text"],
                heading=None,
                locator={"page_start": page["page"], "page_end": page["page"]},
            )
            for page in payload.get("pages", [])
            if page.get("text", "").strip()
        ]
        page_count = int(payload.get("page_count", len(blocks)))
        empty_pages = page_count - len(blocks)
        return _pdf_native_document(source_hash, blocks, page_count, empty_pages, "native-pdfium-fallback")
    blocks: list[Block] = []
    empty_pages = 0
    with fitz.open(path) as document:
        page_count = len(document)
        for page_number, page in enumerate(document, start=1):
            text = page.get_text("text").strip()
            if not text:
                empty_pages += 1
                continue
            blocks.append(
                Block(
                    block_id=f"page-{page_number}",
                    text=text,
                    heading=None,
                    locator={"page_start": page_number, "page_end": page_number},
                )
            )
    return _pdf_native_document(source_hash, blocks, page_count, empty_pages, "native-pymupdf-fallback")


def _pdf_native_document(
    source_hash: str,
    blocks: list[Block],
    page_count: int,
    empty_pages: int,
    parser: str,
) -> ConvertedDocument:
    empty_ratio = empty_pages / max(1, page_count)
    warnings = []
    quality = "ok"
    if empty_ratio > 0.2:
        quality = "warning"
        warnings.append(f"{empty_pages}/{page_count} pages have no extractable text; OCR may be required")
    if not blocks:
        quality = "warning"
        warnings.append("PDF contains no extractable text")
    return ConvertedDocument(source_hash, parser, CONVERTER_VERSION, _render_blocks(blocks), blocks, quality, warnings)


class MinerUAdapter:
    def __init__(
        self,
        command: str,
        expected_version: str | None = None,
        display_command: str | None = None,
        config_path: Path | None = None,
        display_config_path: str | None = None,
        model_source: str = "local",
        device_mode: str = "cpu",
        backend: str = "pipeline",
        method: str = "auto",
        language: str = "ch",
        base_dir: Path | None = None,
        formula_enable: bool = True,
        table_enable: bool = True,
    ):
        self.command = command
        self.display_command = display_command or command
        self.expected_version = expected_version
        self.config_path = config_path
        self.display_config_path = display_config_path or (str(config_path) if config_path is not None else "not configured")
        self.model_source = model_source
        self.device_mode = device_mode
        self.backend = backend
        self.method = method
        self.language = language
        self.base_dir = (base_dir or Path.cwd()).resolve()
        self.formula_enable = formula_enable
        self.table_enable = table_enable
        self._installed_version: str | None = None
        self._version_checked = False

    @property
    def available(self) -> bool:
        return Path(self.command).is_file() or shutil.which(self.command) is not None

    def _environment(self) -> dict[str, str]:
        environment = os.environ.copy()
        if self.config_path is not None:
            environment["MINERU_TOOLS_CONFIG_JSON"] = str(self.config_path)
        environment["MINERU_MODEL_SOURCE"] = self.model_source
        environment["MINERU_DEVICE_MODE"] = self.device_mode
        environment["MINERU_FORMULA_ENABLE"] = "true" if self.formula_enable else "false"
        environment["MINERU_TABLE_ENABLE"] = "true" if self.table_enable else "false"
        return environment

    def version(self) -> str | None:
        if self._version_checked:
            return self._installed_version
        self._version_checked = True
        if not self.available:
            return None
        process = subprocess.run(
            [self.command, "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=self._environment(),
            cwd=self.base_dir,
            check=False,
        )
        if process.returncode != 0:
            return None
        output = f"{process.stdout}\n{process.stderr}".strip()
        match = re.search(r"\d+(?:\.\d+){1,3}(?:[-+][\w.-]+)?", output)
        self._installed_version = match.group(0) if match else output or None
        return self._installed_version

    @property
    def ready(self) -> bool:
        if not self.available or not self.expected_version:
            return False
        if self.version() != self.expected_version:
            return False
        return self._pipeline_models_ready()

    def _pipeline_models_ready(self) -> bool:
        if self.config_path is None or not self.config_path.is_file():
            return False
        try:
            config = json.loads(self.config_path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError):
            return False
        models = config.get("models-dir")
        if not isinstance(models, dict):
            return False
        pipeline = models.get("pipeline")
        if not isinstance(pipeline, str) or not pipeline.strip():
            return False
        pipeline_path = Path(pipeline)
        if not pipeline_path.is_absolute():
            pipeline_path = self.base_dir / pipeline_path
        return pipeline_path.is_dir()

    def unavailable_reason(self) -> str:
        if not self.available:
            return f"MinerU command is unavailable: {self.display_command}"
        installed = self.version()
        if not self.expected_version:
            return f"MinerU is installed ({installed or 'unknown version'}) but config does not pin mineru_expected_version"
        if installed != self.expected_version:
            return f"MinerU version mismatch: installed={installed or 'unknown'}, expected={self.expected_version}"
        if not self._pipeline_models_ready():
            return f"MinerU {installed} is installed but pipeline models are not configured in {self.display_config_path}"
        return f"MinerU is not ready: {self.display_command}"

    def convert(
        self,
        path: Path,
        source_hash: str,
        assets_dir: Path | None = None,
        raw_metadata_dir: Path | None = None,
    ) -> ConvertedDocument:
        if not self.ready:
            raise ConversionError(self.unavailable_reason())
        with tempfile.TemporaryDirectory(prefix="videoword-mineru-") as temporary:
            output = Path(temporary) / "output"
            output.mkdir()
            process = subprocess.run(
                [
                    self.command,
                    "-p",
                    str(path),
                    "-o",
                    str(output),
                    "-b",
                    self.backend,
                    "-m",
                    self.method,
                    "-l",
                    self.language,
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.STDOUT,
                env=self._environment(),
                cwd=self.base_dir,
                check=False,
            )
            if process.returncode != 0:
                raise ConversionError(
                    f"MinerU failed ({process.returncode}); rerun the shared MinerU command manually for its diagnostics"
                )
            return converted_from_mineru_output(
                output,
                source_hash,
                parser="mineru",
                parser_version=self.expected_version or "unpinned",
                assets_dir=assets_dir,
                raw_metadata_dir=raw_metadata_dir,
            )


def converted_from_mineru_output(
    output: Path,
    source_hash: str,
    *,
    parser: str,
    parser_version: str,
    assets_dir: Path | None = None,
    raw_metadata_dir: Path | None = None,
) -> ConvertedDocument:
    markdown_files = sorted(output.rglob("*.md"), key=lambda candidate: candidate.stat().st_size, reverse=True)
    if not markdown_files:
        raise ConversionError("MinerU produced no Markdown file")
    selected_markdown = markdown_files[0]
    markdown = selected_markdown.read_text(encoding="utf-8", errors="replace")
    blocks = _paragraph_blocks(markdown, prefix=f"{parser}-")
    content_lists = [
        candidate
        for candidate in output.rglob("*_content_list.json")
        if not candidate.name.endswith("_content_list_v2.json")
    ]
    if content_lists:
        _add_mineru_page_locators(blocks, sorted(content_lists)[0])
    artifacts: dict[str, list[str]] = {"assets": [], "json": []}
    if assets_dir is not None:
        if assets_dir.exists():
            shutil.rmtree(assets_dir)
        for artifact in sorted(output.rglob("*")):
            if not artifact.is_file() or artifact == selected_markdown or artifact.suffix.lower() == ".json":
                continue
            relative = artifact.relative_to(output)
            destination = assets_dir / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(artifact, destination)
            artifacts["assets"].append(relative.as_posix())
    if raw_metadata_dir is not None:
        if raw_metadata_dir.exists():
            shutil.rmtree(raw_metadata_dir)
        for metadata_file in sorted(output.rglob("*.json")):
            relative = metadata_file.relative_to(output)
            destination = raw_metadata_dir / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(metadata_file, destination)
            artifacts["json"].append(relative.as_posix())
    quality = "ok" if blocks else "warning"
    warnings = [] if blocks else ["MinerU output contains no extractable text"]
    return ConvertedDocument(
        source_hash,
        parser,
        parser_version,
        _render_blocks(blocks),
        blocks,
        quality,
        warnings,
        artifacts,
    )


def convert_native(
    path: Path,
    source_hash: str,
    allow_pdf_fallback: bool = False,
    pdf_probe_python: Path | None = None,
) -> ConvertedDocument:
    extension = path.suffix.lower()
    if extension in {".md", ".markdown", ".txt"}:
        return convert_markdown_or_text(path, source_hash)
    if extension == ".csv":
        return convert_csv(path, source_hash)
    if extension == ".xlsx":
        return convert_xlsx(path, source_hash)
    if extension == ".docx":
        return convert_docx(path, source_hash)
    if extension == ".pdf" and allow_pdf_fallback:
        return convert_pdf_native(path, source_hash, probe_python=pdf_probe_python)
    raise ConversionError(f"No approved native converter for {extension}")


def write_converted(document: ConvertedDocument, markdown_path: Path, metadata_path: Path, source_relative: str) -> None:
    markdown_path.parent.mkdir(parents=True, exist_ok=True)
    metadata_path.parent.mkdir(parents=True, exist_ok=True)
    markdown_path.write_text(document.markdown, encoding="utf-8")
    metadata = document.metadata()
    metadata["source_path"] = source_relative
    metadata_path.write_text(json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
