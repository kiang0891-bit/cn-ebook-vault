#!/usr/bin/env python3
"""
可持续全库扫描、多维打标与总目同步脚本 (v3.5)
支持：
  1. exclude_keywords 排除误标关键词（如康德哲学、安东尼等）
  2. book_annotations 用户持久化批注表（星标、阅读状态、手工增删标签、研究备注），重扫硬盘永不丢失
  3. cloud_books 云端书目持久化缓存（未插硬盘或快速重算标签时依然全量可用）
  4. 同步更新配置中的 Excel 总表与 SQLite 数据库（见 config.json）
"""

import json
import os
import shutil
import sqlite3
import stat
import tempfile
from collections import Counter
from contextlib import closing
from datetime import datetime
from pathlib import Path

from catalog_text import compute_tags, topic_tags
from local_files import volume_identity


APP_DIR = Path(__file__).resolve().parent
CONFIG_PATH = APP_DIR / "config.json"
DEFAULT_CONFIG = {
    "drive_label": "外接移动硬盘",
    "library_root": str(Path.home() / "电子书冷库"),
    "md_vault": str(Path.home() / "电子书MD库"),
    "excel_path": str(Path.home() / "Desktop" / "个人电子书综合主控大表.xlsx"),
    "db_path": str(APP_DIR / "data" / "master_library.db"),
}


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            user_cfg = json.load(f)
        for k, v in user_cfg.items():
            if v:
                cfg[k] = v
    return cfg


_CFG = load_config()
DRIVE_LABEL = _CFG["drive_label"]
SEAGATE = Path(_CFG["library_root"]).expanduser()
MD_VAULT = Path(_CFG["md_vault"]).expanduser()
EXCEL_PATH = Path(_CFG["excel_path"]).expanduser()
DB_PATH = APP_DIR / Path(_CFG["db_path"]).expanduser()
DB_PATH.parent.mkdir(parents=True, exist_ok=True)
RULES_PATH = APP_DIR / "tag_rules.json"

BOOK_DIRS = [
    "02_中图法标准大库",
    "03_大套书与丛书",
    "00_INBOX_待编目",
]
SKIP_EXTS = {".ds_store", ".tmp", ".part", ".crdownload"}


def load_rules_doc() -> dict:
    with open(RULES_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def load_rules() -> dict:
    return load_rules_doc()["tags"]


def connect_db(path=None, *, row_factory=None, **kwargs) -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH if path is None else path, timeout=5, **kwargs)
    conn.row_factory = row_factory
    return conn


def initialize_db(path=None):
    path = Path(DB_PATH if path is None else path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(connect_db(path)) as conn:
        version = sqlite3.sqlite_version_info
        wal_safe = version >= (3, 51, 3) or version in {(3, 44, 6), (3, 50, 7)}
        mode = "WAL" if wal_safe else "DELETE"
        if conn.execute("PRAGMA journal_mode").fetchone()[0].upper() != mode:
            if conn.execute(f"PRAGMA journal_mode={mode}").fetchone()[0].upper() != mode:
                raise sqlite3.OperationalError(f"无法启用 SQLite {mode} 日志模式")
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            ensure_db_schema(conn)


def annotation_key(node, rel_path):
    return rel_path if not node or node == "HDD" else f"{node}::{rel_path}"


def book_filename(title, formats):
    return f"{title}.{formats}" if formats and not formats.startswith("(") else title


def split_tags(value):
    if value is None:
        return []
    if isinstance(value, str):
        value = value.replace("，", ",").split(",")
    if not isinstance(value, (list, tuple)) or any(not isinstance(tag, str) for tag in value):
        raise TypeError("标签须为文本或文本列表")
    if any("," in tag or "，" in tag for tag in value):
        raise ValueError("单个标签不能包含逗号")
    return list(dict.fromkeys(tag.strip() for tag in value if tag.strip()))


def row_tags(name, rel_path, rules, annotations, node="HDD"):
    key = annotation_key(node, rel_path)
    annotation = annotations.get(key, annotations.get(rel_path))
    return compute_tags(name or "", rel_path or "", rules, annotation)


def ensure_db_schema(conn: sqlite3.Connection):
    cur = conn.cursor()
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS books (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT,
            author TEXT DEFAULT '',
            primary_category TEXT DEFAULT '',
            sub_category TEXT DEFAULT '',
            tier INTEGER DEFAULT 2,
            formats TEXT DEFAULT '',
            size_mb REAL DEFAULT 0.0,
            nodes TEXT DEFAULT 'HDD',
            has_toc INTEGER DEFAULT 0,
            toc_content TEXT DEFAULT '',
            abstract TEXT DEFAULT '',
            added_at TEXT DEFAULT '',
            updated_at TEXT DEFAULT '',
            tags TEXT DEFAULT '',
            rel_path TEXT DEFAULT ''
        )
        """
    )
    cols = [r[1] for r in cur.execute("PRAGMA table_info(books)").fetchall()]
    if "tags" not in cols:
        cur.execute("ALTER TABLE books ADD COLUMN tags TEXT DEFAULT ''")
    if "rel_path" not in cols:
        cur.execute("ALTER TABLE books ADD COLUMN rel_path TEXT DEFAULT ''")

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS book_annotations (
            rel_path TEXT PRIMARY KEY,
            starred INTEGER DEFAULT 0,
            reading_status TEXT DEFAULT '',
            custom_tags TEXT DEFAULT '',
            excluded_tags TEXT DEFAULT '',
            notes TEXT DEFAULT '',
            updated_at TEXT DEFAULT ''
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS cloud_books (
            rel_path TEXT PRIMARY KEY,
            name TEXT,
            node TEXT,
            category TEXT,
            ext TEXT,
            size_mb REAL DEFAULT 0.0,
            strategy TEXT DEFAULT ''
        )
        """
    )
    cur.execute("CREATE INDEX IF NOT EXISTS idx_books_rel_path ON books(rel_path)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_books_category ON books(primary_category, sub_category)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_books_nodes ON books(nodes)")


def load_annotations_map(conn: sqlite3.Connection) -> dict:
    cur = conn.cursor()
    rows = cur.execute(
        "SELECT rel_path, starred, reading_status, custom_tags, excluded_tags, notes FROM book_annotations"
    ).fetchall()
    out = {}
    for rp, starred, status, ctags, etags, notes in rows:
        out[rp] = {
            "starred": int(starred or 0),
            "reading_status": status or "",
            "custom_tags": split_tags(ctags),
            "excluded_tags": set(split_tags(etags)),
            "notes": notes or "",
        }
    return out


def scan_seagate(rules: dict, annotations: dict | None = None):
    identity = volume_identity(SEAGATE)
    annotations = annotations or {}
    rows = []

    def fail_scan(error):
        raise error

    for top_dir in BOOK_DIRS:
        base = SEAGATE / top_dir
        if base.is_symlink() or not base.is_dir():
            if top_dir == "00_INBOX_待编目" and not base.is_symlink() and not base.exists():
                continue
            raise OSError(f"馆藏目录不可读，刷新中止: {base}")
        for root, dirs, files in os.walk(base, onerror=fail_scan):
            dirs[:] = sorted(d for d in dirs if not d.startswith(".") and not (Path(root) / d).is_symlink())
            for fname in sorted(files):
                if fname.startswith("._") or fname.startswith("."):
                    continue
                fpath = Path(root) / fname
                ext = fpath.suffix.lower()
                info = fpath.lstat()
                if ext in SKIP_EXTS or not stat.S_ISREG(info.st_mode):
                    continue
                rel = str(fpath.relative_to(SEAGATE))
                size_mb = round(info.st_size / (1024 * 1024), 2)
                tags = row_tags(fname, rel, rules, annotations)
                parts = Path(rel).parts
                sub_cat = parts[1] if len(parts) > 2 else ""
                rows.append({
                    "name": fname,
                    "stem": fpath.stem,
                    "node": DRIVE_LABEL,
                    "db_node": "HDD",
                    "category": top_dir,
                    "sub_category": sub_cat,
                    "rel_path": rel,
                    "ext": ext if ext else "(无)",
                    "size_mb": size_mb,
                    "tags": ", ".join(tags),
                    "tag_list": tags,
                    "strategy": "移动硬盘 100% 全量 Master 冷库大本营",
                })
    if volume_identity(SEAGATE) != identity:
        raise OSError("移动硬盘在扫描期间断开或换盘，刷新中止")
    return rows


def read_cloud_rows(ws, rules: dict, db_node: str, annotations: dict | None = None):
    annotations = annotations or {}
    rows = []
    has_tag_col = False
    for i, r in enumerate(ws.iter_rows(values_only=True)):
        if i == 0:
            has_tag_col = len(r) > 2 and str(r[2] or "").strip() == "标签"
            continue
        if not any(r):
            continue
        r = tuple(r) + (None,) * max(0, 9 - len(r))
        if has_tag_col:
            name = str(r[1] or "")
            node, category, rel_path, ext, raw_size, strategy = r[3], r[4], str(r[5] or ""), r[6], r[7], r[8]
        else:
            name = str(r[1] or "")
            node, category, rel_path, ext, raw_size, strategy = r[2], r[3], str(r[4] or ""), r[5], r[6], r[7]
        try:
            size_mb = float(raw_size) if raw_size is not None else 0.0
        except (ValueError, TypeError):
            size_mb = 0.0
        if not name:
            raise ValueError(f"{ws.title} 第 {i + 1} 行缺少书名")
        tags = row_tags(name, rel_path or name, rules, annotations, db_node)
        rows.append({
            "name": name,
            "stem": Path(name).stem,
            "node": node,
            "db_node": db_node,
            "category": str(category or ""),
            "sub_category": "",
            "rel_path": rel_path or name,
            "ext": str(ext or ""),
            "size_mb": size_mb,
            "tags": ", ".join(tags),
            "tag_list": tags,
            "strategy": str(strategy or ""),
        })
    return rows


def write_table_sheet(ws, items, enable_filter=True):
    import openpyxl
    from openpyxl.styles import Alignment, Font, PatternFill

    for cells in ws.iter_rows():
        if any(c.data_type == "f" or c.comment or (c.column > 9 and c.value is not None) for c in cells):
            raise ValueError(f"{ws.title} 含自定义内容，自动同步已停止以保留工作簿")
    ws.delete_rows(1, ws.max_row)
    headers = ["序号", "书名/文件名", "标签", "存储节点", "归属大类", "相对目录路径", "格式", "文件大小(MB)", "定位与策略"]
    ws.append(headers)
    header_fill = PatternFill("solid", fgColor="1F4E79")
    header_font = Font(bold=True, color="FFFFFF")
    for col_idx in range(1, len(headers) + 1):
        c = ws.cell(1, col_idx)
        c.fill = header_fill
        c.font = header_font
        c.alignment = Alignment(horizontal="center", vertical="center")

    for idx, item in enumerate(items, 1):
        ws.append([
            idx,
            item["name"],
            item["tags"],
            item["node"],
            item["category"],
            item["rel_path"],
            item["ext"],
            item["size_mb"],
            item["strategy"],
        ])

        for cell in ws[idx + 1]:
            if isinstance(cell.value, str):
                cell.data_type = "s"

    ws.auto_filter.ref = f"A1:I{len(items) + 1}" if enable_filter and items else None

    ws.freeze_panes = "A2"
    widths = [8, 48, 28, 18, 22, 55, 10, 14, 34]
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[openpyxl.utils.get_column_letter(i)].width = w


LEDGER_SHEET = "🌟 全网总检索台账"
LOCAL_SHEET = "💾 Seagate移动硬盘冷库"
DASHBOARD_SHEET = "📊 综合看板与多端统计"
CLOUD_SHEETS = {
    "阿里云盘": "☁️ 阿里云盘·移动阅读库",
    "夸克与百度": "⚡ 夸克与百度云端中转库",
}



def create_catalog_workbook(openpyxl):
    wb = openpyxl.Workbook()
    wb.active.title = LEDGER_SHEET
    for name in (LOCAL_SHEET, *CLOUD_SHEETS.values()):
        wb.create_sheet(name)
    dashboard = wb.create_sheet(DASHBOARD_SHEET)
    dashboard["A1"] = "电子书馆藏统计"
    dashboard["A3"], dashboard["C3"], dashboard["E3"] = "书目总数", "容量", "更新日期"
    dashboard["A6"], dashboard["B6"], dashboard["C6"] = "来源", "册数", "占比"
    for row, label in enumerate(("本地馆藏", *CLOUD_SHEETS), 7):
        dashboard.cell(row, 1, label)
    for row, label in enumerate(("中图法标准大库", "核心专题", "大套书与丛书", "专题云端备份", "云端待抓取"), 14):
        dashboard.cell(row, 1, label)
    for row, label in enumerate(("PDF", "EPUB", "MOBI", "AZW", "AZW3", "TXT", "MD", "DJVU", "DOCX"), 23):
        dashboard.cell(row, 1, label)
    return wb


def update_excel(wb, seagate_items, cloud_items, rules, destination):
    from openpyxl.styles import Font

    all_items = seagate_items + cloud_items
    topics = topic_tags(rules)
    topic_items = [item for item in all_items if topics.intersection(item["tag_list"])]
    ali_items = [item for item in cloud_items if item["db_node"] == "阿里云盘"]
    quark_items = [item for item in cloud_items if item["db_node"] == "夸克与百度"]

    write_table_sheet(wb[LEDGER_SHEET], all_items)
    write_table_sheet(wb[LOCAL_SHEET], seagate_items)
    write_table_sheet(wb["☁️ 阿里云盘·移动阅读库"], ali_items)
    write_table_sheet(wb["⚡ 夸克与百度云端中转库"], quark_items)

    old_topic_name = "🌲 东北与环境史特色专题库"
    new_topic_name = "🏷️ 核心专题标签视图"
    if old_topic_name in wb.sheetnames:
        ws_topic = wb[old_topic_name]
        ws_topic.title = new_topic_name
    elif new_topic_name in wb.sheetnames:
        ws_topic = wb[new_topic_name]
    else:
        ws_topic = wb.create_sheet(new_topic_name)
    write_table_sheet(ws_topic, topic_items)

    ws_dash = wb[DASHBOARD_SHEET]
    total_cnt = len(all_items)
    total_gb = round(sum(x["size_mb"] for x in all_items) / 1024.0, 2)
    pct = lambda n: f"{round(n / total_cnt * 100, 2)}%" if total_cnt else "0%"

    ws_dash["B3"] = f"{total_cnt} 本"
    ws_dash["D3"] = f"{total_gb} GB"
    ws_dash["F3"] = f"{datetime.now().strftime('%Y-%m-%d')} v3.5 智能中控版"

    ws_dash["B7"], ws_dash["C7"] = len(seagate_items), pct(len(seagate_items))
    ws_dash["B8"], ws_dash["C8"] = len(ali_items), pct(len(ali_items))
    ws_dash["B9"], ws_dash["C9"] = len(quark_items), pct(len(quark_items))

    cat_counts = Counter(x["category"] for x in all_items)
    ws_dash["B14"], ws_dash["C14"] = cat_counts.get("02_中图法标准大库", 0), pct(cat_counts.get("02_中图法标准大库", 0))
    ws_dash["A15"] = "🏷️ 专题标签命中合计(可交叉)"
    ws_dash["B15"], ws_dash["C15"] = len(topic_items), pct(len(topic_items))
    ws_dash["B16"], ws_dash["C16"] = cat_counts.get("03_大套书与丛书", 0), pct(cat_counts.get("03_大套书与丛书", 0))
    ws_dash["B17"], ws_dash["C17"] = cat_counts.get("01_东北与环境史专题(云端全份备份)", 0), pct(cat_counts.get("01_东北与环境史专题(云端全份备份)", 0))
    ws_dash["B18"], ws_dash["C18"] = cat_counts.get("00_INBOX_云端待抓取", 0), pct(cat_counts.get("00_INBOX_云端待抓取", 0))

    ext_counts = Counter((x["ext"] or "").upper() for x in all_items)
    for r in range(23, 32):
        ext_label = ws_dash.cell(r, 1).value
        if ext_label:
            cnt = ext_counts.get(ext_label.upper(), 0)
            ws_dash.cell(r, 2).value = cnt
            ws_dash.cell(r, 3).value = pct(cnt)

    tag_counts = Counter()
    for x in all_items:
        for t in x["tag_list"]:
            tag_counts[t] += 1

    # Clear old tag summary rows first
    for index in range(35, ws_dash.max_row + 1):
        if not isinstance(ws_dash.cell(index, 2).value, int) or not str(ws_dash.cell(index, 3).value).endswith("%"):
            break
        for column in (1, 2, 3):
            ws_dash.cell(index, column).value = None

    ws_dash["A33"] = "多维标签分布统计（支持总账筛选）"
    ws_dash["A33"].font = Font(bold=True, size=12)
    ws_dash["A34"], ws_dash["B34"], ws_dash["C34"] = "标签名称", "命中册数", "占全库比"
    r_idx = 35
    for t_name, cnt in tag_counts.most_common():
        ws_dash.cell(r_idx, 1, t_name).data_type = "s"
        ws_dash.cell(r_idx, 2, cnt)
        ws_dash.cell(r_idx, 3, pct(cnt))
        r_idx += 1

    wb.save(destination)


def stored_item(name, node, category, sub_category, path, ext, size, strategy, rules, annotations):
    rel_path = path or name
    tags = row_tags(name, rel_path, rules, annotations, node)
    label = DRIVE_LABEL if node == "HDD" else node
    return {
        "name": name, "stem": Path(name).stem, "node": label, "db_node": node,
        "category": category, "sub_category": sub_category, "rel_path": rel_path,
        "ext": ext, "size_mb": float(size or 0), "tags": ", ".join(tags),
        "tag_list": tags, "strategy": strategy or "",
    }


def existing_items(conn, rules, annotations):
    cloud = {}
    for key, name, node, category, ext, size, strategy in conn.execute(
        "SELECT rel_path, name, node, category, ext, size_mb, strategy FROM cloud_books"
    ):
        rel_path = key.split("::", 1)[1] if "::" in key else key
        cloud[(node, rel_path)] = stored_item(name, node, category, "", rel_path, ext, size, strategy, rules, annotations)
    hdd = {}
    for title, node, category, sub, path, fmt, size in conn.execute(
        "SELECT title, nodes, primary_category, sub_category, rel_path, formats, size_mb FROM books"
    ):
        if not path or not title:
            continue
        node = node or "HDD"
        name = Path(path).name if node == "HDD" else book_filename(title, fmt)
        ext = f".{fmt}" if fmt and not fmt.startswith("(") else (fmt or "(无)")
        strategy = "移动硬盘 100% 全量 Master 冷库大本营" if node == "HDD" else ""
        shelf = hdd if node == "HDD" else cloud
        shelf.setdefault((node, path), stored_item(name, node, category, sub, path, ext, size, strategy, rules, annotations))
    return hdd, cloud


def update_sqlite(conn, items, cloud_items, rules):
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    topics = topic_tags(rules)
    identities = {
        (node or "HDD", path)
        for node, path in conn.execute("SELECT nodes, rel_path FROM books")
    }
    for item in items:
        node = item["db_node"]
        path = item["rel_path"]
        key = (node, path)
        metadata = (
            item["stem"], item["category"], item["sub_category"],
            1 if topics.intersection(item["tag_list"]) else 2,
            (item["ext"] or "").lstrip("."), item["size_mb"], item["tags"],
        )
        if key in identities:
            conn.execute(
                """
                UPDATE books
                SET title=?, primary_category=?, sub_category=?, tier=?, formats=?, size_mb=?, tags=?, updated_at=?
                WHERE COALESCE(NULLIF(nodes,''),'HDD')=? AND rel_path=?
                  AND (title,primary_category,sub_category,tier,formats,size_mb,tags) IS NOT (?, ?, ?, ?, ?, ?, ?)
                """,
                (*metadata, now, *key, *metadata),
            )
        else:
            conn.execute(
                """
                INSERT INTO books
                  (title, primary_category, sub_category, tier, formats, size_mb, tags, added_at, updated_at, nodes, rel_path)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (*metadata, now, now, *key),
            )
            identities.add(key)
    for item in cloud_items:
        node = item["db_node"]
        conn.execute(
            """
            INSERT INTO cloud_books (rel_path, name, node, category, ext, size_mb, strategy)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(rel_path) DO UPDATE SET name=excluded.name, node=excluded.node, category=excluded.category,
                ext=excluded.ext, size_mb=excluded.size_mb, strategy=excluded.strategy
            WHERE (name, node, category, ext, size_mb, strategy)
                  IS NOT (excluded.name, excluded.node, excluded.category, excluded.ext, excluded.size_mb, excluded.strategy)
            """,
            (
                annotation_key(node, item["rel_path"]), item["name"], node, item["category"],
                item["ext"], item["size_mb"], item["strategy"],
            ),
        )
    return conn.execute("SELECT COUNT(*) FROM books").fetchone()[0]


def recompute_db_tags_only() -> dict:
    rules = load_rules()
    topics = topic_tags(rules)
    initialize_db()
    tag_counts = Counter()
    with closing(connect_db()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        annotations = load_annotations_map(conn)
        rows = conn.execute("SELECT id, title, formats, rel_path, nodes, tags, tier FROM books").fetchall()
        updates = []
        for book_id, title, fmt, rel_path, node, old_tags, old_tier in rows:
            tags = row_tags(book_filename(title, fmt), rel_path or "", rules, annotations, node)
            tag_counts.update(tags)
            new_tags = ", ".join(tags)
            tier = 1 if topics.intersection(tags) else 2
            if (new_tags, tier) != (old_tags, old_tier):
                updates.append((new_tags, tier, book_id))
        conn.executemany("UPDATE books SET tags = ?, tier = ? WHERE id = ?", updates)
    return {"updated": len(rows), "changed": len(updates), "tag_counts": dict(tag_counts.most_common())}


def workbook_identity(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise OSError(f"Excel 总表必须是普通文件: {path}")
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def save_workbook_and_commit(conn, wb, hdd_items, cloud_items, rules, identity, target, mounted):
    # Keep the original next to the local staging file until both outputs succeed.
    backup_root = APP_DIR / "backups"
    if backup_root.resolve() != backup_root:
        raise OSError("本地备份目录不能是符号链接")
    recovery = Path(tempfile.mkdtemp(prefix="excel-refresh-", dir=backup_root))
    original = recovery / "previous.xlsx"
    candidate = recovery / "candidate.xlsx"
    committed = False
    published = False
    try:
        if identity is not None:
            shutil.copy2(target, original)
        update_excel(wb, hdd_items, cloud_items, rules, candidate)
        if identity is not None:
            shutil.copystat(target, candidate)
            os.utime(candidate, None)
        with candidate.open("rb") as file:
            os.fsync(file.fileno())
        if volume_identity(SEAGATE) != mounted:
            raise OSError("移动硬盘在生成 Excel 期间断开或换盘，刷新中止")
        if target.with_name(f"~${target.name}").exists():
            raise OSError("Excel 总表正在编辑，请关闭工作簿后重试")
        if target.parent.stat().st_dev != candidate.stat().st_dev:
            raise OSError("Excel 总表与本地暂存目录不在同一文件系统，无法安全写入")
        if identity is None:
            # Publish only if nobody created the workbook while it was being built.
            os.link(candidate, target)
        else:
            if workbook_identity(target) != identity:
                raise OSError("Excel 总表在刷新期间发生更改，请关闭工作簿后重试")
            with original.open("rb") as file:
                os.fsync(file.fileno())
            os.replace(candidate, target)
        published = True
        published_identity = workbook_identity(target)
        try:
            conn.commit()
        except Exception:
            if workbook_identity(target) == published_identity:
                if identity is None:
                    target.unlink()
                else:
                    os.replace(original, target)
                published = False
            raise
        committed = True
    finally:
        if committed or not published:
            shutil.rmtree(recovery)


def run_full_refresh(sync_excel: bool = True) -> dict:
    initialize_db()
    rules = load_rules()
    topics = topic_tags(rules)
    with closing(connect_db()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        annotations = load_annotations_map(conn)
        mounted = volume_identity(SEAGATE)
        scanned = scan_seagate(rules, annotations)
        prev_hdd, prev_cloud = existing_items(conn, rules, annotations)
        for item in scanned:
            prev_hdd.pop(("HDD", item["rel_path"]), None)
        hdd_items = scanned + list(prev_hdd.values())

        workbook = None
        identity = None
        excel_status = "skipped"
        try:
            if sync_excel:
                try:
                    import openpyxl
                except ImportError:
                    excel_status = "missing_dependency"
                else:
                    if EXCEL_PATH.with_name(f"~${EXCEL_PATH.name}").exists():
                        raise OSError("Excel 总表正在编辑，请关闭工作簿后重试")
                    if os.path.lexists(EXCEL_PATH):
                        identity = workbook_identity(EXCEL_PATH)
                        workbook = openpyxl.load_workbook(EXCEL_PATH)
                        excel_status = "updated"
                    else:
                        workbook = create_catalog_workbook(openpyxl)
                        excel_status = "created"
            if identity is not None:
                required_sheets = {LEDGER_SHEET, LOCAL_SHEET, DASHBOARD_SHEET, *CLOUD_SHEETS.values()}
                missing = required_sheets.difference(workbook.sheetnames)
                if missing:
                    raise ValueError("现有 Excel 不是兼容的总表，缺少工作表：" + "、".join(sorted(missing)))
                workbook_paths = set()
                for node, sheet in CLOUD_SHEETS.items():
                    for item in read_cloud_rows(workbook[sheet], rules, node, annotations):
                        key = (node, item["rel_path"])
                        if key in workbook_paths:
                            raise ValueError(f"{sheet} 内有相同的相对路径，请核对后重新同步")
                        workbook_paths.add(key)
                        prev_cloud[key] = item
            cloud_items = list(prev_cloud.values())
            items = hdd_items + cloud_items
            total_db = update_sqlite(conn, items, cloud_items, rules)
            if volume_identity(SEAGATE) != mounted:
                raise OSError("移动硬盘在同步期间断开或换盘，刷新中止")
            if workbook is not None:
                (APP_DIR / "backups").mkdir(mode=0o700, exist_ok=True)
                save_workbook_and_commit(conn, workbook, hdd_items, cloud_items, rules, identity, EXCEL_PATH, mounted)
        finally:
            if workbook is not None:
                workbook.close()

    counts = Counter(tag for item in items for tag in item["tag_list"])
    return {
        "total": len(items), "seagate": len(scanned), "retained_missing_hdd": len(prev_hdd),
        "topic_tagged": sum(bool(topics.intersection(item["tag_list"])) for item in items),
        "size_gb": round(sum(item["size_mb"] for item in items) / 1024.0, 2),
        "sqlite": total_db, "excel_synced": excel_status in {"created", "updated"},
        "excel_status": excel_status, "tag_counts": dict(counts.most_common()),
    }


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="刷新馆藏目录")
    parser.add_argument("--json", action="store_true", help="输出机器可读的同步结果")
    args = parser.parse_args()
    res = run_full_refresh(sync_excel=True)
    if args.json:
        print(json.dumps(res, ensure_ascii=False))
        raise SystemExit(0)
    print(
        f"Catalog refreshed! total={res['total']}, Seagate={res['seagate']}, "
        f"topic_tagged={res['topic_tagged']}, size={res['size_gb']} GB, sqlite={res['sqlite']}, excel_synced={res['excel_synced']}, retained_missing_hdd={res['retained_missing_hdd']}"
    )
    print("Top tags:")
    for t, c in res["tag_counts"].items():
        print(f"  {t}: {c}")
