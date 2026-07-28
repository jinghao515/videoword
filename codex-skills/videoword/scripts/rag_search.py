"""Small local RAG retriever for zhishi and geng project folders.

It deliberately keeps retrieval local and transparent: every result contains a
source path, score, and excerpt. It supports TXT/MD, PDF (PyMuPDF), and DOCX
without requiring a remote vector database.
"""

from __future__ import annotations

import argparse
import json
import re
import zipfile
from pathlib import Path
from xml.etree import ElementTree

from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity


SUPPORTED = {".txt", ".md", ".markdown", ".pdf", ".docx"}


def read_text(path: Path) -> str:
    if path.suffix.lower() in {".txt", ".md", ".markdown"}:
        for encoding in ("utf-8", "utf-8-sig", "gb18030"):
            try:
                return path.read_text(encoding=encoding)
            except UnicodeDecodeError:
                continue
        return path.read_text(errors="replace")
    if path.suffix.lower() == ".pdf":
        import fitz

        with fitz.open(path) as document:
            return "\n".join(page.get_text() for page in document)
    if path.suffix.lower() == ".docx":
        with zipfile.ZipFile(path) as archive:
            xml = archive.read("word/document.xml")
        root = ElementTree.fromstring(xml)
        ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
        paragraphs = []
        for paragraph in root.findall(".//w:p", ns):
            paragraphs.append("".join(node.text or "" for node in paragraph.findall(".//w:t", ns)))
        return "\n".join(paragraphs)
    return ""


def chunks(text: str, size: int = 900, overlap: int = 120) -> list[str]:
    normalized = re.sub(r"\r\n?", "\n", text).strip()
    if not normalized:
        return []
    paragraphs = [part.strip() for part in re.split(r"\n\s*\n", normalized) if part.strip()]
    result: list[str] = []
    current = ""
    for paragraph in paragraphs:
        if len(current) + len(paragraph) + 1 <= size:
            current = f"{current}\n{paragraph}".strip()
            continue
        if current:
            result.append(current)
        tail = current[-overlap:] if current else ""
        current = f"{tail}\n{paragraph}".strip()
        while len(current) > size:
            result.append(current[:size])
            current = current[size - overlap :]
    if current:
        result.append(current)
    return result


def collect(scope_dir: Path) -> list[dict[str, str]]:
    records: list[dict[str, str]] = []
    for path in sorted(scope_dir.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in SUPPORTED:
            continue
        text = read_text(path)
        for index, excerpt in enumerate(chunks(text)):
            records.append({"source": path.name, "path": str(path), "chunk": str(index), "text": excerpt})
    return records


def search(scope_dir: Path, query: str, top_k: int) -> list[dict[str, object]]:
    records = collect(scope_dir)
    if not records or not query.strip():
        return []
    documents = [record["text"] for record in records]
    vectorizer = TfidfVectorizer(analyzer="char", ngram_range=(2, 5), min_df=1, sublinear_tf=True)
    matrix = vectorizer.fit_transform(documents + [query])
    scores = cosine_similarity(matrix[-1], matrix[:-1]).ravel()
    ranked = sorted(enumerate(scores), key=lambda pair: float(pair[1]), reverse=True)
    results = []
    for index, score in ranked[:top_k]:
        if score <= 0:
            continue
        result = dict(records[index])
        result["score"] = round(float(score), 6)
        results.append(result)
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description="Search one local workflow knowledge folder")
    parser.add_argument("--project-dir", type=Path, required=True)
    parser.add_argument("--scope", choices=("zhishi", "geng"), required=True)
    parser.add_argument("--query", required=True)
    parser.add_argument("--top-k", type=int, default=8)
    args = parser.parse_args()
    scope_dir = args.project_dir / args.scope
    payload = {
        "scope": args.scope,
        "query": args.query,
        "file_count": len({item["path"] for item in collect(scope_dir)}),
        "results": search(scope_dir, args.query, max(1, args.top_k)),
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
