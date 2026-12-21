#!/usr/bin/env python3
"""
开源发布前隐私与敏感信息检查脚本
运行：python3 scripts/check_release_privacy.py
"""
import argparse
import io
import re
import subprocess
import zipfile
import sys
from pathlib import Path, PurePosixPath
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parent.parent
SKIP_DIRS = {".git", "__pycache__", "data", "runtime", "backups", "jobs"}
SKIP_EXTS = {".db", ".db-shm", ".db-wal", ".xlsx", ".docx", ".pdf", ".zip", ".png", ".jpg"}

PATTERNS = [
    ("硬编码个人 macOS 路径", re.compile(r"/Users/(?!你的用户名)[A-Za-z0-9._-]+/")),
    ("硬编码个人外接盘名", re.compile(r"/Volumes/(?!你的硬盘名称|Kindle)[A-Za-z0-9 ._-]+")),
    ("疑似 OpenAI/DeepSeek Key", re.compile(r"\bsk-[A-Za-z0-9]{20,}\b")),
    ("疑似 Google API Key", re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b")),
]

FORBIDDEN_FILES = ["config.json", ".env", "master_library.db", "tag_rules.backup.json"]


def staged_issues() -> list[str]:
    """Inspect the exact index snapshot, including ignored files added by force."""
    entries = subprocess.check_output(["git", "ls-files", "-z", "--stage"], cwd=ROOT)
    issues = []
    text_exts = {".py", ".js", ".css", ".html", ".md", ".json", ".bat", ".command", ".swift"}
    special = {".gitignore", "LICENSE", "md_translator/.env.example"}
    for entry in entries.decode("utf-8").split("\0"):
        if not entry:
            continue
        metadata, name = entry.split("\t", 1)
        mode, blob, stage = metadata.split()
        p = PurePosixPath(name)
        if (mode not in {"100644", "100755"} or stage != "0"
                or any(part in SKIP_DIRS for part in p.parts)
                or p.name in FORBIDDEN_FILES
                or p.name.startswith(("._", ".DS_Store"))
                or (name not in special and p.suffix.lower() not in text_exts | {".docx"})):
            issues.append(f"[不在发布范围] {name}")
            continue
        data = subprocess.check_output(["git", "cat-file", "blob", blob], cwd=ROOT)
        if name == "scripts/check_release_privacy.py":
            continue
        documents = []
        if p.suffix.lower() == ".docx":
            try:
                with zipfile.ZipFile(io.BytesIO(data)) as docx:
                    for member in docx.namelist():
                        if member.startswith(("word/media/", "word/embeddings/", "customXml/")):
                            issues.append(f"[需人工复核的 Word 附件] {name}::{member}")
                        if member.endswith((".xml", ".rels")):
                            tree = ElementTree.fromstring(docx.read(member))
                            values = ["".join(tree.itertext())]
                            values.extend(value for node in tree.iter() for value in node.attrib.values())
                            documents.append((member, "\n".join(values)))
            except (ValueError, zipfile.BadZipFile, ElementTree.ParseError):
                issues.append(f"[Word 包无法解析] {name}")
        else:
            try:
                documents.append(("", data.decode("utf-8")))
            except UnicodeDecodeError:
                issues.append(f"[文本不是 UTF-8] {name}")
        for member, content in documents:
            for label, pattern in PATTERNS:
                if pattern.search(content):
                    issues.append(f"[{label}] {name}" + (f"::{member}" if member else ""))
    return issues


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--staged", action="store_true", help="检查 Git 暂存区的实际发布文件")
    args = parser.parse_args()
    if args.staged:
        issues = staged_issues()
        for issue in issues:
            print(issue)
        if not issues:
            print("Git 暂存区发布检查通过。")
        return bool(issues)
    issues = []
    for name in FORBIDDEN_FILES:
        if (ROOT / name).exists():
            issues.append(f"[敏感文件] 仓库根目录存在不应提交的文件：{name}")

    for fp in ROOT.rglob("*"):
        if not fp.is_file():
            continue
        if any(part in SKIP_DIRS for part in fp.parts):
            continue
        if fp.suffix.lower() in SKIP_EXTS:
            continue
        if fp.resolve() == Path(__file__).resolve():
            continue
        try:
            text = fp.read_text(encoding="utf-8")
        except Exception:
            continue
        rel = fp.relative_to(ROOT)
        for label, pat in PATTERNS:
            for m in pat.finditer(text):
                line_no = text.count("\n", 0, m.start()) + 1
                issues.append(f"[{label}] {rel}:{line_no} -> {m.group(0)[:60]}")

    if issues:
        print("发现以下需清理的敏感项：")
        for it in issues:
            print("  -", it)
        return 1
    print("[✓] 隐私检查通过！未发现个人路径、真实 API Key 或敏感运行文件。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
