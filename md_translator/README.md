# Markdown 专著分块翻译工具（可选附赠）

纯 Python 标准库实现，零外部依赖，兼容 DeepSeek / OpenAI / Gemini OpenAI 兼容接口 / 通义千问 / Ollama。

## 快速使用
1. 复制配置模板并填入你的 API Key：
   ```bash
   cp .env.example .env
   ```
2. 切分原文并锁定占位符（标题 / 图片 / 脚注 / 代码块 / URL）：
   ```bash
   python3 md_book_translator.py prepare "你的英文书.md" -w jobs/book1
   ```
3. （可选）生成中英术语对照表并人工校准：
   ```bash
   python3 md_book_translator.py glossary -w jobs/book1
   ```
4. 先试译前 2 块，满意后再跑全书（支持断点续传）：
   ```bash
   python3 md_book_translator.py translate -w jobs/book1 --start 1 --end 2
   python3 md_book_translator.py translate -w jobs/book1
   ```
5. 合并译文、还原占位符并生成校验报告：
   ```bash
   python3 md_book_translator.py verify -w jobs/book1 -o "中文译本.md"
   ```
