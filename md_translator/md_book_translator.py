#!/usr/bin/env python3
"""
md_book_translator.py - 学术专著/长篇 Markdown 书籍高质量分块翻译流水线
纯 Python 标准库实现，零外部依赖，兼容所有 OpenAI 格式接口（DeepSeek / OpenAI / Gemini / Qwen / SiliconFlow / Ollama 等）。

标准 4 步工作流：
  1. prepare   : 预处理与结构切分（# / ## 标题 > <!-- Page N --> > 段落边界，默认 2000-3500 英文词/块）+ 不可翻译内容占位符锁定
  2. glossary  : 扫描全书目录与抽样章节，调用大模型生成中英术语表（glossary.json）供人工校准
  3. translate : 注入术语表与上一段末尾 1-2 段译文衔接上下文，逐块翻译、实时落盘、支持重试与断点续传
  4. verify    : 合并译文并还原锁定占位符，对比原文与译文的标题数、图片数、脚注数、页码标记数与字数比例
"""

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Dict, List, Tuple


# =========================
# 1. 环境变量与 .env 读取
# =========================

def load_dotenv(env_path: Path) -> None:
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v


def get_api_config(args) -> Tuple[str, str, str]:
    base = (args.api_base or os.environ.get("LLM_API_BASE") or os.environ.get("DEEPSEEK_BASE_URL") or os.environ.get("OPENAI_API_BASE") or "https://api.deepseek.com/v1").rstrip("/")
    if not base.endswith("/v1") and "api.deepseek.com" in base:
        base = base + "/v1"
    if args.api_key or os.environ.get("LLM_API_KEY"):
        key = args.api_key or os.environ.get("LLM_API_KEY") or ""
    elif "deepseek" in base.lower():
        key = os.environ.get("DEEPSEEK_API_KEY") or ""
    elif "moonshot" in base.lower():
        key = os.environ.get("MOONSHOT_API_KEY") or ""
    else:
        key = os.environ.get("OPENAI_API_KEY") or os.environ.get("DEEPSEEK_API_KEY") or ""
    model = args.model or os.environ.get("LLM_MODEL") or os.environ.get("OPENAI_MODEL") or "deepseek-chat"
    return base, key, model


# =========================
# 2. 不可翻译内容锁定 / 还原
# =========================

LOCK_PATTERNS = [
    # YAML frontmatter 仅在文首单独提取，这里处理正文内元素
    ("CODEBLOCK", re.compile(r"```[\s\S]*?```")),
    ("IMAGE", re.compile(r"!\[[^\]]*\]\([^\)]+\)")),
    ("LINKURL", re.compile(r"(?<=\]\()https?://[^\s\)]+(?=\))")),
    ("BAREURL", re.compile(r"https?://[^\s\)\]>]+")),
    ("INLINECODE", re.compile(r"`[^`\n]+`")),
    ("FOOTNOTE", re.compile(r"\[\^[^\]]+\]")),
    ("PAGEMARK", re.compile(r"<!--\s*Page\s+\d+\s*-->", re.IGNORECASE)),
    ("HTMLCOMMENT", re.compile(r"<!--[\s\S]*?-->")),
]


def extract_frontmatter(text: str) -> Tuple[str, str]:
    m = re.match(r"^(---\r?\n[\s\S]*?\r?\n---\r?\n?)", text)
    if m:
        return m.group(1), text[m.end():]
    return "", text


def protect_content(text: str, start_idx: int = 1) -> Tuple[str, Dict[str, str]]:
    mapping: Dict[str, str] = {}
    counter = start_idx

    def _replace(match):
        nonlocal counter
        token = f"@@LOCK_{counter:05d}@@"
        mapping[token] = match.group(0)
        counter += 1
        return token

    protected = text
    for _, pattern in LOCK_PATTERNS:
        protected = pattern.sub(_replace, protected)
    return protected, mapping


def restore_content(text: str, mapping: Dict[str, str]) -> Tuple[str, List[str]]:
    restored = text
    missing = []
    for token, original in mapping.items():
        if token in restored:
            restored = restored.replace(token, original)
        else:
            missing.append(token)
    return restored, missing


# =========================
# 3. 文本统计与结构切分
# =========================

def count_en_words(text: str) -> int:
    # 排除占位符再计数
    clean = re.sub(r"@@LOCK_\d{5}@@", " ", text)
    return len(re.findall(r"[A-Za-z0-9]+(?:'[A-Za-z0-9]+)?", clean))


def count_zh_chars(text: str) -> int:
    return len(re.findall(r"[\u4e00-\u9fff]", text))


def split_by_headings_then_paragraphs(
    body: str,
    target_words: int = 2500,
    max_words: int = 3500,
) -> List[str]:
    """
    优先按 # / ## 标题切分章节；
    单章超过 max_words 时，按空行（段落边界）切分成约 target_words-max_words 词的块；
    短章则适度合并，避免碎片化请求。
    """
    # 先按一级/二级标题切分
    heading_split = re.split(r"(?m)(?=^#{1,2}\s+)", body)
    sections = [s for s in heading_split if s.strip()]

    # 如果没有明显 # / ## 标题（例如 PDF 转出的纯页码标记 Markdown），按 <!-- Page N --> 边界预切
    if len(sections) <= 1 and count_en_words(body) > max_words:
        page_split = re.split(r"(?=(?:<!--\s*Page\s+\d+\s*-->|@@LOCK_\d{5}@@\s*\n\s*\n))", body)
        if len(page_split) > 1:
            sections = [s for s in page_split if s.strip()]

    raw_chunks: List[str] = []
    for sec in sections:
        sec_words = count_en_words(sec)
        if sec_words <= max_words:
            raw_chunks.append(sec.strip())
        else:
            paras = re.split(r"\n\s*\n", sec.strip())
            buf: List[str] = []
            buf_words = 0
            for p in paras:
                pw = count_en_words(p)
                if buf and (buf_words + pw > max_words or (buf_words >= target_words and pw > 0)):
                    raw_chunks.append("\n\n".join(buf).strip())
                    buf = [p]
                    buf_words = pw
                else:
                    buf.append(p)
                    buf_words += pw
            if buf:
                raw_chunks.append("\n\n".join(buf).strip())

    # 合并相邻过小的碎片块（例如只有标题/版权页），但绝不跨越 max_words
    chunks: List[str] = []
    for ch in raw_chunks:
        ch_w = count_en_words(ch)
        if chunks and count_en_words(chunks[-1]) + ch_w <= target_words and count_en_words(chunks[-1]) < target_words * 0.8:
            chunks[-1] = chunks[-1] + "\n\n" + ch
        else:
            chunks.append(ch)
    return chunks


# =========================
# 4. 大模型 API 调用（含重试）
# =========================

def call_chat_api(
    api_base: str,
    api_key: str,
    model: str,
    messages: List[Dict[str, str]],
    temperature: float = 0.2,
    timeout: int = 180,
    max_retries: int = 4,
) -> str:
    if not api_key:
        raise RuntimeError("未检测到 API Key！请在 .env 中配置 LLM_API_KEY 或通过 --api-key 传入。")
    url = f"{api_base}/chat/completions"
    payload = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
    }
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
    }

    last_err = None
    for attempt in range(1, max_retries + 1):
        try:
            req = urllib.request.Request(url, data=data, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = json.loads(resp.read().decode("utf-8"))
                return body["choices"][0]["message"]["content"].strip()
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, KeyError, json.JSONDecodeError) as e:
            last_err = e
            wait = min(2 ** attempt * 2, 30)
            print(f"  [!] API 调用失败（第 {attempt}/{max_retries} 次）：{e}；{wait}s 后重试...", file=sys.stderr)
            time.sleep(wait)
    raise RuntimeError(f"API 连续 {max_retries} 次失败：{last_err}")


# =========================
# 5. 四步子命令实现
# =========================

def cmd_prepare(args) -> None:
    src = Path(args.input).resolve()
    workdir = Path(args.workdir).resolve()
    workdir.mkdir(parents=True, exist_ok=True)
    (workdir / "chunks_src").mkdir(exist_ok=True)
    (workdir / "chunks_zh").mkdir(exist_ok=True)

    raw = src.read_text(encoding="utf-8")
    frontmatter, body = extract_frontmatter(raw)
    protected_body, lock_map = protect_content(body)
    chunks = split_by_headings_then_paragraphs(
        protected_body,
        target_words=args.target_words,
        max_words=args.max_words,
    )

    manifest = {
        "source_file": str(src),
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "target_words": args.target_words,
        "max_words": args.max_words,
        "total_chunks": len(chunks),
        "total_src_en_words": count_en_words(body),
        "total_locked_tokens": len(lock_map),
        "frontmatter_present": bool(frontmatter),
        "chunks": [],
    }

    (workdir / "frontmatter.txt").write_text(frontmatter, encoding="utf-8")
    (workdir / "lock_map.json").write_text(json.dumps(lock_map, ensure_ascii=False, indent=2), encoding="utf-8")

    for i, ch in enumerate(chunks, 1):
        fname = f"chunk_{i:04d}.md"
        (workdir / "chunks_src" / fname).write_text(ch, encoding="utf-8")
        tokens_in_chunk = re.findall(r"@@LOCK_\d{5}@@", ch)
        manifest["chunks"].append({
            "id": i,
            "file": fname,
            "src_en_words": count_en_words(ch),
            "locked_count": len(tokens_in_chunk),
            "status": "pending",
        })

    (workdir / "state.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[✓] 预处理完成：{src.name}")
    print(f"    - 原文英文词数：{manifest['total_src_en_words']:,}")
    print(f"    - 切分块数：{len(chunks)} 块（目标 {args.target_words} / 上限 {args.max_words} 词）")
    print(f"    - 已锁定占位符：{len(lock_map)} 个")
    print(f"    - 工作目录：{workdir}")


def cmd_glossary(args) -> None:
    workdir = Path(args.workdir).resolve()
    state = json.loads((workdir / "state.json").read_text(encoding="utf-8"))
    api_base, api_key, model = get_api_config(args)

    # 抽样前 2 块 + 中间 2 块 + 末尾 1 块，控制在合理 token 内
    total = state["total_chunks"]
    sample_ids = sorted(set([1, min(2, total), max(1, total // 3), max(1, total * 2 // 3), total]))[:5]
    samples = []
    for cid in sample_ids:
        txt = (workdir / "chunks_src" / f"chunk_{cid:04d}.md").read_text(encoding="utf-8")
        samples.append(f"=== SAMPLE CHUNK {cid} ===\n{txt[:3500]}")
    joined = "\n\n".join(samples)

    sys_prompt = (
        "你是一位资深中英历史学与非虚构专著译者。"
        "请从以下书籍抽样文本中提取关键术语，生成严格 JSON 格式的中英对照术语表，"
        "包含四类键：people（人名）、places（地名）、organizations（机构/厂矿/组织）、concepts（核心概念/史学术语）。"
        "每个键对应一个对象，格式为 {\"English Term\": \"规范中文译名\"}。"
        "只输出合法 JSON，不要输出任何额外说明或 Markdown 代码围栏。"
    )
    print(f"[*] 正在调用 {model} 扫描 {len(sample_ids)} 个抽样块生成术语表...")
    resp = call_chat_api(
        api_base, api_key, model,
        [{"role": "system", "content": sys_prompt}, {"role": "user", "content": joined}],
        temperature=0.1,
    )
    resp = re.sub(r"^```json\s*|\s*```$", "", resp.strip(), flags=re.IGNORECASE)
    glossary = json.loads(resp)
    out_path = workdir / "glossary.json"
    out_path.write_text(json.dumps(glossary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[✓] 术语表已生成：{out_path}")
    print("    请人工审阅并校准该文件后再执行 translate 步骤。")


def format_glossary(glossary_path: Path) -> str:
    if not glossary_path.exists():
        return "（未提供术语表）"
    data = json.loads(glossary_path.read_text(encoding="utf-8"))
    lines = []
    for category, mapping in data.items():
        if isinstance(mapping, dict) and mapping:
            lines.append(f"[{category}]")
            for en, zh in mapping.items():
                lines.append(f"- {en} → {zh}")
    return "\n".join(lines) if lines else "（术语表为空）"


def get_tail_paragraphs(text: str, n: int = 2) -> str:
    paras = [p.strip() for p in re.split(r"\n\s*\n", text.strip()) if p.strip() and not p.strip().startswith("@@LOCK_")]
    return "\n\n".join(paras[-n:])


def cmd_translate(args) -> None:
    workdir = Path(args.workdir).resolve()
    state_path = workdir / "state.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    glossary_path = Path(args.glossary).resolve() if args.glossary else (workdir / "glossary.json")
    glossary_text = format_glossary(glossary_path)
    api_base, api_key, model = get_api_config(args)

    sys_prompt = f"""你是一位顶尖的中文学术与非虚构专著译者。请将用户提供的英文 Markdown 片段完整、信达雅地翻译为简体中文。

必须严格遵守以下铁律：
1. 忠实完整：严禁漏译、概括、删减段落或擅自添加解释性评价。
2. 保留结构：原样保留所有 Markdown 标题层级（#、##、###）、列表、引用块、粗体与斜体。
3. 严禁修改占位符：所有形如 @@LOCK_00001@@ 的占位符必须原样、按原位置完整保留，绝不得修改、删除、翻译或拆开！
4. 术语一致性：严格采用下列中英术语对照表：
{glossary_text}
5. 文风要求：学术严谨、流畅自然，避免生硬的翻译腔与冗余长定语；首次出现的冷僻专有名词可酌情在括号内保留英文原名。
6. 只输出当前片段的中文译文，不要输出开场白、说明、或重复参考上下文。"""

    start_id = args.start or 1
    end_id = args.end or state["total_chunks"]

    for ch_meta in state["chunks"]:
        cid = ch_meta["id"]
        if cid < start_id or cid > end_id:
            continue
        out_file = workdir / "chunks_zh" / ch_meta["file"]
        if ch_meta.get("status") == "done" and out_file.exists() and not args.force:
            print(f"[跳过] chunk {cid:04d}/{state['total_chunks']} 已完成（断点续传）")
            continue

        src_text = (workdir / "chunks_src" / ch_meta["file"]).read_text(encoding="utf-8")

        # 获取上一块的最后 1-2 段译文作为衔接参考
        prev_context = ""
        if cid > 1:
            prev_file = workdir / "chunks_zh" / f"chunk_{cid-1:04d}.md"
            if prev_file.exists():
                tail = get_tail_paragraphs(prev_file.read_text(encoding="utf-8"), n=2)
                if tail:
                    prev_context = f"【上一部分末尾译文（仅供人称代词、术语与语气衔接，切勿重复输出）】\n{tail}\n\n---\n\n"

        user_prompt = f"{prev_context}【以下为本次需要完整翻译的英文正文】\n\n{src_text}"
        print(f"[*] 正在翻译 chunk {cid:04d}/{state['total_chunks']}（约 {ch_meta['src_en_words']} 英文词）...")
        t0 = time.time()
        zh_text = call_chat_api(
            api_base, api_key, model,
            [{"role": "system", "content": sys_prompt}, {"role": "user", "content": user_prompt}],
            temperature=args.temperature,
        )
        out_file.write_text(zh_text + "\n", encoding="utf-8")

        # 即时检查该块占位符是否完整保留
        src_tokens = set(re.findall(r"@@LOCK_\d{5}@@", src_text))
        zh_tokens = set(re.findall(r"@@LOCK_\d{5}@@", zh_text))
        missing_tokens = sorted(src_tokens - zh_tokens)

        ch_meta["status"] = "done" if not missing_tokens else "done_with_missing_tokens"
        ch_meta["zh_chars"] = count_zh_chars(zh_text)
        ch_meta["missing_tokens"] = missing_tokens
        ch_meta["elapsed_sec"] = round(time.time() - t0, 1)
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")

        ratio = ch_meta["zh_chars"] / ch_meta["src_en_words"] if ch_meta["src_en_words"] else 0
        warn = f" [!] 缺失占位符: {len(missing_tokens)}" if missing_tokens else ""
        print(f"    [✓] 完成：{ch_meta['zh_chars']} 中文字（中/英词比 {ratio:.2f}，耗时 {ch_meta['elapsed_sec']}s）{warn}")

    print("[✓] 指定范围翻译任务执行完毕。")


def cmd_verify(args) -> None:
    workdir = Path(args.workdir).resolve()
    state = json.loads((workdir / "state.json").read_text(encoding="utf-8"))
    lock_map = json.loads((workdir / "lock_map.json").read_text(encoding="utf-8"))
    frontmatter = (workdir / "frontmatter.txt").read_text(encoding="utf-8")
    src_path = Path(state["source_file"])
    out_path = Path(args.output).resolve() if args.output else src_path.with_suffix(".zh.md")

    done_chunks = []
    unfinished = []
    chunk_warnings = []

    for ch_meta in state["chunks"]:
        f = workdir / "chunks_zh" / ch_meta["file"]
        if f.exists() and ch_meta.get("status", "").startswith("done"):
            txt = f.read_text(encoding="utf-8").strip()
            done_chunks.append(txt)
            src_w = ch_meta["src_en_words"]
            zh_c = count_zh_chars(txt)
            ratio = zh_c / src_w if src_w else 0
            if src_w >= 200 and (ratio < 1.1 or ratio > 2.8):
                chunk_warnings.append(f"  - chunk_{ch_meta['id']:04d}: 中/英比 {ratio:.2f}（原 {src_w} 词 -> 译 {zh_c} 字，建议人工抽查是否漏译/扩写）")
            if ch_meta.get("missing_tokens"):
                chunk_warnings.append(f"  - chunk_{ch_meta['id']:04d}: 缺失占位符 {ch_meta['missing_tokens']}")
        else:
            unfinished.append(ch_meta["id"])

    merged_body = "\n\n".join(done_chunks)
    restored_body, missing_global = restore_content(merged_body, lock_map)
    final_text = (frontmatter + restored_body) if frontmatter else restored_body

    # 对比原文与译文结构指标
    orig_raw = src_path.read_text(encoding="utf-8") if src_path.exists() else ""
    def stats(t: str) -> Dict[str, int]:
        return {
            "headings": len(re.findall(r"(?m)^#{1,6}\s+", t)),
            "images": len(re.findall(r"!\[[^\]]*\]\([^\)]+\)", t)),
            "footnotes": len(re.findall(r"\[\^[^\]]+\]", t)),
            "page_marks": len(re.findall(r"<!--\s*Page\s+\d+\s*-->", t, re.IGNORECASE)),
            "en_words": count_en_words(t),
            "zh_chars": count_zh_chars(t),
        }

    s_orig = stats(orig_raw)
    s_zh = stats(final_text)
    ratio_total = s_zh["zh_chars"] / s_orig["en_words"] if s_orig["en_words"] else 0

    report_lines = [
        f"# 译文校验报告：{src_path.name}",
        "",
        f"- 完成块数：{len(done_chunks)} / {state['total_chunks']}",
        f"- 未完成块：{unfinished if unfinished else '无'}",
        f"- 输出文件：{out_path}",
        "",
        "| 指标 | 原文 | 译文 | 状态 |",
        "| :--- | ---: | ---: | :--- |",
        f"| 标题数 (`#`–`######`) | {s_orig['headings']} | {s_zh['headings']} | {'OK' if s_orig['headings'] == s_zh['headings'] else '需检查'} |",
        f"| 图片链接数 | {s_orig['images']} | {s_zh['images']} | {'OK' if s_orig['images'] == s_zh['images'] else '需检查'} |",
        f"| 脚注锚点数 | {s_orig['footnotes']} | {s_zh['footnotes']} | {'OK' if s_orig['footnotes'] == s_zh['footnotes'] else '需检查'} |",
        f"| 页码标记数 | {s_orig['page_marks']} | {s_zh['page_marks']} | {'OK' if s_orig['page_marks'] == s_zh['page_marks'] else '需检查'} |",
        f"| 英文词数 / 中文字数 | {s_orig['en_words']:,} 词 | {s_zh['zh_chars']:,} 字 | 比例 {ratio_total:.2f} 字/词 |",
        f"| 缺失锁定占位符 | - | {len(missing_global)} | {'OK' if not missing_global else '需检查'} |",
    ]
    if chunk_warnings:
        report_lines += ["", "## 单块异常提示", *chunk_warnings]

    report_text = "\n".join(report_lines) + "\n"
    (workdir / "verify_report.md").write_text(report_text, encoding="utf-8")

    if not unfinished or args.allow_partial:
        out_path.write_text(final_text, encoding="utf-8")
        print(f"[✓] 已合并输出译文：{out_path}")
    else:
        print(f"[!] 尚有 {len(unfinished)} 块未完成，未覆盖最终文件（加 --allow-partial 可先合并预览）。")
    print("\n" + report_text)


def main():
    load_dotenv(Path(__file__).resolve().parent / ".env")
    parser = argparse.ArgumentParser(description="Markdown 长篇书籍高质量分块翻译流水线")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_prep = sub.add_parser("prepare", help="第1步：结构切分 + 占位符锁定")
    p_prep.add_argument("input", help="英文 Markdown 文件路径")
    p_prep.add_argument("-w", "--workdir", required=True, help="翻译任务工作目录（存放分块、状态、术语表）")
    p_prep.add_argument("--target-words", type=int, default=2500, help="目标每块英文词数（默认 2500）")
    p_prep.add_argument("--max-words", type=int, default=3500, help="最大每块英文词数（默认 3500）")

    p_glos = sub.add_parser("glossary", help="第2步：调用大模型生成中英术语表")
    p_glos.add_argument("-w", "--workdir", required=True)
    p_glos.add_argument("--api-base")
    p_glos.add_argument("--api-key")
    p_glos.add_argument("--model")

    p_tr = sub.add_parser("translate", help="第3步：注入术语表与上下文，逐块翻译（断点续传）")
    p_tr.add_argument("-w", "--workdir", required=True)
    p_tr.add_argument("-g", "--glossary", help="自定义 glossary.json 路径")
    p_tr.add_argument("--start", type=int, help="起始块号（含）")
    p_tr.add_argument("--end", type=int, help="结束块号（含）")
    p_tr.add_argument("--force", action="store_true", help="强制重译已完成块")
    p_tr.add_argument("--temperature", type=float, default=0.2)
    p_tr.add_argument("--api-base")
    p_tr.add_argument("--api-key")
    p_tr.add_argument("--model")

    p_vf = sub.add_parser("verify", help="第4步：合并译文、还原占位符并输出校验报告")
    p_vf.add_argument("-w", "--workdir", required=True)
    p_vf.add_argument("-o", "--output", help="输出译文 .zh.md 路径")
    p_vf.add_argument("--allow-partial", action="store_true", help="允许仅合并已完成部分")

    args = parser.parse_args()
    if args.cmd == "prepare":
        cmd_prepare(args)
    elif args.cmd == "glossary":
        cmd_glossary(args)
    elif args.cmd == "translate":
        cmd_translate(args)
    elif args.cmd == "verify":
        cmd_verify(args)


if __name__ == "__main__":
    main()
