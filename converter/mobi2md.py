#!/usr/bin/env python3
"""
mobi2md.py - MOBI / PRC / AZW 电子书原生解析转 Markdown (Python 3 标准库，零第三方依赖)
无 Calibre / KindleUnpack 依赖，直接解析 PalmDB + MOBI 头，支持:
  - 无压缩 (compression=1)
  - PalmDOC LZ77 压缩 (compression=2)
  - 尾部多字节附加数据 (extra data flags) 自动剥离
  - UTF-8 / CP1252 文本编码自动识别
  - EXTH 元数据 (书名 / 作者 / 出版社) 提取
输出结构经 ebook2md.html_to_markdown 与 clean_paragraph_breaks 统一净化。
"""

import struct
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ebook2md import html_to_markdown, clean_paragraph_breaks


def _u(fmt: str, buf: bytes):
    """定长结构体解包（缓冲区按格式精确切片，兼容严格长度校验的 Python 版本）"""
    size = struct.calcsize(fmt)
    return struct.unpack(fmt, buf[:size])


def _read_palmdb(data):
    """解析 PalmDB 记录表，返回 (记录偏移列表, 记录数据列表)"""
    num_records = _u('>H', data[76:78])[0]
    offsets = [_u('>I', data[78 + i * 8:78 + i * 8 + 4])[0]
               for i in range(num_records)]
    offsets.append(len(data))
    records = [data[offsets[i]:offsets[i + 1]] for i in range(num_records)]
    return records


def _decompress_palmdoc(record: bytes) -> bytes:
    """PalmDOC LZ77 解压"""
    out = bytearray()
    i = 0
    n = len(record)
    while i < n:
        c = record[i]
        i += 1
        if c == 0x00 or 0x09 <= c <= 0x7F:
            out.append(c)
        elif 0x01 <= c <= 0x08:
            out += record[i:i + c]
            i += c
        elif c >= 0xC0:
            out.append(0x20)
            out.append(c ^ 0x80)
        else:  # 0x80 - 0xBF
            if i >= n:
                break
            c2 = record[i]
            i += 1
            m = (c << 8) | c2
            distance = (m >> 3) & 0x07FF
            length = (m & 0x07) + 3
            start = len(out) - distance
            if start < 0:
                start = 0
            for k in range(length):
                if start + k < len(out):
                    out.append(out[start + k])
    return bytes(out)


def _strip_trailing(record: bytes, flags: int) -> bytes:
    """剥离记录尾部的多字节附加数据（由 extra data flags 决定，长度写在记录末尾的倒序变长整数）"""
    if not flags:
        return record
    end = len(record)
    num = end
    for bit in range(1, 16):
        if flags & (1 << bit) and num > end - 4:
            # 从尾部倒着读变长整数（最多 4 字节）
            size = 0
            shift = 0
            pos = num - 1
            while pos >= 0:
                v = record[pos]
                size |= (v & 0x7F) << shift
                shift += 7
                num -= 1
                pos -= 1
                if v & 0x80:
                    break
            end = num - size if num - size >= 0 else end
            num = end
    return record[:end]


def _read_exth(record0: bytes):
    """读取 EXTH 元数据，返回 dict"""
    meta = {}
    if len(record0) < 132:
        return meta
    exth_flags = _u('>I', record0[128:132])[0]
    if not (exth_flags & 0x40):
        return meta
    mobi_header_len = _u('>I', record0[20:24])[0]
    exth_start = 16 + mobi_header_len
    if record0[exth_start:exth_start + 4] != b'EXTH':
        return meta
    exth_len = _u('>I', record0[exth_start + 4:exth_start + 8])[0]
    pos = exth_start + 12
    end = min(exth_start + exth_len, len(record0))
    keymap = {100: 'author', 101: 'publisher', 105: 'subject', 106: 'date', 503: 'title'}
    while pos + 8 <= end:
        rtype, rlen = _u('>II', record0[pos:pos + 8])
        if rlen < 8:
            break
        val = record0[pos + 8:pos + rlen]
        if rtype in keymap:
            meta[keymap[rtype]] = val.decode('utf-8', 'ignore').strip('\x00').strip()
        pos += rlen
    return meta


def parse_mobi(path: str):
    """解析 MOBI 文件，返回 (metadata dict, 正文字节串, 文本编码)"""
    with open(path, 'rb') as f:
        data = f.read()

    if data[60:68] != b'BOOKMOBI':
        raise ValueError('不是有效的 MOBI 文件（缺少 BOOKMOBI 标识）')

    records = _read_palmdb(data)
    record0 = records[0]

    compression, _, text_length, record_count, _, encryption = \
        _u('>HHIHHH', record0[0:16])

    if encryption != 0:
        raise ValueError('该 MOBI 带有 DRM 加密，无法解析')

    if record0[16:20] != b'MOBI':
        raise ValueError('缺少 MOBI 头，暂不支持纯 PalmDOC 文件')

    mobi_header_len = _u('>I', record0[20:24])[0]
    text_encoding = _u('>I', record0[28:32])[0]
    file_version = _u('>I', record0[36:40])[0]

    # 全书名
    full_name = ''
    if len(record0) >= 92:
        noff, nlen = _u('>II', record0[84:92])
        if 0 < noff < len(record0):
            raw = record0[noff:noff + nlen]
            full_name = raw.decode(
                'utf-8' if text_encoding == 65001 else 'cp1252', 'ignore').strip('\x00')

    # extra data flags（MOBI 5+ 才有）
    extra_flags = 0
    if file_version >= 5 and mobi_header_len >= 0xE4 and len(record0) >= 0xF4:
        extra_flags = _u('>H', record0[0xF2:0xF4])[0]

    chunks = []
    for i in range(1, min(record_count, len(records) - 1) + 1):
        rec = records[i]
        if len(rec) > 4 and rec[:4] in (b'FLIS', b'FCIS', b'SRCS', b'CMET', b'FDST', b'BOUNDARY'):
            break
        rec = _strip_trailing(rec, extra_flags)
        if compression == 2:
            rec = _decompress_palmdoc(rec)
        elif compression != 1:
            raise ValueError(f'不支持的压缩类型: {compression}（仅支持 1/2）')
        chunks.append(rec)

    raw_text = b''.join(chunks)
    if text_length:
        raw_text = raw_text[:text_length]

    if text_encoding == 65001:
        encoding = 'utf-8'
    elif text_encoding == 1252:
        encoding = 'cp1252'
    else:
        encoding = 'utf-8'

    meta = _read_exth(record0)
    if full_name:
        meta.setdefault('title', full_name)

    return meta, raw_text, encoding


def mobi_to_markdown(path: str) -> str:
    meta, raw, encoding = parse_mobi(path)
    content = raw.decode(encoding, 'ignore')
    body = html_to_markdown(content)

    title = meta.get('title') or os.path.splitext(os.path.basename(path))[0]
    author = meta.get('author', '')

    head = [f'# {title}', '']
    if author:
        head += [f'**作者**：{author}', '']
    meta_line = []
    if meta.get('publisher'):
        meta_line.append(f'**出版**：{meta["publisher"]}')
    if meta.get('date'):
        meta_line.append(f'**日期**：{meta["date"]}')
    if meta_line:
        head += ['　'.join(meta_line), '']
    head += ['---', '']

    return '\n'.join(head) + '\n' + body.strip() + '\n'


def main():
    if len(sys.argv) < 2:
        print('用法: python3 mobi2md.py <电子书.mobi> [-o 输出.md]')
        sys.exit(1)

    input_file = os.path.abspath(sys.argv[1])
    if not os.path.exists(input_file):
        print(f'错误: 找不到输入文件 {input_file}', file=sys.stderr)
        sys.exit(1)

    if len(sys.argv) >= 4 and sys.argv[2] == '-o':
        output_file = os.path.abspath(sys.argv[3])
    else:
        output_file = os.path.splitext(input_file)[0] + '.md'

    print(f'[*] 正在解析 MOBI: {os.path.basename(input_file)} ...')
    result = mobi_to_markdown(input_file)

    os.makedirs(os.path.dirname(output_file) or '.', exist_ok=True)
    with open(output_file, 'w', encoding='utf-8') as f:
        f.write(result)

    print(f'[✓] 转换完成，已输出至: {output_file}')
    print(f'    总字符数: {len(result)} 字')


if __name__ == '__main__':
    main()
