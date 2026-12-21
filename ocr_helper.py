#!/usr/bin/env python3
"""
跨平台 PDF 封面/首页文字识别（OCR）工具
用途：识别纯扫描版 PDF、全拼音或纯编号文件（如 13513982.pdf）的真实中文书名。

引擎优先级：
  1. PDF 内嵌元数据 / 文本层（最快，全平台零依赖，优先尝试 PyMuPDF / pypdf）
  2. macOS 系统原生 Vision 框架（免费、离线、中文识别极准，仅需 macOS 自带 swift）
  3. RapidOCR（跨平台，Windows / Linux 用户可选执行：pip install rapidocr_onnxruntime pymupdf）
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

_NOISE_PATTERNS = (
    r"图书在版编目", r"ISBN", r"CIP", r"http[s]?://", r"www\.", r"版权所有",
    r"扫描", r"下载", r"公众号", r"定价[:：]?", r"印次", r"开本", r"字数",
    r"责任编辑", r"封面设计", r"装帧设计", r"^\d+$", r"^第[0-9一二三四五六七八九十]+页$",
)
_NOISE_RE = re.compile("|".join(_NOISE_PATTERNS), re.IGNORECASE)


def _extract_embedded_text(pdf_path: Path, max_pages: int = 3) -> tuple[str, list[str]]:
    meta_title = ""
    lines: list[str] = []
    try:
        import fitz  # PyMuPDF
        doc = fitz.open(str(pdf_path))
        meta_title = (doc.metadata or {}).get("title") or ""
        for i in range(min(max_pages, len(doc))):
            txt = doc[i].get_text("text") or ""
            lines.extend(line.strip() for line in txt.splitlines() if line.strip())
        doc.close()
        return meta_title.strip(), lines[:60]
    except Exception:
        pass
    try:
        import pypdf
        reader = pypdf.PdfReader(str(pdf_path))
        meta_title = ((reader.metadata or {}).get("/Title") or "") if reader.metadata else ""
        for i in range(min(max_pages, len(reader.pages))):
            txt = reader.pages[i].extract_text() or ""
            lines.extend(line.strip() for line in txt.splitlines() if line.strip())
        return str(meta_title).strip(), lines[:60]
    except Exception:
        return "", []


def _ocr_macos_vision(pdf_path: Path, max_pages: int = 3) -> list[str]:
    if sys.platform != "darwin":
        return []
    swift_code = r"""
import Foundation
import PDFKit
import Vision
import AppKit

let args = CommandLine.arguments
guard args.count >= 3,
      let maxPages = Int(args[2]),
      let doc = PDFDocument(url: URL(fileURLWithPath: args[1])) else {
    exit(1)
}
let count = min(maxPages, doc.pageCount)
var allLines: [String] = []
for i in 0..<count {
    guard let page = doc.page(at: i) else { continue }
    let img = page.thumbnail(of: NSSize(width: 1200, height: 1600), for: .mediaBox)
    guard let cgImg = img.cgImage(forProposedRect: nil, context: nil, hints: nil) else { continue }
    let req = VNRecognizeTextRequest()
    req.recognitionLanguages = ["zh-Hans", "zh-Hant", "en-US"]
    req.recognitionLevel = .accurate
    let handler = VNImageRequestHandler(cgImage: cgImg, options: [:])
    try? handler.perform([req])
    let lines = (req.results ?? []).compactMap { $0.topCandidates(1).first?.string }
    allLines.append(contentsOf: lines)
}
for line in allLines {
    print(line)
}
"""
    with tempfile.NamedTemporaryFile("w", suffix=".swift", delete=False, encoding="utf-8") as tmp:
        tmp.write(swift_code)
        swift_path = Path(tmp.name)
    try:
        res = subprocess.run(
            ["swift", str(swift_path), str(pdf_path), str(max_pages)],
            capture_output=True, text=True, timeout=60,
        )
        if res.returncode == 0 and res.stdout.strip():
            return [line.strip() for line in res.stdout.splitlines() if line.strip()]
    except Exception:
        pass
    finally:
        swift_path.unlink(missing_ok=True)
    return []


def _ocr_rapidocr(pdf_path: Path, max_pages: int = 3) -> list[str]:
    try:
        import fitz
        from rapidocr_onnxruntime import RapidOCR
    except Exception:
        return []
    ocr = RapidOCR()
    doc = fitz.open(str(pdf_path))
    lines: list[str] = []
    try:
        for i in range(min(max_pages, len(doc))):
            pix = doc[i].get_pixmap(dpi=150)
            result, _ = ocr(pix.tobytes("png"))
            if result:
                lines.extend(str(item[1]).strip() for item in result if item and len(item) >= 2 and str(item[1]).strip())
    finally:
        doc.close()
    return lines


def _suggest_title(meta_title: str, lines: list[str]) -> str:
    if meta_title and any("\u4e00" <= ch <= "\u9fff" for ch in meta_title) and not re.fullmatch(r"[\d\s_-]+", meta_title):
        cleaned = re.sub(r'[<>:"/\\|?*]+', " ", meta_title).strip()
        if 2 <= len(cleaned) <= 80:
            return cleaned
    candidates = []
    for line in lines:
        s = line.strip()
        if len(s) < 2 or len(s) > 48:
            continue
        if _NOISE_RE.search(s):
            continue
        if any("\u4e00" <= ch <= "\u9fff" for ch in s):
            candidates.append(s)
    if not candidates:
        return ""
    title = re.sub(r'[<>:"/\\|?*]+', " ", candidates[0]).strip(" _-·•.")
    return title


def extract_pdf_title_hint(pdf_path: Path, max_pages: int = 3) -> dict:
    path = Path(pdf_path)
    if not path.is_file() or path.suffix.lower() != ".pdf":
        return {"ok": False, "message": "仅支持 PDF 文件封面识别"}

    engine = "embedded"
    meta_title, lines = _extract_embedded_text(path, max_pages=max_pages)
    cjk_len = sum(1 for ln in lines for ch in ln if "\u4e00" <= ch <= "\u9fff")

    if cjk_len < 6:
        vision_lines = _ocr_macos_vision(path, max_pages=max_pages)
        if vision_lines:
            lines = vision_lines
            engine = "macos_vision"
        else:
            rapid_lines = _ocr_rapidocr(path, max_pages=max_pages)
            if rapid_lines:
                lines = rapid_lines
                engine = "rapidocr"

    suggestion = _suggest_title(meta_title, lines)
    if not suggestion and not lines:
        hint = "（Windows / Linux 用户可执行 pip install rapidocr_onnxruntime pymupdf 开启扫描版 OCR）" if sys.platform != "darwin" else ""
        return {
            "ok": False,
            "engine": "none",
            "message": f"未能提取到有效文字。{hint}",
            "lines": [],
            "suggested_title": "",
        }
    return {
        "ok": True,
        "engine": engine,
        "meta_title": meta_title,
        "suggested_title": suggestion,
        "lines": lines[:20],
        "message": f"已通过 {engine} 识别到前 {max_pages} 页文字",
    }


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("用法: python3 ocr_helper.py <PDF路径> [页数]", file=sys.stderr)
        sys.exit(1)
    pages = int(sys.argv[2]) if len(sys.argv) >= 3 else 3
    print(json.dumps(extract_pdf_title_hint(Path(sys.argv[1]), pages), ensure_ascii=False, indent=2))
