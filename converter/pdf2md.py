#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
pdf2md.py - 高保真学术专著 PDF 转 Markdown 解析引擎
基于 PyMuPDF (fitz) 版面块分析，具备：
  - 自动识别并剥离顶底页眉（Running Header）与孤立页码
  - 跨页断句智能缝合与连字符（hyphenation）去断裂
  - 自动读取 PDF 内嵌 TOC 目录并注入 Markdown 章节标题
  - 导出纯净、高保真 Markdown
"""

import sys
import os
import re
from pathlib import Path

def convert_pdf_to_md(pdf_path: str, output_path: str = None) -> str:
    import fitz

    pdf_file = Path(pdf_path).resolve()
    if not pdf_file.exists():
        raise FileNotFoundError(f"找不到 PDF 文件: {pdf_file}")

    if not output_path:
        # 去除网盘后缀
        clean_stem = re.sub(r'\(z-library.*?\)|\[.*?\]|【.*?】', '', pdf_file.stem, flags=re.I).strip()
        output_file = pdf_file.parent / f"{clean_stem}.md"
    else:
        output_file = Path(output_path).resolve()

    output_file.parent.mkdir(parents=True, exist_ok=True)

    doc = fitz.open(pdf_file)
    toc = doc.get_toc() # [[lvl, title, page_num], ...]
    toc_page_map = {}
    for lvl, title, page_num in toc:
        if page_num > 0:
            toc_page_map.setdefault(page_num, []).append((lvl, title))

    all_paragraphs = []
    clean_title = re.sub(r'\(z-library.*?\)|\[.*?\]|【.*?】', '', pdf_file.stem, flags=re.I).strip()
    all_paragraphs.append(f"# {clean_title}\n\n---\n")

    prev_trailing_text = ""

    for page_idx in range(doc.page_count):
        page_num = page_idx + 1
        page = doc[page_idx]

        # 插入 TOC 章节标题
        if page_num in toc_page_map:
            for lvl, title in toc_page_map[page_num]:
                if title in ['Title Page', 'Copyright Page', 'Dedication Page']:
                    continue
                if prev_trailing_text:
                    all_paragraphs.append(prev_trailing_text)
                    prev_trailing_text = ""
                md_level = "#" * min(lvl + 1, 4)
                all_paragraphs.append(f"\n{md_level} {title}\n")

        blocks = page.get_text("blocks")
        content_blocks = []
        for b in blocks:
            if b[6] != 0:
                continue
            text = b[4].strip()
            if not text:
                continue
            y0, y1 = b[1], b[3]
            # 过滤页眉 (y1 <= 48) 与极端底部的孤立页码
            if y1 <= 48:
                continue
            if y0 >= 630 and text.isdigit():
                continue
            content_blocks.append(b)

        for i, b in enumerate(content_blocks):
            block_text = b[4].strip()
            if not block_text:
                continue

            lines = [ln.strip() for ln in block_text.splitlines() if ln.strip()]
            merged_block = ""
            for ln in lines:
                if not merged_block:
                    merged_block = ln
                else:
                    if merged_block.endswith("-") and len(merged_block) >= 2 and merged_block[-2].isalpha() and ln[0].isalpha():
                        merged_block = merged_block[:-1] + ln
                    else:
                        # 检查中文连贯
                        last_c, first_c = merged_block[-1], ln[0]
                        if ord(last_c) > 127 and ord(first_c) > 127:
                            merged_block += ln
                        else:
                            merged_block += " " + ln

            if prev_trailing_text:
                if prev_trailing_text.endswith("-") and len(prev_trailing_text) >= 2 and prev_trailing_text[-2].isalpha() and merged_block[0].isalpha():
                    merged_block = prev_trailing_text[:-1] + merged_block
                    prev_trailing_text = ""
                elif not re.search(r'[.?!:;"’\'”]\s*$', prev_trailing_text) and (merged_block[0].islower() or (ord(merged_block[0]) > 127)):
                    merged_block = prev_trailing_text + " " + merged_block
                    prev_trailing_text = ""
                else:
                    all_paragraphs.append(prev_trailing_text)
                    prev_trailing_text = ""

            is_last_block = (i == len(content_blocks) - 1)
            if is_last_block and (merged_block.endswith("-") or (not re.search(r'[.?!:;"’\'”]\s*$', merged_block) and len(merged_block) > 50)):
                prev_trailing_text = merged_block
            else:
                all_paragraphs.append(merged_block)

    if prev_trailing_text:
        all_paragraphs.append(prev_trailing_text)

    full_markdown = "\n\n".join(all_paragraphs)
    full_markdown = re.sub(r'\n{3,}', '\n\n', full_markdown).strip() + "\n"

    output_file.write_text(full_markdown, encoding='utf-8')
    print(f"[✓] PDF 转换完成: {output_file} (总计 {len(full_markdown):,} 字符)")
    return str(output_file)

if __name__ == '__main__':
    if len(sys.argv) < 2:
        print("用法: python3 pdf2md.py <PDF文件> [-o 输出.md]")
        sys.exit(1)
    in_pdf = sys.argv[1]
    out_md = sys.argv[3] if len(sys.argv) >= 4 and sys.argv[2] == "-o" else None
    convert_pdf_to_md(in_pdf, out_md)
