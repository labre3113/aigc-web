# AIGC 文本改写与人工审校工作台

支持游客和管理员两种访问方式的中文/学术文本改写与人工审校工作台。后端采用纯 Python 3.12 标准库 WSGI + SQLite WAL + `python-docx` + `pypdf`，前端为零构建静态页面，默认内置离线模拟引擎（`mock`），无需任何外部 API Key 即可完整体验全流程。

## 核心特性

- **两轮改写**：当前使用 `paperyy_standard` 方案。两轮提示词位于 `prompts/paperyy_standard/`，管理员可在工作台中调整。
- **简化提交与历史全文对照**：提交时无需填写任务标题或选择轮次，文稿自动命名并按默认两轮执行。历史任务保留原文和改写稿，点击“前后全文”即可对照查看、分别复制，再切换到逐块审校进行修改。
- **无损段落分块与上下文衔接**：绝不跨段合并；中文默认 700 字、英文默认 500 词三级回退切分；每块自动附带前后 60 字只读原文衔接上下文，按 `p{para}_c{chunk}` 无损重组。
- **输出契约校验与确定性事实守卫**：自动拦截对话包装前后缀、异常 Markdown 和过度膨胀并附带 `[RETRY OUTPUT CONTRACT]` 自动重试一次；通过正则比对日期/年份、数字与单位、引文编号、直接引语、技术标识与 `±15%` 长度波动，发现异常打告警而不静默覆盖。
- **独立队列 Worker**：基于 SQLite WAL 租约/心跳抢占，支持任务暂停、取消、断点续跑、过期租约崩溃恢复，以及针对单个分块的局部定向改写（`current_round_revision`）。
- **安全防护**：PBKDF2-HMAC-SHA256 密码哈希、`HttpOnly/SameSite=Lax` 会话 Cookie、写操作 CSRF 校验、登录限流锁定、独立 `secrets.json`（永不通过接口明文回传、默认排除在普通备份外）、HTTPS Base URL SSRF 拦截、安全 DOCX 压缩炸弹/宏/加密校验与保守 run 级格式回写。

## 本地快速运行

环境要求：Python 3.12+。在项目根目录运行 `python -m pip install -r requirements.txt` 安装依赖。

方式一（PowerShell 一键启动，内嵌本地开发 Worker）：

```powershell
.\scripts\start_local.ps1
```

方式二（手动分进程运行，模拟生产架构）：

```powershell
$env:AIGC_INIT_PASSWORD = "dev-local-pass-2026"
python -m backend.app --host 127.0.0.1 --port 8080
# 另开一个终端启动独立 Worker
python -m backend.worker
```

打开浏览器访问 `http://127.0.0.1:8080`，默认账号 `admin`，密码为 `AIGC_INIT_PASSWORD` 设置的值。

## 运行自动化测试

```powershell
python -m unittest discover -s tests -v
```

## 备份与恢复

```powershell
# SQLite Online Backup 一致性热备（默认不包含 secrets.json）
python -m scripts.backup --data-dir ./data --output-dir ./backups

# 校验 SHA-256 与 SQLite 完整性后恢复
python -m scripts.restore .\backups\aigc_backup_YYYYMMDD_HHMMSS.tar.gz --data-dir ./data
```
