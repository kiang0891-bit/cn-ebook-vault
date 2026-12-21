#!/usr/bin/env python3
"""
convert.py - 电子书一键统一快转 Markdown 入口
支持: EPUB, PDF, TXT, HTML, MOBI, PRC, AZW
"""

import sys
import os
import subprocess
import argparse
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent

def clean_filename(raw_name: str) -> str:
    """去除常见下载网盘、Z-Library 等冗余后缀标签"""
    name = raw_name
    # 移除常见的 Z-Lib 标签
    name = re.sub(r'\(z-library.*?\)', '', name, flags=re.I)
    name = re.sub(r'\(1lib.*?\)', '', name, flags=re.I)
    name = re.sub(r'\(z-lib.*?\)', '', name, flags=re.I)
    name = re.sub(r'\[.*?z-lib.*?\]', '', name, flags=re.I)
    name = re.sub(r'【.*?】', '', name)
    # 清理多余空格
    name = re.sub(r'\s+', ' ', name).strip()
    return name

import re

def process_file(input_path: str, output_path: str = None) -> str:
    input_file = Path(input_path).resolve()
    if not input_file.exists():
        raise FileNotFoundError(f"找不到输入文件: {input_file}")

    ext = input_file.suffix.lower()

    if not output_path:
        cleaned_stem = clean_filename(input_file.stem)
        output_path = input_file.parent / f"{cleaned_stem}.md"
    else:
        output_path = Path(output_path).resolve()

    output_path.parent.mkdir(parents=True, exist_ok=True)

    if ext == '.epub':
        cmd = [sys.executable, str(SCRIPT_DIR / "ebook2md.py"), str(input_file), "-o", str(output_path)]
        subprocess.run(cmd, check=True)
    elif ext == '.pdf':
        try:
            cmd = [sys.executable, str(SCRIPT_DIR / "pdf2md.py"), str(input_file), "-o", str(output_path)]
            subprocess.run(cmd, check=True)
        except Exception:
            # 降级到 Swift / PDFKit
            temp_txt = output_path.with_suffix('.tmp.txt')
            swift_script = SCRIPT_DIR / "pdf2md.swift"
            cmd = ["swift", str(swift_script), str(input_file), str(temp_txt)]
            subprocess.run(cmd, check=True)

            from ebook2md import clean_paragraph_breaks
            with open(temp_txt, 'r', encoding='utf-8', errors='ignore') as f:
                raw_text = f.read()

            cleaned = clean_paragraph_breaks(raw_text)
            with open(output_path, 'w', encoding='utf-8') as f:
                f.write(f"# {clean_filename(input_file.stem)}\n\n---\n\n" + cleaned)

            if temp_txt.exists():
                temp_txt.unlink()
    elif ext in ('.txt', '.html', '.xhtml', '.htm'):
        cmd = [sys.executable, str(SCRIPT_DIR / "ebook2md.py"), str(input_file), "-o", str(output_path)]
        subprocess.run(cmd, check=True)
    elif ext in ('.mobi', '.prc', '.azw'):
        cmd = [sys.executable, str(SCRIPT_DIR / "mobi2md.py"), str(input_file), "-o", str(output_path)]
        subprocess.run(cmd, check=True)
    else:
        raise ValueError(f"暂不支持的文件格式: {ext} (支持: epub, pdf, txt, html, mobi, azw)")

    print(f"\n[✓] 转换完成！最终 Markdown 文件: {output_path}")
    return str(output_path)

if __name__ == '__main__':
    parser = argparse.ArgumentParser(description="电子书快转 Markdown 统一工具")
    parser.add_argument("input", help="输入文件路径 (EPUB/PDF/TXT/HTML)")
    parser.add_argument("-o", "--output", help="输出 Markdown 路径（可选）")
    args = parser.parse_args()

    process_file(args.input, args.output)
