#!/usr/bin/env python3
"""Extract text from any PDF in walkthrough/ into searchable chunks for OllamaBrain."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Dict, List

BASE_DIR = Path(__file__).resolve().parent.parent
WALKTHROUGH_DIR = BASE_DIR / "walkthrough"
OUT_PATH = WALKTHROUGH_DIR / "guide_chunks.json"

CHUNK_CHARS = 900
OVERLAP_CHARS = 120


def extract_pdf_text(pdf_path: Path) -> str:
    """Extract plain text from a PDF using pdftotext, pypdf, or fitz."""
    try:
        res = subprocess.run(
            ["pdftotext", "-layout", str(pdf_path), "-"],
            capture_output=True,
            text=True,
            check=True,
        )
        if res.stdout.strip():
            return res.stdout
    except (FileNotFoundError, subprocess.CalledProcessError):
        pass

    try:
        import pypdf  # type: ignore

        reader = pypdf.PdfReader(str(pdf_path))
        return "\n".join(page.extract_text() or "" for page in reader.pages)
    except Exception:
        pass

    raise RuntimeError(
        "No PDF text extractor found. Install poppler-utils (pdftotext) or pypdf."
    )


def chunk_text(text: str, source_name: str) -> List[Dict[str, str]]:
    """Split extracted guide text into compact overlapping chunks."""
    clean = re.sub(r"[ \t]+", " ", text)
    clean = re.sub(r"\n{3,}", "\n\n", clean).strip()
    chunks: List[Dict[str, str]] = []
    idx = 0
    cid = 0
    while idx < len(clean):
        end = min(len(clean), idx + CHUNK_CHARS)
        if end < len(clean):
            nl = clean.rfind("\n", idx + CHUNK_CHARS // 2, end)
            if nl > idx:
                end = nl
        snippet = clean[idx:end].strip()
        if len(snippet) >= 40:
            chunks.append({"id": f"{source_name}:{cid}", "text": snippet})
            cid += 1
        if end >= len(clean):
            break
        idx = max(idx + 1, end - OVERLAP_CHARS)
    return chunks


def main() -> int:
    pdfs = sorted(WALKTHROUGH_DIR.glob("*.pdf"))
    if not pdfs:
        print(f"No PDF files found in {WALKTHROUGH_DIR}")
        return 1

    all_chunks: List[Dict[str, str]] = []
    for pdf in pdfs:
        print(f"Extracting {pdf.name}...")
        text = extract_pdf_text(pdf)
        chunks = chunk_text(text, pdf.stem)
        print(f"  -> {len(chunks)} chunks")
        all_chunks.extend(chunks)

    OUT_PATH.write_text(json.dumps(all_chunks, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"Saved {len(all_chunks)} total chunks to {OUT_PATH}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
