# cn-ebook-vault · 本地电子图书馆管理系统

一套面向**中文阅读者、研究者与写作者**的开源本地电子书管理与 AI 协作系统。首发在 **macOS** 验证，提供 Windows 预览入口和 Linux 命令行入口，可搭配主流 AI 编程/办公助手（**DeepSeek、OpenAI、Claude、Gemini、通义千问、Kimi、Ollama 本地模型、WorkBuddy、Codex、Claude Code、Cursor、Antigravity** 等）。

## 核心设计理念

1. **物理总库完整统一，专题按标签动态聚合**：所有电子书原件统一按《中图法》存放于外接硬盘（或指定本地大库），绝不为了某个研究项目拆散总目录；专题检索通过可随时增删、合并、导入导出的**多维标签词典**实现。
2. **冷热物理隔离**：大体积 PDF / 图集 / 地方志原件放在大容量移动硬盘；轻量纯净的 Markdown（`.md`）与读书卡片放在本地，方便全文检索、Obsidian 双链与 AI 引用，不撑爆云盘。
3. **跨平台 + 低依赖**：主引擎基于 Python 标准库与 SQLite；同时提供 **macOS `.command`** 与 **Windows `.bat`** 两套双击启动器。
4. **AI 原生协作**：内置通用规则 `AGENTS.md` 与标准 Skill `skills/cn-ebook-vault/SKILL.md`，支持项目规则的助手可在仓库内协作。独立安装 Skill 的方法见下文。

## 主要功能与清晰入口

网页控制台顶部固定 4 个功能页，所有功能一目了然：

| 入口标签页 | 核心能力 |
| :--- | :--- |
| **📚 馆藏检索与阅读** | 繁简互通搜索（可选 `opencc`）、空格多词联查与 `-排除词`、三态标签筛选、阅读状态与星标、**一键转 Markdown**、**生成 Obsidian 读书卡片**、**PDF 封面 OCR 识别建议书名**、重命名与移库 |
| **📥 新书查重与入库** | 递归扫描待整理目录、自动去除下载站水印标签、与全库比对查重、智能推荐《中图法》归档目录与预测标签 |
| **🏷️ 标签体系与词典** | **预设词典包一键合并或切换**（`presets/` 内置 5 套）、随时新增/删除/编辑标签、防误标排除词黑名单、实时试算命中书目、词典 JSON 导入与导出 |
| **🩺 全库看板与体检** | 容量与标签统计、全库疑似重复书目体检、安全移入 `99_待清理与隔离区`、一键刷新 SQLite 与桌面 Excel 总表 |

顶部右侧快捷栏可随时一键打开：**外接硬盘大库**、**本地 MD 书库**、**Obsidian 读书卡片**、**桌面 Excel 总表**、**功能导览弹窗**、**刷新总目**。

## 目录结构

```text
cn-ebook-vault/
├── 01_初始化向导（双击我）.command           # macOS 初始化向导
├── 02_启动电子图书馆控制台（双击我）.command   # macOS 控制台启动器
├── 01_初始化向导_Windows版（双击我）.bat      # Windows 初始化向导
├── 02_启动电子图书馆控制台_Windows版（双击我）.bat
├── config.example.json                       # 路径配置模板
├── tag_rules.json                            # 当前生效的多维标签词典
├── presets/                                  # 5 套可插拔标签词典预设
├── converter/                                # 离线电子书转 Markdown 引擎
├── md_translator/                            # 通用大模型 API 长书分块翻译工具
├── skills/cn-ebook-vault/SKILL.md            # 跨平台 AI Skill 描述文件
├── scripts/check_release_privacy.py          # 发布前隐私与敏感信息检查脚本
├── docs/                                     # 普通用户完整指南 & 基础概念科普手册
├── static/                                   # 控制台前端页面
├── server.py / refresh_catalog.py            # 控制台服务与总目刷新引擎
├── catalog_index.py / catalog_text.py        # 索引与繁简互通检索
├── ocr_helper.py                             # 跨平台 PDF 封面 OCR 识别
├── AGENTS.md                                 # 通用 AI 协作说明书
└── LICENSE                                   # MIT License
```

## 快速开始

需要 Python 3.10 或更新版本。归档默认保留原位置的文件，勾选移除选项并确认后才执行移动。


- **macOS**：解压至纯本地目录（如 `~/LocalProjects/cn-ebook-vault`）→ 双击 `01_初始化向导（双击我）.command` → 双击 `02_启动电子图书馆控制台（双击我）.command`。
- **Windows 预览（未实机验证）**：安装 Python 并勾选 `Add Python to PATH`，依次双击两个 Windows 启动器。预览版仅用于试用控制台和检索，物理入库、移库和隔离暂未开放。
- **Linux（未实机验证）**：在仓库根目录执行 `python3 setup_library.py`，然后运行 `python3 server.py --open`。先用虚拟书目验证你的运行环境。
- **可选增强依赖**：
  - `pip install openpyxl`：生成/同步桌面 Excel 总表
  - `pip install pymupdf`：Windows/Linux/macOS 高速提取 PDF 文字与转 MD
  - `pip install opencc-python-reimplemented`：跨平台精准繁简互通搜索
  - `pip install rapidocr_onnxruntime pymupdf`：Windows/Linux 扫描版 PDF 封面 OCR（macOS 自动使用系统原生 Vision，无需安装）

## Excel 总表与封面 OCR

安装 `openpyxl` 后，点击「刷新总目」会按 `config.json` 中的 `excel_path` 生成或同步总表。请把个人笔记放在单独的工作表，同步前关闭 Excel 或 WPS。未安装此依赖时，仍可刷新 SQLite 馆藏索引。

macOS 的「OCR 识别书名」可用 Vision 识别没有文字层的扫描版 PDF。识别结果会作为建议填入重命名框，核对后再决定是否改名。

## 安装 AI Skill

保留完整仓库在本地。在支持 Agent Skills 的客户端中，将
`skills/cn-ebook-vault/` 安装至该客户端的 Skill 目录，或直接让助手在仓库根目录工作并读取 `AGENTS.md`。
启动新会话时给出项目根目录路径。Skill 依赖仓库内的配置与脚本，单独复制 Skill 不会安装控制台。

## 支持的 AI 工具与大模型

- **AI 助手/客户端**：WorkBuddy、Claude Code、Codex、Cursor、Antigravity、Gemini CLI、OpenClaw 等任何能读取本地文件夹的 Agent。
- **大模型 API（`md_translator/` 兼容任意 OpenAI 格式接口）**：DeepSeek、OpenAI、Google Gemini、Anthropic 兼容网关、通义千问、Kimi（Moonshot）、硅基流动、本地 Ollama 等。

## 开源前隐私检查

```bash
python3 scripts/check_release_privacy.py
# git add 后，复核实际进入提交的文件和 Word 内容
python3 scripts/check_release_privacy.py --staged
```

## License

MIT License
