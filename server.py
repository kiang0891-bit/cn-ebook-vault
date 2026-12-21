#!/usr/bin/env python3
"""
全点位多节点电子图书馆中控台 (Antigravity Library Console v3.5)
纯标准库高性能本地 Web 服务端 —— 零外部 Web 框架依赖，毫秒级启动。
"""

import argparse
import json
import logging
import mimetypes
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import traceback
import unicodedata
from contextlib import closing
from datetime import datetime
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from time import monotonic
from urllib.parse import parse_qs, unquote, urlparse

APP_DIR = Path(__file__).resolve().parent
STATIC_DIR = APP_DIR / "static"
sys.path.insert(0, str(APP_DIR))

import refresh_catalog as rc  # noqa: E402
from catalog_index import CATALOG_QUERY, CatalogIndex  # noqa: E402
from catalog_text import duplicate_key, fold_text, norm_key, topic_tags  # noqa: E402
from jobs import LibraryJobs  # noqa: E402
from local_files import (  # noqa: E402
    FilePolicyError, checked_path, exfat_component, file_stamp, move_file,
    relative_parts, remove_stage, retire_intake_source, stage_copy,
    volume_identity, volume_is_mounted,
)

SEAGATE = rc.SEAGATE
DB_PATH = rc.DB_PATH
EXCEL_PATH = rc.EXCEL_PATH
RULES_PATH = rc.RULES_PATH
MD_VAULT = rc.MD_VAULT
DRIVE_LABEL = rc.DRIVE_LABEL
PRESETS_DIR = APP_DIR / "presets"
CARDS_DIR = MD_VAULT / "00 读书卡片"
KINDLE_VOL = Path("/Volumes/Kindle")
CONVERT_SCRIPT = APP_DIR / "converter" / "convert.py"
QUARANTINE_DIR = SEAGATE / "99_待清理与隔离区"
DEFAULT_DOWNLOADS = Path.home() / "Downloads"


def _open_system_path(path: Path, reveal: bool = False) -> None:
    if sys.platform == "darwin":
        args = ["open", "-R", str(path)] if reveal else ["open", str(path)]
        subprocess.Popen(args)
    elif sys.platform == "win32":
        if reveal:
            subprocess.Popen(["explorer", "/select,", str(path)])
        else:
            os.startfile(str(path))  # type: ignore[attr-defined]
    else:
        target = path.parent if reveal else path
        subprocess.Popen(["xdg-open", str(target)])

INGEST_EXTS = {
    ".pdf", ".epub", ".mobi", ".azw", ".azw3", ".kfx", ".prc",
    ".uvz", ".djvu", ".txt", ".md", ".doc", ".docx", ".rtf",
    ".mp3", ".m4a", ".mp4", ".mkv", ".wav", ".flac",
}
AV_EXTS = {".mp3", ".m4a", ".mp4", ".mkv", ".wav", ".flac"}

STANDARD_TARGETS = [
    ("02_中图法标准大库/K_历史与地理", "K 历史与地理（通史/专史/边疆/区域）"),
    ("02_中图法标准大库/K_历史与地理/各省通志与地方志", "K 历史与地理 · 各省通志与地方志"),
    ("02_中图法标准大库/K_历史与地理/东北历史与高清古地图", "K 历史与地理 · 东北历史与高清古地图"),
    ("02_中图法标准大库/K_历史与地理/党史与现代史文献", "K 历史与地理 · 党史与现代史文献"),
    ("02_中图法标准大库/K_历史与地理/全国方志与地理史料", "K 历史与地理 · 全国方志与地理史料"),
    ("02_中图法标准大库/B_哲学与宗教", "B 哲学与宗教（思想/佛教/神话/心智）"),
    ("02_中图法标准大库/D_政治与法律", "D 政治与法律（制度/国际关系/治理/社会）"),
    ("02_中图法标准大库/F_经济与商业", "F 经济与商业（经济史/企业史/产业/金融）"),
    ("02_中图法标准大库/I_文学与传记", "I 文学与传记（小说/随笔/回忆录/传记）"),
    ("02_中图法标准大库/J_艺术", "J 艺术（美术/建筑/设计/摄影美学）"),
    ("02_中图法标准大库/Q_生物科学", "Q 生物科学（生态/博物/植物/动物）"),
    ("02_中图法标准大库/TP_自动化与计算机", "TP 自动化与计算机（AI/算法/数字化）"),
    ("02_中图法标准大库/Z_综合与通识", "Z 综合与通识（语言/工具书/跨学科综合）"),
    ("03_大套书与丛书/大型图集与摄影", "03 大套书 · 大型图集与摄影"),
    ("03_大套书与丛书/摄影与地图集", "03 大套书 · 摄影与地图集"),
    ("03_大套书与丛书/期刊与报刊", "03 大套书 · 期刊与报刊"),
    ("04_音频视频", "04 音频视频（讲座录音/纪录片/影音）"),
]

_index_lock = threading.Lock()
_index_state = None
_md_cache_lock = threading.Lock()
_md_cache = None
_md_rechecking = False
_storage_lock = threading.Lock()
_storage_cache = None
_storage_rechecking = False


def get_catalog_index() -> CatalogIndex:
    """data_version observes commits from request connections and the standalone refresh CLI."""
    global _index_state
    with _index_lock:
        info = DB_PATH.stat()
        identity = (DB_PATH, info.st_dev, info.st_ino)
        if _index_state is None or _index_state[0] != identity:
            conn = sqlite3.connect(DB_PATH.resolve().as_uri() + "?mode=ro", uri=True, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout = 5000")
            if _index_state is not None:
                _index_state[1].close()
            _index_state = identity, conn, None, None
        _, conn, previous, index = _index_state
        version = conn.execute("PRAGMA data_version").fetchone()[0]
        if version != previous:
            index = CatalogIndex(conn.execute(CATALOG_QUERY).fetchall())
            _index_state = identity, conn, version, index
        return index


def _scan_md_vault(root: Path) -> tuple[dict, int]:
    mapping = {}
    ambiguous = set()
    count = 0
    for current, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if not d.startswith(".") and not (Path(current) / d).is_symlink()]
        for name in files:
            if name.startswith(".") or not name.lower().endswith(".md") or "清单与设备档案" in name:
                continue
            path = Path(current) / name
            if path.is_symlink():
                continue
            count += 1
            key = norm_key(path.stem)
            if key in mapping:
                ambiguous.add(key)
            elif key:
                mapping[key] = str(path)
    for key in ambiguous:
        mapping.pop(key)
    return mapping, count


def _recheck_md_vault(previous):
    global _md_cache, _md_rechecking
    try:
        root, _, old_mapping, old_count = previous
        mapping, count = _scan_md_vault(root)
        with _md_cache_lock:
            if _md_cache is previous:
                _md_cache = root, monotonic(), old_mapping if mapping == old_mapping else mapping, count
    finally:
        with _md_cache_lock:
            _md_rechecking = False


def get_md_index(force: bool = False) -> tuple[dict, int]:
    global _md_cache, _md_rechecking
    with _md_cache_lock:
        if force or _md_cache is None or _md_cache[0] != MD_VAULT:
            _md_cache = MD_VAULT, monotonic(), *_scan_md_vault(MD_VAULT)
        elif not _md_rechecking and monotonic() - _md_cache[1] >= 15.0:
            _md_rechecking = True
            threading.Thread(target=_recheck_md_vault, args=(_md_cache,), daemon=True).start()
        return _md_cache[2], _md_cache[3]


def get_db() -> sqlite3.Connection:
    return rc.connect_db(DB_PATH, row_factory=sqlite3.Row)


_catalog_mutation_lock = threading.RLock()
library_jobs = LibraryJobs()
_conversion_lock = threading.Lock()
SCRATCH_DIR = APP_DIR / "runtime" / "scratch"
SCRATCH_DIR.mkdir(parents=True, exist_ok=True)
_INBOX_DIR = "00_INBOX_待编目"
_ALLOWED_CATEGORIES = frozenset({*rc.BOOK_DIRS, "04_音频视频"})
_OPEN_EXTS = INGEST_EXTS | {".html", ".htm", ".chm", ".cbz", ".cbr", ".zip", ".rar", ".7z", ".jpg", ".jpeg", ".png", ".tif", ".tiff", ".xlsx", ".xls", ".ppt", ".pptx"}


def _failure(exc: Exception) -> dict:
    return {"ok": False, "message": str(exc)}


def _require_same_volume(root: Path, identity: tuple[int, int]) -> None:
    if volume_identity(root) != identity:
        raise FilePolicyError(f"操作期间挂载设备已更换：{root}")


def _target_dir(raw: str) -> str:
    parts = relative_parts(raw.strip().rstrip("/"))
    if parts[0] not in _ALLOWED_CATEGORIES:
        raise FilePolicyError("请选择现有中图法、套书、待编目或影音目录")
    return str(Path(*(exfat_component(part) for part in parts)))


def _quarantine_destination(name: str) -> str:
    # A retry gets a distinct name and never replaces a prior quarantined book.
    destination = Path(QUARANTINE_DIR.name) / exfat_component(name)
    if os.path.lexists(SEAGATE / destination):
        p = Path(name)
        suffix = f"_{uuid.uuid4().hex[:12]}{p.suffix}"
        stem = p.stem
        while len((stem + suffix).encode("utf-16-le")) // 2 > 255:
            stem = stem[:-1]
        destination = Path(QUARANTINE_DIR.name) / (stem + suffix)
    return str(destination)


def _move_and_commit(conn, source: str, destination: str) -> None:
    move_file(SEAGATE, source, SEAGATE, destination, create_parent=True)
    try:
        conn.commit()
    except BaseException:
        try:
            move_file(SEAGATE, destination, SEAGATE, source)
        except OSError as recovery_error:
            raise RuntimeError(f"目录更新失败，文件保留在 {destination}，自动移回失败") from recovery_error
        raise


def _migrate_annotation(conn, old_rel: str, new_rel: str) -> None:
    if conn.execute("SELECT 1 FROM book_annotations WHERE rel_path = ?", (new_rel,)).fetchone():
        raise FilePolicyError("目标路径已有历史批注，已保留新旧记录，请选择其他文件名或目录")
    conn.execute("UPDATE book_annotations SET rel_path = ? WHERE rel_path = ?", (new_rel, old_rel))


def _within(path: Path, parent: Path) -> bool:
    parts = tuple(unicodedata.normalize("NFC", part).casefold() for part in path.parts)
    anchor = tuple(unicodedata.normalize("NFC", part).casefold() for part in parent.parts)
    return parts[:len(anchor)] == anchor


def _source_scope(raw: str) -> tuple[Path, Path | None]:
    requested = Path(raw).expanduser()
    if not requested.is_absolute() or requested.is_symlink():
        raise FilePolicyError("请选择本机普通文件或目录作为入库来源")
    source = requested.resolve(strict=True)
    is_directory = source.is_dir()
    source_root = source if is_directory else source.parent
    if not is_directory and not source.is_file():
        raise FilePolicyError("入库来源必须是普通文件或目录")
    guarded = [APP_DIR, DB_PATH.parent, MD_VAULT, EXCEL_PATH, KINDLE_VOL]
    for path in guarded:
        path = path.resolve()
        if _within(source, path) or _within(path, source):
            raise FilePolicyError(f"该来源包含受保护的位置：{source}")
    seagate = SEAGATE.resolve()
    if _within(seagate, source):
        raise FilePolicyError("请选择待编目目录或外部来源")
    if _within(source, seagate):
        volume_identity(SEAGATE)
        if not _within(source, seagate / _INBOX_DIR):
            raise FilePolicyError("正式冷库与隔离区不可作为入库来源")
    return source_root, None if is_directory else source


def _intake_relative(root: Path, exact: Path | None, raw: str) -> str:
    path = Path(raw)
    try:
        relative = str(path.relative_to(root))
    except ValueError as exc:
        raise FilePolicyError("入库文件不在所选来源内") from exc
    if exact is not None and path != exact:
        raise FilePolicyError("入库文件与所选来源不同")
    checked = checked_path(root, relative, kind="file")
    if checked.suffix.lower() not in INGEST_EXTS or checked.name.startswith("."):
        raise FilePolicyError("已跳过非馆藏格式或隐藏文件")
    return relative


def clean_book_filename(fname: str) -> str:
    p = Path(fname)
    ext = p.suffix.lower()
    stem = p.stem
    # Handle double extensions like .docx.doc
    if stem.lower().endswith(".docx") and ext == ".doc":
        stem = stem[:-5]

    # Strip Z-Library / download watermarks / SuperStar IDs / Douban ratings
    stem = re.sub(r"\s*\((?:z-library|1lib|z-lib)[^)]*\)", "", stem, flags=re.I)
    stem = re.sub(r"\s*\[(?:z-library|1lib|z-lib)[^\]]*\]", "", stem, flags=re.I)
    stem = re.sub(r"\s*【(?:豆瓣评分|公众号|mebook|微信)[^】]*】", "", stem, flags=re.I)
    stem = re.sub(r"[\s_]+own_\d{6,10}$", "", stem, flags=re.I)
    stem = re.sub(r"_+\d{7,10}$", "", stem)
    stem = re.sub(r"\s*\(\s*\)", "", stem)
    stem = re.sub(r"\s+", " ", stem).strip(" _-")
    return f"{stem}{ext}"


def recommend_target_dir(clean_name: str) -> str:
    ext = Path(clean_name).suffix.lower()
    if ext in AV_EXTS:
        return "04_音频视频"
    t = fold_text(clean_name)
    if any(k in t for k in ("府县志", "县志", "府志", "通志", "乡土志", "州志", "厅志", "地方志集成")):
        if "吉林" in t or "奉化" in t or "梨树" in t or "海龙" in t:
            cand = SEAGATE / "02_中图法标准大库/K_历史与地理/各省通志与地方志/吉林通志与府县志"
            if cand.exists():
                return "02_中图法标准大库/K_历史与地理/各省通志与地方志/吉林通志与府县志"
        if "黑龙江" in t:
            cand = SEAGATE / "02_中图法标准大库/K_历史与地理/各省通志与地方志/黑龙江通志与志书"
            if cand.exists():
                return "02_中图法标准大库/K_历史与地理/各省通志与地方志/黑龙江通志与志书"
        return "02_中图法标准大库/K_历史与地理/各省通志与地方志"
    if any(k in t for k in ("地图", "舆图", "地形图")) and any(k in t for k in ("东北", "满洲", "盛京", "奉天", "吉林", "黑龙江")):
        return "02_中图法标准大库/K_历史与地理/东北历史与高清古地图"
    if any(k in t for k in ("哲学", "现象学", "佛教", "喇嘛教", "宗教", "神学", "伦理学", "辩证法", "心智", "禅宗")):
        return "02_中图法标准大库/B_哲学与宗教"
    if any(k in t for k in ("宪法", "法律", "自治制度", "政治学", "外交政策", "国际关系", "治理", "民主", "民族关系的反思")):
        return "02_中图法标准大库/D_政治与法律"
    if any(k in t for k in ("经济", "商业", "金融", "贸易", "公司", "企业", "晋商", "鲁商", "资本主义", "财政")):
        return "02_中图法标准大库/F_经济与商业"
    if any(k in t for k in ("小说", "文学", "诗集", "散文", "随笔", "回忆录", "人生回忆", "童话", "传记")):
        return "02_中图法标准大库/I_文学与传记"
    if any(k in t for k in ("美术", "绘画", "雕塑", "建筑艺术", "设计史", "书法")):
        return "02_中图法标准大库/J_艺术"
    if any(k in t for k in ("植物", "动物", "生物学", "物种", "鸟类", "昆虫")):
        return "02_中图法标准大库/Q_生物科学"
    if any(k in t for k in ("人工智能", "机器学习", "算法", "编程", "计算机", "大模型", "python")):
        return "02_中图法标准大库/TP_自动化与计算机"
    if any(k in t for k in ("词典", "字典", "语法", "藏语", "方言", "百科", "遥感", "矿产")):
        return "02_中图法标准大库/Z_综合与通识"
    return "02_中图法标准大库/K_历史与地理"


def _read_storage_status(seagate: Path, kindle: Path, excel: Path):
    mounted = volume_is_mounted(seagate)
    disk = {"mounted": mounted, "path": str(seagate), "total_gb": 0, "used_gb": 0, "free_gb": 0}
    targets = dict(STANDARD_TARGETS)
    if mounted:
        try:
            usage = shutil.disk_usage(seagate)
            disk.update(total_gb=round(usage.total / (1024**3), 1),
                        used_gb=round(usage.used / (1024**3), 1), free_gb=round(usage.free / (1024**3), 1))
            for top in ("02_中图法标准大库", "03_大套书与丛书"):
                base = seagate / top
                if base.is_symlink() or not base.is_dir():
                    continue
                for sub in sorted(base.iterdir()):
                    if not sub.name.startswith(".") and not sub.is_symlink() and sub.is_dir():
                        rel = str(sub.relative_to(seagate))
                        targets.setdefault(rel, rel)
        except OSError:
            disk["mounted"] = volume_is_mounted(seagate)
    try:
        modified = datetime.fromtimestamp(excel.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
    except OSError:
        modified = ""
    hardware = {
        "seagate": {**disk, "label": DRIVE_LABEL},
        "kindle": {"mounted": volume_is_mounted(kindle), "path": str(kindle)},
        "excel": {"exists": bool(modified), "path": str(excel), "updated_at": modified},
    }
    return hardware, [{"path": path, "label": label} for path, label in targets.items()]


def _recheck_storage(previous):
    global _storage_cache, _storage_rechecking
    try:
        paths = previous[0]
        details = _read_storage_status(*paths)
        with _storage_lock:
            if _storage_cache is previous:
                _storage_cache = paths, monotonic(), details
    finally:
        with _storage_lock:
            _storage_rechecking = False


def _storage_status():
    global _storage_cache, _storage_rechecking
    paths = SEAGATE, KINDLE_VOL, EXCEL_PATH
    with _storage_lock:
        if _storage_cache is None or _storage_cache[0] != paths:
            _storage_cache = paths, monotonic(), _read_storage_status(*paths)
        elif not _storage_rechecking and monotonic() - _storage_cache[1] >= 5.0:
            _storage_rechecking = True
            threading.Thread(target=_recheck_storage, args=(_storage_cache,), daemon=True).start()
        return _storage_cache[2]


@lru_cache(maxsize=1)
def _cached_rules_doc(path, device, inode, mtime_ns, size):
    # The file identity and metadata are the cache key for edits outside the console.
    return rc.load_rules_doc()


def _status_rules_doc():
    info = RULES_PATH.stat()
    return _cached_rules_doc(RULES_PATH, info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size)


def api_status() -> dict:
    index = get_catalog_index()
    md_map, md_count = get_md_index()
    md_paths, _ = index.md_matches(md_map)
    hardware, targets = _storage_status()
    rules = _status_rules_doc().get("tags", {})
    tags_by_dim = {}
    for name, cfg in rules.items():
        dim = cfg.get("dimension", "其他标签")
        tags_by_dim.setdefault(dim, []).append({"name": name, "count": index.tag_counts[name], "dimension": dim})
    tag_counts = dict(index.tag_counts.most_common())
    for name, count in tag_counts.items():
        if name not in rules:
            dim = "自定义与手工标签"
            tags_by_dim.setdefault(dim, []).append({"name": name, "count": count, "dimension": dim})
    return {
        "hardware": {
            **hardware,
            "md_vault": {"exists": MD_VAULT.is_dir(), "path": str(MD_VAULT), "count": md_count},
        },
        "stats": {
            "total_books": len(index.books),
            "total_gb": round(index.total_mb / 1024.0, 2),
            "hdd_books": index.node_counts["HDD"],
            "ali_books": index.node_counts["阿里云盘"],
            "quark_books": index.node_counts["夸克与百度"],
            "tier1_books": index.tier1_count,
            "starred_books": len(index.facets.get(("starred", True), ())),
            "untagged_books": len(index.facets.get(("untagged", True), ())),
            "md_matched_books": len(md_paths),
            "reading_status": dict(index.status_counts),
        },
        "categories": index.categories,
        "formats": index.formats,
        "tags_by_dimension": tags_by_dim,
        "all_tag_counts": tag_counts,
        "targets": targets,
    }


def api_search_books(params: dict) -> dict:
    def value(name, default=""):
        return (params.get(name, [default])[0] or default).strip()

    def number(name, default):
        try:
            return int(value(name, str(default)))
        except ValueError:
            return default

    def tags(name):
        return tuple(sorted({fold_text(tag.strip()) for tag in value(name).split(",") if tag.strip()}))

    index = get_catalog_index()
    md_map, _ = get_md_index()
    md_paths, md_indices = index.md_matches(md_map)
    node = value("node", "all")
    categories = value("category"), value("sub_category")
    facets = tuple((key, val) for key, val in (
        ("node", node if node not in {"all", "MD"} else ""),
        ("category", categories[0]), ("sub_category", categories[1]),
        ("format", value("format").lower()), ("reading_status", value("reading_status")),
        ("starred", value("starred") == "1"), ("untagged", value("untagged") == "1"),
    ) if val)
    positive = []
    negative = []
    for token in value("q").split():
        if token.startswith("-") and len(token) > 1:
            negative.append(fold_text(token[1:]))
        else:
            positive.append(fold_text(token))

    matches, size_mb = index.find(
        value("sort", "title_asc"), facets, tags("include_tags"), tags("exclude_tags"),
        value("tag_mode", "and").lower(), tuple(positive), tuple(negative), md_indices if node == "MD" else None,
    )
    page_size = min(200, max(10, number("page_size", 50)))
    total = len(matches)
    total_pages = max(1, (total + page_size - 1) // page_size)
    page = min(total_pages, max(1, number("page", 1)))
    start = (page - 1) * page_size
    mounted = volume_is_mounted(SEAGATE)
    items = [{
        **index.books[i],
        "has_md": i in md_paths,
        "md_path": md_paths.get(i, ""),
        "online": mounted and index.books[i]["node"] == "HDD",
    } for i in matches[start:start + page_size]]
    return {
        "total": total,
        "total_size_mb": round(size_mb, 2),
        "total_size_gb": round(size_mb / 1024.0, 2),
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
        "items": items,
    }


def api_book_action(body: dict) -> dict:
    action = body.get("action", "")
    rel_path = body.get("rel_path", "")

    try:
        if action == "pick_folder":
            if sys.platform == "darwin":
                res = subprocess.run(
                    ["osascript", "-e", 'POSIX path of (choose folder with prompt "选择待扫描入库的电子书文件夹：")'],
                    capture_output=True,
                    text=True,
                )
                if res.returncode != 0:
                    return {"ok": False, "cancelled": True, "message": "已取消选择"}
                return {"ok": True, "path": res.stdout.strip()}
            try:
                import tkinter as tk
                from tkinter import filedialog
                root = tk.Tk()
                root.withdraw()
                root.attributes("-topmost", True)
                chosen = filedialog.askdirectory(title="选择待扫描入库的电子书文件夹")
                root.destroy()
                if not chosen:
                    return {"ok": False, "cancelled": True, "message": "已取消选择"}
                return {"ok": True, "path": chosen}
            except Exception as exc:
                return {"ok": False, "message": f"无法打开图形选择器，请直接粘贴文件夹路径：{exc}"}

        if action == "open_special":
            target = body.get("target", "")
            mapping = {
                "seagate": SEAGATE,
                "md_vault": MD_VAULT,
                "cards": CARDS_DIR,
                "excel": EXCEL_PATH,
                "downloads": DEFAULT_DOWNLOADS,
                "quarantine": QUARANTINE_DIR,
            }
            path = mapping.get(target)
            if path is None:
                raise FilePolicyError("未知目标")
            if target in {"seagate", "quarantine"}:
                volume_identity(SEAGATE)
            if target == "quarantine":
                path = checked_path(SEAGATE, QUARANTINE_DIR.name, kind="directory")
            if target == "cards":
                path.mkdir(parents=True, exist_ok=True)
            if not path.exists() or path.is_symlink():
                raise FilePolicyError(f"目标路径不存在或为软链接：{path}")
            _open_system_path(path)
            return {"ok": True, "message": f"已打开 {path.name}"}

        if action in {"open_md", "reveal_md"}:
            path = Path(body.get("md_path") or "")
            if not path.is_relative_to(MD_VAULT) or path.suffix.lower() != ".md":
                raise FilePolicyError("Markdown 文件须位于指定冷库")
            path = checked_path(MD_VAULT, path.relative_to(MD_VAULT), kind="file")
            _open_system_path(path, reveal=(action == "reveal_md"))
            return {"ok": True, "message": f"{'已定位' if action == 'reveal_md' else '已打开'} Markdown：{path.name}"}

        if action == "create_card":
            return _create_obsidian_card(body)

        if action not in {"open", "reveal", "convert_md", "send_kindle", "quarantine", "ocr_title"}:
            raise FilePolicyError(f"未知操作：{action}")

        identity = volume_identity(SEAGATE)
        path = checked_path(SEAGATE, rel_path, kind="file")

        if action in {"open", "reveal"}:
            if action == "open" and path.suffix.lower() not in _OPEN_EXTS:
                raise FilePolicyError("此格式请先定位文件再打开")
            _require_same_volume(SEAGATE, identity)
            _open_system_path(path, reveal=(action == "reveal"))
            return {"ok": True, "message": f"{'已定位' if action == 'reveal' else '正在打开'}《{path.name}》"}

        if action == "ocr_title":
            import ocr_helper
            return ocr_helper.extract_pdf_title_hint(path, max_pages=3)

        if action == "convert_md":
            return _convert_md(path, body.get("tags", []), identity)

        if action == "send_kindle":
            kindle_identity = volume_identity(KINDLE_VOL)
            if path.suffix.lower() not in {".mobi", ".azw3", ".azw", ".kfx", ".pdf", ".txt"}:
                raise FilePolicyError(f"Kindle 投递不支持 {path.suffix} 格式")
            dest = str(Path("documents") / exfat_component(path.name))
            stage, _ = stage_copy(SEAGATE, rel_path, KINDLE_VOL, dest, create_parent=True)
            try:
                _require_same_volume(KINDLE_VOL, kindle_identity)
                _require_same_volume(SEAGATE, identity)
                move_file(KINDLE_VOL, stage, KINDLE_VOL, dest)
            finally:
                remove_stage(KINDLE_VOL, stage)
            return {"ok": True, "message": f"已投递至 Kindle：{path.name}"}

        with _catalog_mutation_lock, closing(get_db()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            _require_same_volume(SEAGATE, identity)
            if not conn.execute("SELECT 1 FROM books WHERE rel_path = ? AND nodes = 'HDD'", (rel_path,)).fetchone():
                raise FilePolicyError("未找到可移入隔离区的书目")
            dest = _quarantine_destination(path.name)
            conn.execute("DELETE FROM books WHERE rel_path = ? AND nodes = 'HDD'", (rel_path,))
            _move_and_commit(conn, rel_path, dest)
        return {"ok": True, "rel_path": dest, "message": f"已移入隔离区：{dest}"}
    except (FilePolicyError, OSError) as exc:
        return _failure(exc)


def _convert_md(path: Path, tags: list, identity: tuple[int, int]) -> dict:
    if path.suffix.lower() not in {".epub", ".pdf", ".txt", ".html", ".htm", ".mobi", ".prc", ".azw"}:
        raise FilePolicyError(f"当前格式 ({path.suffix}) 暂不支持自动转 Markdown")
    if not CONVERT_SCRIPT.is_file():
        raise FilePolicyError(f"找不到转换引擎：{CONVERT_SCRIPT}")
    folder = "01 专题精选MD" if any(t in topic_tags(rc.load_rules()) for t in tags) else "02 中图法标准大库"
    relative = str(Path(folder) / f"{path.stem}.md")
    with _conversion_lock:
        try:
            out_path = checked_path(MD_VAULT, relative, kind="file")
        except FileNotFoundError:
            pass
        else:
            return {"ok": True, "md_path": str(out_path), "message": f"已找到现有 Markdown：{out_path.name}"}
        if not SCRATCH_DIR.is_dir() or SCRATCH_DIR.is_symlink():
            raise FilePolicyError(f"本地临时目录不可用：{SCRATCH_DIR}")
        with tempfile.TemporaryDirectory(prefix="library-md-", dir=SCRATCH_DIR) as temporary:
            work_dir = Path(temporary)
            out = work_dir / "converted.md"
            res = subprocess.run(
                [sys.executable, str(CONVERT_SCRIPT), str(path), "-o", str(out)],
                capture_output=True,
                text=True,
                cwd=work_dir,
                env={**os.environ, "TMPDIR": temporary},
            )
            if res.returncode != 0 or not out.is_file() or out.stat().st_size == 0:
                err = (res.stderr or res.stdout or "未生成有效 Markdown").strip()[-400:]
                return {"ok": False, "message": f"转换失败：{err}"}
            _require_same_volume(SEAGATE, identity)
            stage, _ = stage_copy(work_dir, out.name, MD_VAULT, relative, create_parent=True)
            try:
                move_file(MD_VAULT, stage, MD_VAULT, relative)
            finally:
                remove_stage(MD_VAULT, stage)
        out_path = checked_path(MD_VAULT, relative, kind="file")
        get_md_index(force=True)
        size_kb = round(out_path.stat().st_size / 1024, 1)
        return {"ok": True, "md_path": str(out_path),
                "message": f"已转存至冷库 MD ({size_kb} KB)：{out_path.name}"}


def api_book_annotate(body: dict) -> dict:
    book_id = int(body["id"])
    with _catalog_mutation_lock, closing(get_db()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT id, title, formats, rel_path, nodes FROM books WHERE id = ?", (book_id,)).fetchone()
        if not row:
            return {"ok": False, "message": "未找到该书记录"}
        rel_path = row["rel_path"] or ""
        ann_key = rc.annotation_key(row["nodes"], rel_path)
        previous = conn.execute(
            "SELECT starred, reading_status, custom_tags, excluded_tags, notes FROM book_annotations "
            "WHERE rel_path IN (?, ?) ORDER BY CASE WHEN rel_path = ? THEN 0 ELSE 1 END LIMIT 1",
            (ann_key, rel_path, ann_key),
        ).fetchone()
        previous = dict(previous) if previous else {}
        starred = bool(body.get("starred", previous.get("starred")))
        reading_status = (body.get("reading_status", previous.get("reading_status")) or "").strip()
        custom_tags = rc.split_tags(body.get("custom_tags", previous.get("custom_tags")))
        excluded_tags = rc.split_tags(body.get("excluded_tags", previous.get("excluded_tags")))
        added = rc.split_tags(body.get("add_tags"))
        if added:
            seen = {fold_text(tag) for tag in custom_tags}
            for tag in added:
                normalized = fold_text(tag)
                if normalized and normalized not in seen:
                    custom_tags.append(tag)
                    seen.add(normalized)
            restored = {fold_text(tag) for tag in added}
            excluded_tags = [tag for tag in excluded_tags if fold_text(tag) not in restored]
        notes = (body.get("notes", previous.get("notes")) or "").strip()
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        conn.execute(
            """
            INSERT INTO book_annotations (rel_path, starred, reading_status, custom_tags, excluded_tags, notes, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(rel_path) DO UPDATE SET
                starred = excluded.starred,
                reading_status = excluded.reading_status,
                custom_tags = excluded.custom_tags,
                excluded_tags = excluded.excluded_tags,
                notes = excluded.notes,
                updated_at = excluded.updated_at
            """,
            (ann_key, int(starred), reading_status, ", ".join(custom_tags), ", ".join(excluded_tags), notes, now),
        )
        rules = rc.load_rules()
        fname = rc.book_filename(row["title"], row["formats"])
        ann_obj = {"custom_tags": custom_tags, "excluded_tags": set(excluded_tags)}
        new_tags = rc.compute_tags(fname, rel_path, rules, ann_obj)
        tier = _book_tier(new_tags, rules)
        conn.execute("UPDATE books SET tags = ?, tier = ?, updated_at = ? WHERE id = ?",
                     (", ".join(new_tags), tier, now, book_id))
    return {
        "ok": True, "tags": new_tags, "starred": starred, "reading_status": reading_status,
        "custom_tags": custom_tags, "excluded_tags": excluded_tags, "notes": notes,
        "message": "书目批注与标签已保存",
    }


def _book_tier(tags: list[str], rules: dict) -> int:
    return 1 if topic_tags(rules).intersection(tags) else 2


def _tags_at_path(conn, name: str, relative: str, rules: dict) -> list[str]:
    ann = conn.execute("SELECT custom_tags, excluded_tags FROM book_annotations WHERE rel_path = ?",
                       (relative,)).fetchone()
    annotation = {"custom_tags": rc.split_tags(ann["custom_tags"]),
                  "excluded_tags": set(rc.split_tags(ann["excluded_tags"]))} if ann else None
    return rc.compute_tags(name, relative, rules, annotation)


def _category_for_path(relative: str) -> tuple[str, str]:
    parts = relative_parts(relative)
    return parts[0], parts[1] if len(parts) > 2 else ""


def api_book_relocate(body: dict) -> dict:
    book_id = int(body["id"])
    try:
        identity = volume_identity(SEAGATE)
        raw_target = (body.get("target_dir") or "").strip()
        with _catalog_mutation_lock, closing(get_db()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
            if not row or row["nodes"] != "HDD":
                raise FilePolicyError("仅支持移动硬盘物理书目的重命名与移库")
            old_rel = row["rel_path"]
            if body.get("expected_rel_path", old_rel) != old_rel:
                raise FilePolicyError("书目路径已经变化，请刷新后重试")
            old_path = checked_path(SEAGATE, old_rel, kind="file")
            new_stem = (body["new_title"] if "new_title" in body else old_path.stem).strip()
            if not new_stem:
                raise FilePolicyError("书名不能为空")
            destination = _target_dir(raw_target) if raw_target else str(Path(old_rel).parent)
            new_name = exfat_component(f"{new_stem}{old_path.suffix}")
            new_rel = str(Path(destination) / new_name)
            if new_rel == old_rel:
                return {"ok": True, "rel_path": old_rel, "message": "文件名与目录未发生变化"}
            if conn.execute("SELECT 1 FROM books WHERE rel_path = ? AND nodes = 'HDD'", (new_rel,)).fetchone():
                raise FilePolicyError(f"目标已有书目：{new_rel}")
            _migrate_annotation(conn, old_rel, new_rel)
            rules = rc.load_rules()
            new_tags = _tags_at_path(conn, new_name, new_rel, rules)
            pcat, scat = _category_for_path(new_rel)
            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            conn.execute(
                """UPDATE books SET title = ?, primary_category = ?, sub_category = ?,
                   rel_path = ?, tags = ?, tier = ?, updated_at = ? WHERE id = ?""",
                (new_stem, pcat, scat, new_rel, ", ".join(new_tags), _book_tier(new_tags, rules), now, book_id),
            )
            _require_same_volume(SEAGATE, identity)
            _move_and_commit(conn, old_rel, new_rel)
        return {
            "ok": True, "title": new_stem, "rel_path": new_rel, "primary_category": pcat,
            "sub_category": scat, "tags": new_tags, "message": f"已更新物理文件至：{new_rel}",
        }
    except (FilePolicyError, OSError) as exc:
        return _failure(exc)


def api_ingest_scan(body: dict) -> dict:
    raw = (body.get("source_dir") or str(DEFAULT_DOWNLOADS)).strip()
    try:
        source_root, exact = _source_scope(raw)
        src_dir = exact or source_root
        candidates = []
        if exact is not None:
            _intake_relative(source_root, exact, str(exact))
            candidates.append(exact)
        else:
            def raise_scan_error(exc):
                raise exc

            for root, dirs, files in os.walk(source_root, onerror=raise_scan_error):
                dirs[:] = sorted(d for d in dirs if not d.startswith(".") and not d.endswith(".app")
                                 and not (Path(root) / d).is_symlink())
                for name in sorted(files):
                    if name.startswith("."):
                        continue
                    path = Path(root) / name
                    if path.suffix.lower() in INGEST_EXTS and not path.is_symlink():
                        candidates.append(path)
    except (FilePolicyError, OSError) as exc:
        return _failure(exc)

    index = get_catalog_index()

    rules = rc.load_rules()
    seen_in_batch = {}
    items = []

    for idx, fp in enumerate(candidates):
        try:
            relative = _intake_relative(source_root, exact, str(fp))
            stamp = file_stamp((source_root / relative).lstat())
        except (FilePolicyError, OSError):
            continue
        sz_mb = round(stamp[2] / (1024 * 1024), 2)
        clean_name = clean_book_filename(fp.name)
        title = Path(clean_name).stem
        fingerprint = duplicate_key(title)
        dup_reason = ""
        dup_match = None
        existing = index.edition_items(title)
        if existing:
            match = next((item for item in existing if item["node"] == "HDD"), existing[0])
            dup_reason = "馆藏已有同书名与卷册的候选副本"
            dup_match = {key: match[key] for key in ("title", "rel_path", "size_mb", "node")}
        elif fingerprint[0] in seen_in_batch:
            prev = seen_in_batch[fingerprint[0]]
            dup_reason = f"与本批《{prev['title']}》疑似重复"
            dup_match = prev
        if fingerprint[0]:
            seen_in_batch.setdefault(fingerprint[0], {
                "title": clean_name, "rel_path": str(fp), "size_mb": sz_mb, "node": "本批待入库",
            })

        target_dir = recommend_target_dir(clean_name)
        fake_rel = f"{target_dir}/{clean_name}"
        pred_tags = rc.compute_tags(clean_name, fake_rel, rules)

        items.append({
            "idx": idx,
            "src_path": str(fp),
            "source_stamp": [str(value) for value in stamp],
            "orig_name": fp.name,
            "rel_from_source": str(fp.relative_to(src_dir)) if src_dir.is_dir() else fp.name,
            "clean_name": clean_name,
            "ext": fp.suffix.lower(),
            "size_mb": sz_mb,
            "target_dir": target_dir,
            "predicted_tags": pred_tags,
            "is_duplicate": bool(dup_reason),
            "dup_reason": dup_reason,
            "dup_match": dup_match,
            "selected": not bool(dup_reason),
        })

    dup_cnt = sum(1 for x in items if x["is_duplicate"])
    return {
        "ok": True,
        "source_dir": str(src_dir),
        "total": len(items),
        "new_count": len(items) - dup_cnt,
        "dup_count": dup_cnt,
        "items": items,
    }


def _commit_ingested(conn, source_rel: str | None, destination: str, size_mb: float, rules: dict) -> None:
    if conn.execute("SELECT 1 FROM books WHERE rel_path = ? AND nodes = 'HDD'", (destination,)).fetchone():
        raise FilePolicyError(f"目标已有书目：{destination}")
    if source_rel:
        _migrate_annotation(conn, source_rel, destination)
    path = Path(destination)
    if path.parts[0] == "04_音频视频" and not source_rel:
        return
    pcat, scat = _category_for_path(destination)
    tags = _tags_at_path(conn, path.name, destination, rules)
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    data = (path.stem, pcat, scat, _book_tier(tags, rules), path.suffix.lower().lstrip("."),
            size_mb, now, ", ".join(tags), destination)
    old = conn.execute("SELECT id FROM books WHERE rel_path = ? AND nodes = 'HDD'", (source_rel,)).fetchone()
    if old:
        conn.execute(
            """UPDATE books SET title = ?, primary_category = ?, sub_category = ?, tier = ?, formats = ?,
               size_mb = ?, updated_at = ?, tags = ?, rel_path = ? WHERE id = ?""",
            (*data, old["id"]),
        )
    elif path.parts[0] != "04_音频视频":
        conn.execute(
            """INSERT INTO books
               (title, primary_category, sub_category, tier, formats, size_mb, updated_at, tags, rel_path, nodes, added_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'HDD', ?)""",
            (*data, now),
        )


def api_ingest_execute(body: dict) -> dict:
    try:
        identity = volume_identity(SEAGATE)
        source_root, exact = _source_scope(body.get("source_dir") or str(DEFAULT_DOWNLOADS))
    except (FilePolicyError, OSError) as exc:
        return _failure(exc)
    items = body.get("items", [])
    if not isinstance(items, list) or not all(isinstance(it, dict) for it in items):
        return {"ok": False, "message": "入库清单格式无效"}
    quarantine_skipped = bool(body.get("quarantine_skipped_dups", body.get("delete_skipped_dups", False)))
    move_originals = body.get("move_originals") is True
    sync_excel = bool(body.get("sync_excel"))
    moved = []
    quarantined = []
    errors = []
    with _catalog_mutation_lock:
        for it in items:
            selected = bool(it.get("selected"))
            quarantine = not selected and quarantine_skipped and bool(it.get("is_duplicate"))
            if not (selected or quarantine):
                continue
            raw_source = it.get("src_path", "")
            display_name = Path(raw_source).name if isinstance(raw_source, str) else "来源"
            try:
                _require_same_volume(SEAGATE, identity)
                relative = _intake_relative(source_root, exact, raw_source)
                stamp = file_stamp((source_root / relative).lstat())
                if it.get("source_stamp") != [str(value) for value in stamp]:
                    raise FilePolicyError("源文件已变化，请重新扫描")
                source_rel = None
                source_path = source_root / relative
                seagate_root = SEAGATE.resolve()
                if _within(source_path, seagate_root):
                    source_rel = str(Path(*source_path.parts[len(seagate_root.parts):]))
                    if relative_parts(source_rel)[0].casefold() != _INBOX_DIR.casefold():
                        raise FilePolicyError("同卷来源必须位于待编目目录")
                if quarantine:
                    destination = _quarantine_destination(display_name)
                else:
                    name = (it.get("clean_name") or display_name).strip()
                    if not Path(name).suffix:
                        name += Path(display_name).suffix.lower()
                    if Path(name).suffix.lower() not in INGEST_EXTS:
                        raise FilePolicyError("目标扩展名不是受支持的馆藏格式")
                    target = _target_dir(it.get("target_dir") or "02_中图法标准大库/K_历史与地理")
                    destination = str(Path(target) / exfat_component(name))
                move_source = move_originals or quarantine
                catalog_source = source_rel if move_source else None
                stage = None
                if not catalog_source:
                    stage, copied_stamp = stage_copy(source_root, relative, SEAGATE, destination, create_parent=True)
                try:
                    if stage and copied_stamp != stamp:
                        raise FilePolicyError("复制前源文件已变化，请重新扫描")
                    with closing(get_db()) as conn, conn:
                        conn.execute("BEGIN IMMEDIATE")
                        if quarantine:
                            if source_rel:
                                conn.execute("DELETE FROM books WHERE rel_path = ? AND nodes = 'HDD'", (source_rel,))
                        else:
                            _commit_ingested(conn, catalog_source, destination, round(stamp[2] / (1024 * 1024), 2),
                                             rc.load_rules())
                        _require_same_volume(SEAGATE, identity)
                        if source_rel and file_stamp((SEAGATE / source_rel).lstat()) != stamp:
                            raise FilePolicyError("源文件已变化，请重新扫描")
                        _move_and_commit(conn, catalog_source or stage, destination)
                finally:
                    if stage:
                        remove_stage(SEAGATE, stage)
                (quarantined if quarantine else moved).append(destination)
                if move_source and not source_rel:
                    try:
                        _require_same_volume(SEAGATE, identity)
                        retire_intake_source(source_root, relative, stamp)
                    except (FilePolicyError, OSError) as exc:
                        errors.append(f"{display_name}：目标已保存，源文件保留。{exc}")
            except (OSError, ValueError, TypeError, AttributeError, sqlite3.Error, RuntimeError) as exc:
                errors.append(f"{display_name}：{exc}")
        excel_synced = False
        if sync_excel and (moved or quarantined):
            try:
                refreshed = api_catalog_refresh({"mode": "full"})
                excel_synced = refreshed["ok"] and refreshed.get("stats", {}).get("excel_synced", False)
                if not excel_synced:
                    errors.append(refreshed["message"])
            except (OSError, ValueError, sqlite3.Error) as exc:
                errors.append(f"Excel 同步失败：{exc}")

    message = f"成功归档 {len(moved)} 个文件"
    if quarantined:
        message += f"，已隔离 {len(quarantined)} 个疑似重复文件"
    if errors and not (moved or quarantined):
        message = errors[0]
    return {
        "ok": bool(moved or quarantined) or not errors,
        "moved_count": len(moved), "quarantined_dup_count": len(quarantined), "deleted_dup_count": 0,
        "excel_synced": excel_synced, "errors": errors, "message": message,
    }


def _create_obsidian_card(body: dict) -> dict:
    title = (body.get("title") or "").strip()
    if not title:
        raise FilePolicyError("书名不能为空")
    rel_path = (body.get("rel_path") or "").strip()
    md_path = (body.get("md_path") or "").strip()
    fmt = (body.get("format") or "").strip()
    reading_status = (body.get("reading_status") or "").strip()
    notes = (body.get("notes") or "").strip()
    tags = [str(t).strip() for t in (body.get("tags") or []) if str(t).strip()]
    safe_name = re.sub(r'[<>:"/\\|?*]+', " ", title).strip(" .")[:120]
    card_name = f"书摘-{safe_name}.md"
    CARDS_DIR.mkdir(parents=True, exist_ok=True)
    card_path = CARDS_DIR / card_name
    if card_path.exists():
        _open_system_path(card_path)
        return {"ok": True, "card_path": str(card_path), "message": f"读书卡片已存在并为你打开：{card_name}"}
    yaml_tags = "\n".join(f"  - {t}" for t in (["读书卡片", *tags]))
    status_label = {"want": "待读", "reading": "在读", "done": "已读"}.get(reading_status, "未标记")
    now = datetime.now().strftime("%Y-%m-%d")
    content = (
        "---\n"
        f"title: \"{title.replace(chr(34), chr(39))}\"\n"
        f"created: {now}\n"
        f"format: \"{fmt}\"\n"
        f"status: \"{status_label}\"\n"
        f"source_path: \"{rel_path}\"\n"
        f"md_path: \"{md_path}\"\n"
        "tags:\n"
        f"{yaml_tags}\n"
        "---\n\n"
        f"# 书摘：{title}\n\n"
        "## 1. 核心论点 (Core Thesis)\n"
        f"{notes if notes else '- '}\n\n"
        "## 2. 研究路径与论证结构 (Methodology & Structure)\n"
        "- \n\n"
        "## 3. 可用事实、数据与生动表达 (Facts & Expressions)\n"
        "- \n\n"
        "## 4. 写作借用场景 / 关联主题\n"
        "- \n\n"
        "## 5. 精选原文摘录 (Original Excerpts)\n"
        "> \n"
    )
    card_path.write_text(content, encoding="utf-8")
    _open_system_path(card_path)
    return {"ok": True, "card_path": str(card_path), "message": f"已生成 Obsidian 读书卡片：{card_name}"}


def api_get_tag_presets() -> dict:
    presets = []
    if PRESETS_DIR.is_dir():
        for fp in sorted(PRESETS_DIR.glob("*.json")):
            try:
                doc = json.loads(fp.read_text(encoding="utf-8"))
                tags = doc.get("tags", {})
                presets.append({
                    "id": fp.stem,
                    "name": doc.get("preset_name", fp.stem),
                    "description": doc.get("description", ""),
                    "tag_count": len(tags),
                    "tag_names": list(tags.keys()),
                })
            except (OSError, json.JSONDecodeError):
                continue
    return {"ok": True, "presets": presets}


def api_apply_tag_preset(body: dict) -> dict:
    preset_id = (body.get("preset_id") or "").strip()
    mode = (body.get("mode") or "merge").strip()
    if mode not in {"merge", "replace"}:
        return {"ok": False, "message": "无效的应用模式"}
    if not preset_id or "/" in preset_id or "\\" in preset_id or ".." in preset_id:
        return {"ok": False, "message": "无效的预设名称"}
    fp = PRESETS_DIR / f"{preset_id}.json"
    if not fp.is_file():
        return {"ok": False, "message": f"找不到预设文件：{preset_id}"}
    preset_doc = json.loads(fp.read_text(encoding="utf-8"))
    preset_tags = preset_doc.get("tags", {})
    if not isinstance(preset_tags, dict) or not preset_tags:
        return {"ok": False, "message": "预设词典内容为空或格式无效"}
    with _catalog_mutation_lock:
        old = RULES_PATH.read_bytes()
        doc = json.loads(old)
        current_tags = doc.get("tags", {})
        if mode == "replace":
            merged = dict(preset_tags)
        else:
            merged = dict(current_tags)
            for tname, cfg in preset_tags.items():
                if tname not in merged:
                    merged[tname] = cfg
                else:
                    # Merge keyword lists while preserving user additions
                    for field in ("keywords", "path_keywords", "exclude_keywords"):
                        existing = list(merged[tname].get(field, []))
                        for w in cfg.get(field, []):
                            if w not in existing:
                                existing.append(w)
                        merged[tname][field] = existing
        doc["tags"] = merged
        doc["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        _replace_local_file(RULES_PATH.with_name("tag_rules.backup.json"), old)
        _replace_local_file(RULES_PATH, (json.dumps(doc, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
        try:
            stats = rc.recompute_db_tags_only()
        except BaseException:
            _replace_local_file(RULES_PATH, old)
            raise
    action_label = "整体切换为" if mode == "replace" else "已合并追加"
    return {
        "ok": True,
        "updated_books": stats["updated"],
        "tag_counts": stats["tag_counts"],
        "message": f"{action_label}「{preset_doc.get('preset_name', preset_id)}」，共 {len(merged)} 个标签并重算 {stats['updated']} 册",
    }


def api_import_tag_rules(body: dict) -> dict:
    tags = body.get("tags")
    mode = (body.get("mode") or "merge").strip()
    if mode not in {"merge", "replace"}:
        return {"ok": False, "message": "无效的导入模式"}
    if not isinstance(tags, dict) or not tags:
        return {"ok": False, "message": "导入的 JSON 中缺少有效的 tags 对象"}
    with _catalog_mutation_lock:
        old = RULES_PATH.read_bytes()
        doc = json.loads(old)
        merged = dict(tags) if mode == "replace" else {**doc.get("tags", {}), **tags}
        return api_save_tag_rules({"tags": merged})


def api_get_tag_rules() -> dict:
    return {"ok": True, "doc": _status_rules_doc(), "counts": dict(get_catalog_index().tag_counts)}


def api_preview_tag_rule(body: dict) -> dict:
    tag_name = (body.get("tag_name") or "").strip()
    keywords = [k.strip() for k in body.get("keywords", []) if str(k).strip()]
    path_keywords = [k.strip() for k in body.get("path_keywords", []) if str(k).strip()]
    exclude_keywords = [k.strip() for k in body.get("exclude_keywords", []) if str(k).strip()]

    temp_rule = {
        tag_name or "预览": {
            "keywords": keywords,
            "path_keywords": path_keywords,
            "exclude_keywords": exclude_keywords,
        }
    }

    rows = get_catalog_index().books

    hits = []
    added = []
    removed = []

    for r in rows:
        fmt = r["format"]
        fname = f"{r['title']}.{fmt}" if fmt and not fmt.startswith("(") else r["title"]
        rel = r["rel_path"]
        old_has = tag_name in r["tags"]
        new_has = bool(rc.compute_tags(fname, rel, temp_rule))
        if new_has:
            hits.append({"id": r["id"], "title": r["title"], "rel_path": rel})
            if not old_has:
                added.append({"id": r["id"], "title": r["title"], "rel_path": rel})
        elif old_has:
            removed.append({"id": r["id"], "title": r["title"], "rel_path": rel})

    return {
        "ok": True,
        "hit_count": len(hits),
        "added_count": len(added),
        "removed_count": len(removed),
        "sample_hits": hits[:120],
        "added": added[:60],
        "removed": removed[:60],
    }


def _replace_local_file(path: Path, data: bytes) -> None:
    with tempfile.NamedTemporaryFile(mode="wb", dir=path.parent, prefix=f".{path.name}.", delete=False) as temp:
        temp_path = Path(temp.name)
        try:
            temp.write(data)
            temp.flush()
            os.fsync(temp.fileno())
            if path.exists():
                os.chmod(temp_path, path.stat().st_mode & 0o777)
            temp.close()
            os.replace(temp_path, path)
        finally:
            temp_path.unlink(missing_ok=True)


def api_save_tag_rules(body: dict) -> dict:
    tags = body.get("tags")
    if not isinstance(tags, dict) or not tags:
        return {"ok": False, "message": "标签规则格式无效"}
    for tag, config in tags.items():
        if not isinstance(tag, str) or not tag.strip() or "," in tag or not isinstance(config, dict):
            return {"ok": False, "message": "标签名称或配置格式无效"}
        if not isinstance(config.get("dimension", ""), str):
            return {"ok": False, "message": f"标签维度格式无效：{tag}"}
        for field in ("keywords", "path_keywords", "exclude_keywords"):
            values = config.get(field, [])
            if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
                return {"ok": False, "message": f"标签关键词格式无效：{tag}"}
    with _catalog_mutation_lock:
        if RULES_PATH.is_symlink():
            return {"ok": False, "message": "词典路径不能是软链接"}
        old = RULES_PATH.read_bytes()
        doc = json.loads(old)
        doc["tags"] = tags
        doc["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        new = (json.dumps(doc, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        _replace_local_file(RULES_PATH.with_name("tag_rules.backup.json"), old)
        _replace_local_file(RULES_PATH, new)
        try:
            stats = rc.recompute_db_tags_only()
        except BaseException:
            _replace_local_file(RULES_PATH, old)
            raise
    return {
        "ok": True, "updated_books": stats["updated"], "tag_counts": stats["tag_counts"],
        "message": f"词典已保存并重算全库 {stats['updated']} 册书目标签",
    }


def api_audit_duplicates() -> dict:
    index = get_catalog_index()
    groups = []
    reclaim_mb = 0.0
    for (title, author), candidates in index.by_edition.items():
        if len(candidates) < 2:
            continue
        items = [index.books[i] for i in candidates if index.books[i]["node"] == "HDD"]
        if len(items) < 2:
            continue
        items.sort(key=lambda item: -item["size_mb"])
        reclaim_mb += sum(item["size_mb"] for item in items[1:])
        group_key = f"{title} ({author})" if author else title
        groups.append({
            "key": group_key,
            "count": len(items),
            "items": [{key: item[key] for key in ("id", "title", "format", "size_mb", "rel_path", "tags")}
                      for item in items],
        })
    groups.sort(key=lambda group: (-group["count"], -group["items"][0]["size_mb"]))
    return {
        "ok": True,
        "group_count": len(groups),
        "potential_reclaim_mb": round(reclaim_mb, 2),
        "groups": groups[:150],
    }


def api_catalog_refresh(body: dict) -> dict:
    mode = body.get("mode", "full")
    with _catalog_mutation_lock:
        if mode == "tags_only":
            stats = rc.recompute_db_tags_only()
            return {"ok": True, "mode": mode, "stats": stats, "message": f"已重算 {stats['updated']} 册，更新 {stats['changed']} 册标签"}
        if mode != "full":
            return {"ok": False, "message": "未知刷新模式"}
        if not volume_is_mounted(SEAGATE):
            return {"ok": False, "message": "外接硬盘未挂载，可以先使用“仅重算标签”"}

        try:
            import openpyxl  # noqa: F401
            cmd = [sys.executable, "-B", str(APP_DIR / "refresh_catalog.py"), "--json"]
        except ImportError:
            if shutil.which("uv"):
                cmd = ["uv", "run", "--no-project", "--with", "openpyxl", "--python", sys.executable,
                       "python", "-B", str(APP_DIR / "refresh_catalog.py"), "--json"]
            else:
                cmd = [sys.executable, "-B", str(APP_DIR / "refresh_catalog.py"), "--json"]
        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode != 0:
            err = (res.stderr or res.stdout or "刷新失败").strip()
            return {"ok": False, "message": f"刷新失败：{err.splitlines()[-1]}"}
        stats = json.loads(res.stdout.strip())
    message = "移动硬盘扫描完成，SQLite 与桌面 Excel 总表已同步" if stats["excel_synced"] else "移动硬盘扫描完成，已更新 SQLite。未找到现有 Excel 总表"
    if stats["retained_missing_hdd"]:
        message += f"。保留 {stats['retained_missing_hdd']} 条本次未找到的书目"
    return {"ok": True, "mode": mode, "stats": stats, "output": res.stdout.strip(), "message": message}


def api_books_batch(body: dict) -> dict:
    identifiers = body.get("ids")
    if (not isinstance(identifiers, list) or not 1 <= len(identifiers) <= 500 or
            any(type(book_id) is not int or not 0 < book_id < 2**63 for book_id in identifiers)):
        return {"ok": False, "message": "请选择 1 至 500 册有效书目"}
    action = body.get("action")
    if action == "annotate":
        fields = {}
        if "reading_status" in body:
            fields["reading_status"] = body["reading_status"]
            if fields["reading_status"] not in ("", "want", "reading", "done"):
                return {"ok": False, "message": "阅读状态无效"}
        if rc.split_tags(body.get("add_tags")):
            fields["add_tags"] = body["add_tags"]
        if not fields:
            return {"ok": False, "message": "请输入要追加的标签或选择阅读状态"}
        operation = api_book_annotate
    elif action == "relocate":
        fields = {"target_dir": _target_dir(body.get("target_dir", ""))}
        operation = api_book_relocate
    else:
        return {"ok": False, "message": "未知批量操作"}

    updated = []
    failures = []
    with _catalog_mutation_lock:
        for book_id in dict.fromkeys(identifiers):
            try:
                result = operation({"id": book_id, **fields})
                if result["ok"]:
                    updated.append(book_id)
                else:
                    failures.append({"id": book_id, "message": result["message"]})
            except (OSError, sqlite3.Error, ValueError, RuntimeError) as exc:
                failures.append({"id": book_id, "message": str(exc)})
    message = f"已处理 {len(updated)} 册"
    if failures:
        message += f"，{len(failures)} 册未完成"
    return {"ok": True, "updated_ids": updated, "failures": failures, "message": message}


BACKGROUND_ROUTES = {
    "/api/books/batch": api_books_batch,
    "/api/ingest/scan": api_ingest_scan,
    "/api/ingest/execute": api_ingest_execute,
    "/api/catalog/refresh": api_catalog_refresh,
    "/api/tags/save": api_save_tag_rules,
    "/api/tags/apply_preset": api_apply_tag_preset,
    "/api/tags/import": api_import_tag_rules,
}

POST_ROUTES = {
    **BACKGROUND_ROUTES,
    "/api/book/action": api_book_action,
    "/api/book/annotate": api_book_annotate,
    "/api/book/relocate": api_book_relocate,
    "/api/tags/preview": api_preview_tag_rule,
}


class LibraryRequestHandler(BaseHTTPRequestHandler):
    MAX_JSON_BYTES = 16 * 1024 * 1024

    def setup(self):
        super().setup()
        self.connection.settimeout(15)

    def log_message(self, fmt, *args):
        pass

    def end_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                         "img-src 'self' data:; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")
        super().end_headers()

    def _send_json(self, data: dict, status: int = 200):
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _reject(self, status: int, message: str):
        self.close_connection = True
        return self._send_json({"ok": False, "message": message}, status=status)

    def _validate_local(self) -> bool:
        port = self.server.server_port
        allowed = {f"{host}:{port}" for host in ("127.0.0.1", "localhost")}
        if port == 80:
            allowed.update(("127.0.0.1", "localhost"))
        hosts = self.headers.get_all("Host", [])
        origins = self.headers.get_all("Origin", [])
        fetch_sites = self.headers.get_all("Sec-Fetch-Site", [])
        host_ok = len(hosts) == 1 and hosts[0].lower() in allowed
        origin_ok = not origins or (len(origins) == 1 and host_ok and origins[0].lower() == f"http://{hosts[0].lower()}")
        fetch_ok = not fetch_sites or fetch_sites in (["same-origin"], ["none"])
        if not (host_ok and origin_ok and fetch_ok):
            self._reject(403, "只允许同源本机访问")
            return False
        if not self.path.startswith("/") or self.path.startswith("//"):
            self._reject(400, "请求路径无效")
            return False
        return True

    def _send_file(self, path: Path):
        ctype, _ = mimetypes.guess_type(str(path))
        ctype = ctype or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype += "; charset=utf-8"
        data = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    def _handle_exception(self, exc: Exception):
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, TimeoutError)):
            self.close_connection = True
            return
        if isinstance(exc, FileNotFoundError):
            return self._send_json({"ok": False, "message": "文件不存在或设备暂时不可用"}, status=404)
        if isinstance(exc, FileExistsError):
            return self._send_json(_failure(exc), status=409)
        if isinstance(exc, (ValueError, TypeError, KeyError, AttributeError)):
            return self._send_json(_failure(exc), status=400)
        code = getattr(exc, "sqlite_errorcode", -1) & 255
        if code in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
            return self._send_json({"ok": False, "message": "目录正在更新，请稍后重试"}, status=503)
        traceback.print_exc()
        if isinstance(exc, OSError):
            return self._send_json({"ok": False, "message": "本地文件或设备操作失败"}, status=503)
        self._send_json({"ok": False, "message": "操作未完成，请查看服务器日志"}, status=500)

    def do_GET(self):
        if not self._validate_local():
            return
        parsed = urlparse(self.path)
        route = parsed.path
        params = parse_qs(parsed.query)
        try:
            if route in ("/", "/index.html"):
                return self._send_file(checked_path(STATIC_DIR, "index.html", kind="file"))
            if route.startswith("/static/"):
                rel = unquote(route[len("/static/"):])
                if any(part.startswith(".") for part in relative_parts(rel)):
                    return self._reject(403, "静态资源路径无效")
                return self._send_file(checked_path(STATIC_DIR, rel, kind="file"))

            if route == "/api/health":
                return self._send_json({"ok": True, "app": "library_manager"})
            if route.startswith("/api/jobs/"):
                job = library_jobs.status(route.removeprefix("/api/jobs/"))
                if job is None:
                    return self._reject(404, "后台任务不存在或已过期")
                return self._send_json(job)
            if route == "/api/status":
                return self._send_json(api_status())
            if route == "/api/books":
                return self._send_json(api_search_books(params))
            if route == "/api/tags/rules":
                return self._send_json(api_get_tag_rules())
            if route == "/api/tags/presets":
                return self._send_json(api_get_tag_presets())
            if route == "/api/tags/export":
                return self._send_json({"ok": True, "doc": _status_rules_doc()})
            if route == "/api/audit/duplicates":
                return self._send_json(api_audit_duplicates())
            self.send_error(404, "Not Found")
        except Exception as exc:
            self._handle_exception(exc)

    def do_POST(self):
        if not self._validate_local():
            return
        route = urlparse(self.path).path
        if self.headers.get_all("Transfer-Encoding"):
            return self._reject(400, "请求内容编码无效")
        if len(self.headers.get_all("Content-Type", [])) != 1 or self.headers.get_content_type() != "application/json":
            return self._reject(415, "请求须使用 application/json")
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,12}", lengths[0]):
            return self._reject(400, "请求长度无效")
        length = int(lengths[0])
        if length > self.MAX_JSON_BYTES:
            return self._reject(413, "请求体超出本地接口上限")
        try:
            raw = self.rfile.read(length)
            if len(raw) != length:
                return self._reject(400, "请求体不完整")
            body = json.loads(raw)
            if not isinstance(body, dict):
                return self._reject(400, "请求须为 JSON 对象")

            action = POST_ROUTES.get(route)
            if action is None:
                return self._reject(404, "接口不存在")
            background_book_action = route == "/api/book/action" and body.get("action") in ("convert_md", "send_kindle")
            if body.get("background") is True and (route in BACKGROUND_ROUTES or background_book_action):
                token = library_jobs.submit(route, action, body)
                return self._send_json({"ok": True, "job_id": token}, status=202)
            return self._send_json(action(body))
        except Exception as exc:
            self._handle_exception(exc)


def main():
    parser = argparse.ArgumentParser(description="全点位电子图书馆本地 Web 中控台")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--open", action="store_true", help="启动后自动打开浏览器")
    args = parser.parse_args()

    if args.host not in {"127.0.0.1", "localhost"}:
        parser.error("--host 仅支持 127.0.0.1 或 localhost")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    rc.initialize_db(DB_PATH)
    url = f"http://{args.host}:{args.port}"
    server = ThreadingHTTPServer((args.host, args.port), LibraryRequestHandler)
    server.daemon_threads = False
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=server.shutdown, daemon=True).start())
    print(f"📚 电子图书馆中控台已启动: {url}", flush=True)
    if args.open:
        import webbrowser
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        library_jobs.close()
        with _index_lock:
            if _index_state is not None:
                _index_state[1].close()
        print("服务已停止。", flush=True)


if __name__ == "__main__":
    main()
