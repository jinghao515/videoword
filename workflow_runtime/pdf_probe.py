from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

import pypdfium2 as pdfium


def page_text(document: pdfium.PdfDocument, index: int) -> str:
    page = document[index]
    text_page = page.get_textpage()
    try:
        return text_page.get_text_range() or ""
    finally:
        text_page.close()
        page.close()


def probe(path: Path, sample_pages: int, minimum_chars: int, minimum_ratio: float) -> dict:
    document = pdfium.PdfDocument(str(path))
    try:
        page_count = len(document)
        count = min(max(1, sample_pages), page_count) if page_count else 0
        indexes = (
            [0]
            if count == 1
            else sorted({round(index * (page_count - 1) / (count - 1)) for index in range(count)})
            if count
            else []
        )
        lengths = [len(re.sub(r"\s+", "", page_text(document, index))) for index in indexes]
        usable = sum(length >= minimum_chars for length in lengths)
        ratio = usable / max(1, len(indexes))
        return {
            "has_text_layer": bool(indexes) and ratio >= minimum_ratio,
            "page_count": page_count,
            "sampled_pages": len(indexes),
            "usable_pages": usable,
            "usable_ratio": round(ratio, 3),
            "minimum_chars": minimum_chars,
        }
    finally:
        document.close()


def extract(path: Path, output: Path) -> dict:
    document = pdfium.PdfDocument(str(path))
    try:
        pages = [{"page": index + 1, "text": page_text(document, index).strip()} for index in range(len(document))]
    finally:
        document.close()
    payload = {"page_count": len(pages), "pages": pages}
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return {"page_count": len(pages), "output": str(output)}


def info(path: Path) -> dict:
    document = pdfium.PdfDocument(str(path))
    try:
        return {"page_count": len(document), "size_bytes": path.stat().st_size}
    finally:
        document.close()


def split_pdf(path: Path, output: Path, max_pages: int, max_bytes: int) -> dict:
    from pypdf import PdfReader, PdfWriter

    reader = PdfReader(str(path))
    output.mkdir(parents=True, exist_ok=True)
    parts: list[dict] = []

    def write_range(start: int, end: int) -> None:
        writer = PdfWriter()
        for page_index in range(start, end):
            writer.add_page(reader.pages[page_index])
        destination = output / f"pages-{start + 1:06d}-{end:06d}.pdf"
        with destination.open("wb") as handle:
            writer.write(handle)
        size = destination.stat().st_size
        if size > max_bytes and end - start > 1:
            destination.unlink()
            middle = start + (end - start) // 2
            write_range(start, middle)
            write_range(middle, end)
            return
        if size > max_bytes:
            destination.unlink()
            raise RuntimeError(
                f"PDF page {start + 1} is larger than the API file limit ({size} > {max_bytes} bytes)"
            )
        parts.append(
            {
                "path": str(destination),
                "page_start": start + 1,
                "page_end": end,
                "page_count": end - start,
                "size_bytes": size,
            }
        )

    for start in range(0, len(reader.pages), max_pages):
        write_range(start, min(len(reader.pages), start + max_pages))
    parts.sort(key=lambda item: item["page_start"])
    return {"page_count": len(reader.pages), "parts": parts}


def main() -> None:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)
    check = subparsers.add_parser("probe")
    check.add_argument("path", type=Path)
    check.add_argument("--sample-pages", type=int, default=8)
    check.add_argument("--minimum-chars", type=int, default=80)
    check.add_argument("--minimum-ratio", type=float, default=0.6)
    read = subparsers.add_parser("extract")
    read.add_argument("path", type=Path)
    read.add_argument("output", type=Path)
    inspect = subparsers.add_parser("info")
    inspect.add_argument("path", type=Path)
    split = subparsers.add_parser("split")
    split.add_argument("path", type=Path)
    split.add_argument("output", type=Path)
    split.add_argument("--max-pages", type=int, required=True)
    split.add_argument("--max-bytes", type=int, required=True)
    args = parser.parse_args()
    if args.command == "probe":
        result = probe(args.path, args.sample_pages, args.minimum_chars, args.minimum_ratio)
    elif args.command == "extract":
        result = extract(args.path, args.output)
    elif args.command == "info":
        result = info(args.path)
    else:
        result = split_pdf(args.path, args.output, args.max_pages, args.max_bytes)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
