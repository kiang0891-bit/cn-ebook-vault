#!/usr/bin/env python3
"""
ebook2md.py - 电子书极速转 Markdown 与断行清洗脚本 (Python 3 标准库，零第三方依赖)
用途: 将 EPUB / TXT / HTML 电子书一键转换为纯净、结构严谨的 Markdown 文档，修复断行并剥离杂质。
"""

import sys
import os
import re
import html
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path

def clean_paragraph_breaks(text: str) -> str:
    """
    智能修复中文排版中的非正常断行。
    如果一行末尾是非句末标点（不是 。！？…等），且下一行是文字，将其合并。
    """
    lines = text.split('\n')
    cleaned_lines = []
    buffer = ""

    # 句末结束标点集合
    sentence_ends = set('。！？!?…:：”"')

    for line in lines:
        stripped = line.strip()

        # 空行或特殊格式标记：刷新 buffer
        if not stripped:
            if buffer:
                cleaned_lines.append(buffer)
                buffer = ""
            cleaned_lines.append("")
            continue

        # 标题、列表、引用块、分割线不参与断句合并
        if stripped.startswith(('#', '-', '*', '>', '```', '|', '---', '===', '1.', '2.', '3.', '4.', '5.', '6.', '7.', '8.', '9.')):
            if buffer:
                cleaned_lines.append(buffer)
                buffer = ""
            cleaned_lines.append(stripped)
            continue

        if not buffer:
            buffer = stripped
        else:
            # 判断上一行末尾字符
            last_char = buffer[-1]
            first_char = stripped[0]

            # 如果上行末尾是句末标点，通常不应合并，换为新段落或并列
            if last_char in sentence_ends:
                cleaned_lines.append(buffer)
                buffer = stripped
            else:
                # 检查中英混合或纯中文合并逻辑
                # 如果是中文接中文，直接相连无空格
                if ord(last_char) > 127 and ord(first_char) > 127:
                    buffer += stripped
                else:
                    # 英文或西文单词之间保留一个空格
                    buffer += " " + stripped

    if buffer:
        cleaned_lines.append(buffer)

    # 合并多余连续空行（最多保留一个空行）
    res = []
    prev_blank = False
    for line in cleaned_lines:
        is_blank = (line.strip() == "")
        if is_blank and prev_blank:
            continue
        res.append(line)
        prev_blank = is_blank

    return '\n'.join(res)

def html_to_markdown(html_content: str) -> str:
    """将 HTML 简单转为结构化 Markdown"""
    # 移除 script, style 标签及内容
    text = re.sub(r'(?is)<(script|style).*?>.*?</\1>', '', html_content)

    # 替换标题
    text = re.sub(r'(?i)<h1[^>]*>(.*?)</h1>', r'\n\n# \1\n\n', text)
    text = re.sub(r'(?i)<h2[^>]*>(.*?)</h2>', r'\n\n## \1\n\n', text)
    text = re.sub(r'(?i)<h3[^>]*>(.*?)</h3>', r'\n\n### \1\n\n', text)
    text = re.sub(r'(?i)<h4[^>]*>(.*?)</h4>', r'\n\n#### \1\n\n', text)
    text = re.sub(r'(?i)<h[56][^>]*>(.*?)<\/h[56]>', r'\n\n##### \1\n\n', text)

    # 替换粗体、斜体
    text = re.sub(r'(?i)<(strong|b)[^>]*>(.*?)</\1>', r'**\2**', text)
    text = re.sub(r'(?i)<(em|i)[^>]*>(.*?)</\1>', r'*\2*', text)

    # 替换段落与换行
    text = re.sub(r'(?i)<p[^>]*>', r'\n\n', text)
    text = re.sub(r'(?i)</p>', r'', text)
    text = re.sub(r'(?i)<br\s*/?>', r'\n', text)
    text = re.sub(r'(?i)<div[^>]*>', r'\n', text)
    text = re.sub(r'(?i)</div>', r'', text)

    # 替换引用
    text = re.sub(r'(?i)<blockquote[^>]*>(.*?)</blockquote>', r'\n\n> \1\n\n', text)

    # 替换列表
    text = re.sub(r'(?i)<li[^>]*>(.*?)</li>', r'\n- \1', text)
    text = re.sub(r'(?i)</?[ou]l[^>]*>', r'\n', text)

    # 移除其余全部 HTML 标签
    text = re.sub(r'<[^>]+>', '', text)

    # HTML 实体反转义
    text = html.unescape(text)

    return clean_paragraph_breaks(text)

def process_epub(epub_path: str) -> str:
    """极速解析 EPUB 文件并输出 Markdown"""
    with zipfile.ZipFile(epub_path, 'r') as zf:
        namelist = zf.namelist()

        # 寻找 container.xml
        container_path = 'META-INF/container.xml'
        opf_path = None
        if container_path in namelist:
            tree = ET.fromstring(zf.read(container_path))
            for rootfile in tree.findall('.//{*}rootfile'):
                opf_path = rootfile.attrib.get('full-path')
                break

        if not opf_path:
            # 备用方案：直接找 .opf 文件
            for name in namelist:
                if name.endswith('.opf'):
                    opf_path = name
                    break

        if not opf_path:
            raise ValueError(f"无效的 EPUB 结构，未找到 OPF 配置文件: {epub_path}")

        opf_dir = os.path.dirname(opf_path)
        opf_data = zf.read(opf_path)
        opf_tree = ET.fromstring(opf_data)

        # 提取元数据 (Title, Creator)
        title = "未命名图书"
        creator = "未知作者"
        for elem in opf_tree.findall('.//{*}title'):
            if elem.text:
                title = elem.text.strip()
                break
        for elem in opf_tree.findall('.//{*}creator'):
            if elem.text:
                creator = elem.text.strip()
                break

        # 提取 manifest
        manifest = {}
        for item in opf_tree.findall('.//{*}manifest/{*}item'):
            item_id = item.attrib.get('id')
            href = item.attrib.get('href')
            if item_id and href:
                full_href = os.path.normpath(os.path.join(opf_dir, href)) if opf_dir else href
                manifest[item_id] = full_href

        # 提取 spine (阅读顺序)
        spine_items = []
        for itemref in opf_tree.findall('.//{*}spine/{*}itemref'):
            idref = itemref.attrib.get('idref')
            if idref in manifest:
                spine_items.append(manifest[idref])

        # 如果未找到 spine，按文件列表遍历
        if not spine_items:
            spine_items = [name for name in namelist if name.lower().endswith(('.html', '.xhtml', '.htm'))]

        md_output = [
            f"# {title}",
            "",
            f"**作者**：{creator}",
            "",
            "---",
            ""
        ]

        for item_path in spine_items:
            if item_path in namelist:
                try:
                    content = zf.read(item_path).decode('utf-8', errors='ignore')
                    chapter_md = html_to_markdown(content)
                    if chapter_md.strip():
                        md_output.append(chapter_md)
                        md_output.append("\n---\n")
                except Exception as e:
                    print(f"[警告] 处理章节 {item_path} 异常: {e}", file=sys.stderr)

        return '\n'.join(md_output)

def main():
    if len(sys.argv) < 2:
        print("用法: python3 ebook2md.py <电子书文件路径 (EPUB/TXT/HTML)> [-o 输出Markdown路径]")
        sys.exit(1)

    input_file = os.path.abspath(sys.argv[1])
    if not os.path.exists(input_file):
        print(f"错误: 找不到输入文件 {input_file}", file=sys.stderr)
        sys.exit(1)

    output_file = None
    if len(sys.argv) >= 4 and sys.argv[2] == '-o':
        output_file = os.path.abspath(sys.argv[3])
    else:
        # 默认输出到同名 .md
        output_file = os.path.splitext(input_file)[0] + ".md"

    ext = os.path.splitext(input_file)[1].lower()
    print(f"[*] 正在处理: {os.path.basename(input_file)} (格式: {ext})...")

    if ext == '.epub':
        result_md = process_epub(input_file)
    elif ext in ('.html', '.xhtml', '.htm'):
        with open(input_file, 'r', encoding='utf-8', errors='ignore') as f:
            result_md = html_to_markdown(f.read())
    elif ext in ('.txt', '.text'):
        with open(input_file, 'r', encoding='utf-8', errors='ignore') as f:
            content = f.read()
            # 清理 txt 断句
            result_md = clean_paragraph_breaks(content)
    else:
        print(f"错误: 不支持的直接转换格式: {ext} (支持: .epub, .html, .txt)", file=sys.stderr)
        sys.exit(1)

    os.makedirs(os.path.dirname(output_file), exist_ok=True)
    with open(output_file, 'w', encoding='utf-8') as f:
        f.write(result_md)

    print(f"[✓] 转换完成，已输出至: {output_file}")
    print(f"    总字符数: {len(result_md)} 字")

if __name__ == '__main__':
    main()
