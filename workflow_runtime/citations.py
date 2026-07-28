from __future__ import annotations

import json
import re
import shutil
import subprocess
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from xml.etree import ElementTree


def _safe_title(value: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", value).strip(" .")
    return cleaned[:120] or "workflow-output"


def _marker(status: str) -> str:
    if status == "unsupported":
        return "【待确定】"
    if status == "conflict":
        return "【冲突】"
    return ""


def _excerpt(text: str) -> str:
    normalized = re.sub(r"\s+", " ", text).strip()
    return normalized[:400]


def _escape_table(value: Any) -> str:
    return str(value).replace("|", "\\|").replace("\n", "<br>")


def _ensure_docx_page_geometry(path: Path) -> None:
    namespace = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    ElementTree.register_namespace("w", namespace)
    with zipfile.ZipFile(path, "r") as source:
        entries = {item.filename: source.read(item.filename) for item in source.infolist()}
    document_name = "word/document.xml"
    root = ElementTree.fromstring(entries[document_name])
    body = root.find(f"{{{namespace}}}body")
    if body is None:
        return
    section = body.find(f"{{{namespace}}}sectPr")
    if section is None:
        section = ElementTree.SubElement(body, f"{{{namespace}}}sectPr")
    page_size = section.find(f"{{{namespace}}}pgSz")
    if page_size is None:
        page_size = ElementTree.SubElement(section, f"{{{namespace}}}pgSz")
    page_size.set(f"{{{namespace}}}w", "12240")
    page_size.set(f"{{{namespace}}}h", "15840")
    margins = section.find(f"{{{namespace}}}pgMar")
    if margins is None:
        margins = ElementTree.SubElement(section, f"{{{namespace}}}pgMar")
    for key, value in {
        "top": "1440",
        "right": "1440",
        "bottom": "1440",
        "left": "1440",
        "header": "720",
        "footer": "720",
        "gutter": "0",
    }.items():
        margins.set(f"{{{namespace}}}{key}", value)
    entries[document_name] = ElementTree.tostring(root, encoding="utf-8", xml_declaration=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED) as target:
        for name, data in entries.items():
            target.writestr(name, data)
    temporary.replace(path)


def render_outputs(spec: dict[str, Any], output_dir: Path) -> dict[str, Any]:
    title = _safe_title(str(spec.get("title", "workflow-output")))
    policy = spec.get("unsupported_policy", "mark")
    if policy not in {"mark", "delete"}:
        raise ValueError("unsupported_policy must be mark or delete")
    evidence_by_id = {item["id"]: item for item in spec.get("evidence", [])}
    used_evidence: list[str] = []
    clean_parts: list[str] = [f"# {spec.get('title', title)}"]
    cited_parts: list[str] = [f"# {spec.get('title', title)}"]
    validation: list[str] = [f"# {spec.get('title', title)} - validation", ""]
    validation.extend(["| Claim | Status | Note |", "|---|---|---|"])

    for section in spec.get("sections", []):
        heading = str(section.get("heading", "")).strip()
        if heading:
            clean_parts.append(f"\n## {heading}")
            cited_parts.append(f"\n## {heading}")
        clean_sentences: list[str] = []
        cited_sentences: list[str] = []
        for sentence in section.get("sentences", []):
            text = str(sentence.get("text", "")).strip()
            status = sentence.get("status", "supported")
            factual = bool(sentence.get("factual", True))
            include = bool(sentence.get("include", True))
            requested_evidence_ids = [item for item in sentence.get("evidence_ids", []) if item in evidence_by_id]
            evidence_ids = [
                evidence_id
                for evidence_id in requested_evidence_ids
                if (
                    int(evidence_by_id[evidence_id].get("trust_level", 0)) > 0
                    and (
                        "/zhishi/" in f"/{str(evidence_by_id[evidence_id].get('source_path', '')).replace('\\', '/')}"
                        or "/corrections/zhishi/"
                        in f"/{str(evidence_by_id[evidence_id].get('source_path', '')).replace('\\', '/')}"
                    )
                )
            ]
            automatic_note = ""
            if factual and status == "supported" and not evidence_ids:
                status = "unsupported"
                automatic_note = "No eligible zhishi evidence; geng and trust-level-0 sources cannot support facts"
            if factual and status == "conflict" and len(evidence_ids) < 2:
                status = "unsupported"
                automatic_note = "Conflict requires at least two eligible zhishi evidence records"
            if status == "unsupported" and policy == "delete":
                include = False
            if status == "conflict" and not sentence.get("unique_winner", True):
                include = False
            note = "; ".join(part for part in (str(sentence.get("note", "")), automatic_note) if part)
            validation.append(f"| {_escape_table(text[:100])} | {status} | {_escape_table(note)} |")
            if not include or not text:
                continue
            marked = f"{text}{_marker(status)}"
            clean_sentences.append(marked)
            footnotes = []
            for evidence_id in evidence_ids:
                if evidence_id not in used_evidence:
                    used_evidence.append(evidence_id)
                footnotes.append(f"[^{evidence_id}]")
            cited_sentences.append(f"{marked}{''.join(footnotes)}")
        if clean_sentences:
            clean_parts.append("".join(clean_sentences))
            cited_parts.append("".join(cited_sentences))

    cited_parts.extend(["\n## Evidence", "", "| ID | Source | Location | Trust | Parser quality | Minimal excerpt |", "|---|---|---|---:|---|---|"])
    citation_records = []
    footnote_definitions: list[str] = []
    for evidence_id in used_evidence:
        evidence = evidence_by_id[evidence_id]
        locator = evidence.get("locator", evidence.get("locators", {}))
        excerpt = _excerpt(str(evidence.get("excerpt", evidence.get("text", ""))))
        cited_parts.append(
            "| {id} | {source} | {locator} | {trust} | {quality} | {excerpt} |".format(
                id=_escape_table(evidence_id),
                source=_escape_table(evidence.get("source_path", "")),
                locator=_escape_table(json.dumps(locator, ensure_ascii=False, separators=(",", ":"))),
                trust=_escape_table(evidence.get("trust_level", "")),
                quality=_escape_table(evidence.get("parser_quality", "")),
                excerpt=_escape_table(excerpt),
            )
        )
        footnote_definitions.append(
            f"[^{evidence_id}]: {evidence.get('source_path', '')}; "
            f"{json.dumps(locator, ensure_ascii=False)}; {excerpt}"
        )
        citation_records.append({**evidence, "id": evidence_id, "excerpt": excerpt})
    if footnote_definitions:
        cited_parts.extend(["", *footnote_definitions])

    final_dir = output_dir / "fin"
    final_dir.mkdir(parents=True, exist_ok=True)
    clean_md = final_dir / f"{title}_clean.md"
    clean_txt = final_dir / f"{title}_clean.txt"
    cited_md = final_dir / f"{title}_cited.md"
    citations_json = final_dir / f"{title}_citations.json"
    validation_md = final_dir / f"{title}_validation.md"
    clean_text = "\n\n".join(clean_parts).strip() + "\n"
    cited_text = "\n\n".join(cited_parts).strip() + "\n"
    clean_md.write_text(clean_text, encoding="utf-8")
    clean_txt.write_text(re.sub(r"^#{1,6}\s+", "", clean_text, flags=re.MULTILINE), encoding="utf-8")
    cited_md.write_text(cited_text, encoding="utf-8")
    validation_md.write_text("\n".join(validation) + "\n", encoding="utf-8")
    citations_json.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "title": spec.get("title", title),
                "citations": citation_records,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    outputs = [clean_md, clean_txt, cited_md, citations_json, validation_md]
    warnings: list[str] = []
    pandoc = shutil.which("pandoc")
    if pandoc:
        clean_docx = final_dir / f"{title}_clean.docx"
        cited_docx = final_dir / f"{title}_cited.docx"
        for source, target in ((clean_md, clean_docx), (cited_md, cited_docx)):
            process = subprocess.run([pandoc, str(source), "-o", str(target)], capture_output=True, text=True, check=False)
            if process.returncode == 0:
                _ensure_docx_page_geometry(target)
                outputs.append(target)
            else:
                warnings.append(f"DOCX conversion failed for {source.name}: {process.stderr[-500:]}")
    else:
        warnings.append("Pandoc is unavailable; DOCX files were not produced. Cited DOCX was not silently downgraded to endnotes.")
    return {"outputs": [str(path) for path in outputs], "warnings": warnings, "citation_count": len(citation_records)}
