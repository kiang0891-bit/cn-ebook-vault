import json
import os
import sys
import string
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
if sys.version_info < (3, 10):
    raise SystemExit("请安装 Python 3.10 或更新版本。")
config_path = APP_DIR / "config.json"
if config_path.exists():
    raise SystemExit(f"已有配置，请在备份后手动编辑：{config_path}")
volumes_dir = Path("/Volumes")
candidates = []
if sys.platform == "win32":
    candidates = [Path(f"{letter}:/电子书大库") for letter in string.ascii_uppercase if Path(f"{letter}:/").is_dir()]
elif volumes_dir.exists():
    for v in sorted(volumes_dir.iterdir()):
        if not v.is_dir():
            continue
        if v.name in ("Macintosh HD", "Macintosh HD - Data", "Preboot", "Recovery", "VM", "Update"):
            continue
        if v.is_symlink() and Path(os.path.realpath(v)) == Path("/"):
            continue
        candidates.append(v)

print("【第 1 步】选择存放电子书原件的硬盘/文件夹：")
if candidates:
    print("检测到以下外接硬盘：")
    for i, c in enumerate(candidates, 1):
        print(f"  {i}) {c}  （硬盘名：{c.name}）")
    print(f"  0) 我想手动输入或拖入一个文件夹路径")
    choice = input("请输入数字 [默认 1]: ").strip() or "1"
    if choice.isdigit() and 1 <= int(choice) <= len(candidates):
        lib_root = candidates[int(choice) - 1]
        drive_label = lib_root.name
    else:
        raw = input("请把目标文件夹拖进本窗口后按回车: ").strip().strip("'\"")
        if not raw:
            raise SystemExit("未指定目录，初始化已取消。")
        lib_root = Path(raw).expanduser()
        drive_label = lib_root.name or "我的电子书库"
else:
    print("暂未检测到外接硬盘。你可以先插上硬盘后重跑本向导，或现在指定一个本地文件夹。")
    raw = input("请拖入文件夹路径（直接回车则使用 ~/电子书冷库）: ").strip().strip("'\"")
    lib_root = Path(raw).expanduser() if raw else (Path.home() / "电子书冷库")
    drive_label = lib_root.name or "我的电子书库"

print("")
print("【第 2 步】选择本地 Markdown（MD）电子书存放文件夹：")
default_md = Path.home() / "电子书MD库"
raw_md = input(f"直接回车使用默认路径 [{default_md}]，或拖入其他文件夹: ").strip().strip("'\"")
md_vault = Path(raw_md).expanduser() if raw_md else default_md

cfg = {
    "drive_label": drive_label,
    "library_root": str(lib_root.absolute()),
    "md_vault": str(md_vault.absolute()),
    "excel_path": str(Path.home() / "Desktop" / "个人电子书综合主控大表.xlsx"),
    "db_path": str(APP_DIR / "data" / "master_library.db"),
}

(APP_DIR / "data").mkdir(parents=True, exist_ok=True)
(APP_DIR / "runtime" / "scratch").mkdir(parents=True, exist_ok=True)

# 创建标准中图法目录（总库 100% 完整，专题靠标签聚合）
lib_dirs = [
    "02_中图法标准大库/K_历史与地理",
    "02_中图法标准大库/K_历史与地理/各省通志与地方志",
    "02_中图法标准大库/K_历史与地理/历史地图与图集",
    "02_中图法标准大库/K_历史与地理/党史与现代史文献",
    "02_中图法标准大库/D_政治与法律",
    "02_中图法标准大库/B_哲学与宗教",
    "02_中图法标准大库/F_经济与商业",
    "02_中图法标准大库/I_文学与传记",
    "02_中图法标准大库/J_艺术",
    "02_中图法标准大库/TP_自动化与计算机",
    "02_中图法标准大库/Q_生物科学",
    "02_中图法标准大库/Z_综合与通识",
    "03_大套书与丛书/期刊与报刊",
    "03_大套书与丛书/大型图集与摄影",
    "00_INBOX_待编目",
    "99_待清理与隔离区",
]
created_ok = True
for d in lib_dirs:
    try:
        (lib_root / d).mkdir(parents=True, exist_ok=True)
    except Exception as e:
        print(f"[!] 创建目录失败：{lib_root / d} ({e})")
        created_ok = False

md_dirs = [
    "01 专题精选MD",
    "02 中图法标准大库/K_历史与地理",
    "02 中图法标准大库/D_政治与法律",
    "02 中图法标准大库/B_哲学与宗教",
    "02 中图法标准大库/F_经济与商业",
    "02 中图法标准大库/I_文学与传记",
    "02 中图法标准大库/J_艺术",
    "02 中图法标准大库/TP_自动化与计算机",
    "02 中图法标准大库/Q_生物科学",
    "02 中图法标准大库/Z_综合与通识",
]
for d in md_dirs:
    (md_vault / d).mkdir(parents=True, exist_ok=True)

if not created_ok:
    raise SystemExit("部分目录创建失败，配置尚未保存。")
with config_path.open("x", encoding="utf-8") as config_file:
    json.dump(cfg, config_file, ensure_ascii=False, indent=2)

# 初始化空白数据库
sys.path.insert(0, str(APP_DIR))
import refresh_catalog as rc
rc.initialize_db()

print("")
print("==================================================")
print("  [✓] 初始化完成！")
print(f"  - 配置文件     : {APP_DIR / 'config.json'}")
print(f"  - 硬盘大库路径 : {lib_root}")
print(f"  - 本地 MD 书库 : {md_vault}")
print(f"  - 桌面总表位置 : {cfg['excel_path']}")
print("==================================================")
print("接下来请运行对应平台的控制台启动器。")
