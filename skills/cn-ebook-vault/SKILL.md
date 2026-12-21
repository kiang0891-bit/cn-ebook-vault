---
name: cn-ebook-vault
description: 通用本地中文电子图书馆管理技能：按《中图法》归档原件至外接硬盘、维护可插拔多维标签词典、繁简互通检索、PDF 封面 OCR 补名、离线转 Markdown、生成 Obsidian 读书卡片及同步 Excel 总表。
metadata:
  version: "1.0.0"
---

# cn-ebook-vault（本地中文电子图书馆管理技能）

先定位用户指定的项目根目录，核对其中的 `AGENTS.md`、`server.py` 与 `config.example.json`。如果只安装了 Skill，请向用户获取项目根目录。读取该根目录下的 `config.json` 获取馆藏和输出路径，未初始化时在项目根目录运行 `setup_library.py`。

先列出候选文件和目标，再执行用户授权的归档。默认复制并校验，移动、隔离或移除原件需单独明确确认。检索、统计和查重预览可直接执行。翻译使用外部模型时，先说明将发送哪些书稿内容，并确认用户授权。

## 适用场景
- 整理下载目录新书并按《中图法》查重归档到外接硬盘；
- 新增、编辑、合并或切换 `tag_rules.json` / `presets/*.json` 标签词典；
- 将 EPUB / PDF / MOBI / AZW / TXT 转换为纯净 Markdown 存入 `md_vault`；
- 对纯拼音或编号扫描版 PDF 调用 `ocr_helper.py` 识别中文书名；
- 生成带 YAML 属性的 Obsidian 读书卡片至 `md_vault/00 读书卡片/`；
- 使用 `md_translator/md_book_translator.py` 对外文 Markdown 专著进行分块翻译。
