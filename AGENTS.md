# 个人电子图书馆系统 · 通用 AI 助手协作规则（AGENTS.md）

本文件适用于**任何**能读写本地目录的 AI 助手（包括 WorkBuddy、Claude Code、Codex、Cursor、Antigravity、Gemini CLI 等）与任意底层大模型（DeepSeek、Claude、GPT、Gemini、通义千问、Kimi、Ollama 等）。

开始任务前，请优先读取本目录下的 `config.json`（若尚未初始化，参考 `config.example.json` 并引导用户运行对应平台的初始化向导），绝不要写死某个硬盘名或用户名。

## 一、路径约定
- `library_root`：用户外接硬盘或本地的电子书原件总库（唯一完整真理源）。
- `md_vault`：用户本地轻量 Markdown 电子书库（用于全文检索与 AI 阅读引用）。
- `excel_path`：桌面 Excel 总控大表。
- `db_path`：本地 SQLite 书目数据库。

## 二、核心分类与标签原则
1. **总库完整统一**：所有电子书原件统一归入 `library_root/02_中图法标准大库/` 对应门类（`K_历史与地理`、`D_政治与法律`、`B_哲学与宗教`、`F_经济与商业`、`I_文学与传记`、`J_艺术`、`TP_自动化与计算机`、`Q_生物科学`、`Z_综合与通识`）；连续期刊画报与大型图集归入 `03_大套书与丛书/`。**不要为了某一个研究专题把书从总库中拆出去。**
2. **动态标签体系**：所有专题与体裁标签统一由 `tag_rules.json` 定义，支持从 `presets/` 合并或切换预设。用户要求新增专题标签时，直接更新 `tag_rules.json` 并提醒刷新总目。

## 三、命名清洗与安全规范
- 去除下载水印标签：`(z-library...)`、`(1lib...)`、`(Z-Library)`、`【公众号：...】`、`【mebook.cc】`、`【文字版】`、过长推荐文案。
- 统一格式：`书名 (作者).ext` 或 `书名 卷N 副题 (作者).ext`。
- 禁止保留全拼音、MD5 哈希或纯数字编号作为书名；遇到扫描版 PDF 可运行 `python3 ./ocr_helper.py "<PDF路径>"` 辅助识别封面书名并交用户确认。
- 地图/舆图文件若不含“地图/舆图/全图/图集”字样，统一加 `【地图】` 前缀。
- 从下载目录归档到 `library_root` 时，**先复制并校验字节大小一致**，经用户确认后再决定是否清理源目录。
- 广告、缩略图（`Thumbs.db`）、重复副本先移入 `library_root/99_待清理与隔离区/`，绝不直接永久删除。

## 四、常用命令
- 转 Markdown：`python3 ./converter/convert.py "<输入文件>" -o "<输出.md>"`
- PDF 封面 OCR：`python3 ./ocr_helper.py "<PDF路径>" 3`
- 刷新总目与标签：`python3 ./refresh_catalog.py`（若控制台 `server.py` 正在运行占用数据库锁，请提醒用户在网页界面点击「刷新总目」）
- 外文 MD 分块翻译：`cd md_translator && python3 md_book_translator.py prepare "<书.md>" -w jobs/<name>`（详见 `md_translator/README.md`）
