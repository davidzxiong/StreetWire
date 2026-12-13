# StreetWire（路边社）

个人研究用的**信源聚合与情报处理管线**：把 X、雪球、财联社、官方公告、RSS 等渠道的路边社消息采集下来，做清洗、去重、重要性打分、可选的中文翻译与 LLM 摘要，最后汇总成本地可读的简报与看板。

> 仅供个人研究与信息整理，**不构成任何投资建议**。

## 功能

- **多源采集**：X / 雪球 / 财联社 / 官方公告（A股公告、FED、SEC EDGAR）/ Truth Social / Telegram / 华尔街见闻 / 金十 / RSS / 人工投喂，串行抓取并带熔断与降级（API 快路径 → 浏览器兜底）。
- **清洗入库**：URL 去跟踪参数、正文规范化、两级去重（内容哈希 + SimHash 聚类）、实体与持仓匹配、可解释的重要性打分，落 SQLite（含 FTS5 trigram 全文索引）。
- **加工层**：零 Token 的确定性规则摘要作为兜底，可挂接 OpenAI 兼容 LLM 做批量结构化加工；多 provider 串行容灾，HTTP 错误按 provider 自动切换。
- **双语支持**：英文情报自动翻译标题、摘要与正文段落，段落级翻译缓存（只翻增量），支持流式增量输出。
- **三档分级预加工**：短快讯合批翻译 / 长文要点提炼 / 持仓相关长文全文精译，可按重要度批量预热。
- **本地看板**：内置 HTTP 服务，含阅读抽屉、流式翻译进度、采集与加工状态、信源管理与熔断重置。
- **信源胜率排行榜**：基于事后验证结果统计命中率、共振/首发表现，给出信源取舍建议。
- **定时任务**：工作日 08:30 盘前、14:15 尾盘自动采集 + 加工 + 导出简报。
- **人工投喂**：微信小作文等文字或截图，本地 OCR（Windows 原生 WinRT OCR，回退 tesseract）后入库。

## 目录结构

```
StreetWire/
├── streetwire.py              # CLI 入口（fetch / status / export / serve / enrich ...）
├── intel_config.py            # 配置、信源校验、持仓与实体索引
├── intel_pipeline.py          # 采集编排：抓取 → 清洗 → 打分 → 入库
├── intel_cleaner.py           # 文本规范化、去重哈希、SimHash、语种识别、分句
├── intel_store.py             # SQLite 存储、迁移、查询、验证与统计
├── intel_llm.py               # LLM 加工层、provider 容灾、流式调用、分级提示词
├── intel_translator.py        # 双语翻译、段落缓存、三档分级预加工
├── intel_analytics.py         # 信源胜率排行等分析
├── intel_web.py               # 本地看板 HTTP 服务与 API
├── run_scheduled.py           # Windows 计划任务注册（08:30 / 14:15）
├── providers/                 # 各信源适配器（X、雪球、财联社、Telegram、OCR ...）
├── web/intel_dashboard.html   # 看板前端
├── tests/                     # 离线单元测试
├── rumor_sources.json         # 信源清单与采集/LLM 参数（SSOT）
├── llm.example.json           # LLM 配置模板（复制到 secrets/llm.json）
└── output/                    # 运行产物（数据库、简报、快照，已被 git 忽略）
```

## 环境要求

- **Windows**：原生 Chrome 登录流程、WinRT OCR、计划任务注册都依赖 Windows。
- **Python 3.11+**（开发与测试使用 3.13）。
- 本机安装 **Chrome**：X / 雪球的登录态复用本机 Chrome，隔离在 `secrets/browser_profile/`。
- 可选 **tesseract**：仅当系统 WinRT OCR 不可用时作为截图识别兜底。
- **上游工作区依赖**（硬依赖）：`intel_config.py` 在**导入时**就会加载 `../tools/config_loader.py`，并用 `../tools/portfolio_config.json` 做持仓/标的映射；缺失会直接 `ImportError`。本仓库默认位于该工作区内部（`<workspace>/StreetWire`），单独 clone 时需要自备同级 `tools/` 目录。
- 可选联动：`../tools/output/radar_snapshot.json` 与 `../tools/output/research_history.db` 用于补充价格/信号上下文，缺失时自动降级为空上下文，不影响采集入库。

## 安装

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt

# 仅在用 playwright 托管窗口登录时才需要
playwright install chromium
```

## 配置

| 位置 | 作用 |
| --- | --- |
| `rumor_sources.json` | 信源清单、抓取参数、LLM provider 链与分级参数（唯一配置源，启动时校验） |
| `secrets/llm.json` | LLM 密钥与 provider 覆盖配置，**不入库**，格式见 `llm.example.json` |
| `secrets/cookies.json` | 雪球等手动导出的 Cookie（可选） |
| `secrets/browser_profile/` | Chrome 隔离登录态，**不入库** |

LLM Key 的读取顺序是：`secrets/llm.json` → 各 provider 的 `api_key_env`（如 `GEMINI_API_KEY`、`DEEPSEEK_API_KEY`）→ 通用候选环境变量（`STREETWIRE_LLM_API_KEY`、`OPENAI_API_KEY`、`MOONSHOT_API_KEY`）。没有 Key 时自动退回零 Token 的规则加工模式。

首次登录 X / 雪球：

```powershell
python streetwire.py login --platform x        # 弹出隔离 Chrome，用小号登录一次即可
python streetwire.py login --platform xueqiu
```

## 使用

```powershell
python streetwire.py fetch                    # 拉取默认信源（daily 模式）
python streetwire.py fetch --platform x --source x_semianalysis
python streetwire.py status                   # 信源健康度与熔断状态
python streetwire.py export --hours 24        # 导出 Markdown 简报
python streetwire.py enrich --mode auto       # 结构化加工（有 Key 走 LLM，否则规则）
python streetwire.py translate --limit 10     # 英文情报翻译 + 中文摘要
python streetwire.py triage --hours 24        # 三档分级预加工
python streetwire.py leaderboard              # 信源胜率排行
python streetwire.py inbox --text "..."       # 人工投喂文字
python streetwire.py inbox --image shot.png   # 人工投喂截图（OCR）
python streetwire.py serve --port 8765        # 启动看板 http://127.0.0.1:8765
python streetwire.py reset --platform x       # 重置熔断
python streetwire.py schedule --install       # 注册工作日 08:30 / 14:15 定时任务
python streetwire.py schedule --dry-run       # 只看将要注册的命令
```

看板启动后浏览器会自动打开；采集、加工、翻译、分级都能从页面触发，并显示实时进度。

## 测试

```powershell
$env:PYTHONUTF8 = "1"      # 中文 Windows 必备，否则子进程 stdout 的编码会导致用例失败
python -m unittest discover -s tests -t .
```

测试全程离线（LLM 与网络都用 fake 响应替代），不需要 API Key。

其中旧库兼容用例会去 `../tools/daily_radar.py` 取模块做验证，该文件不在本仓库内；单独 clone 时这条用例会失败（不影响其余用例）。

## 数据与隐私

- `output/` 下的数据库、简报与快照都是运行产物，**不入库**（仅保留 `output/.gitkeep`）。
- `secrets/` 整个目录不入库：登录态、Cookie、API Key 都在这里。
- 代码里不写任何密钥，只从 `secrets/llm.json` 或环境变量读取。

## 合规说明

采集仅用于个人研究，请只用**专用小号**登录，遵守各平台的服务条款与访问频率限制；不绕过验证码、不抓取非公开内容、不对平台造成异常压力。信源内容版权归原作者所有。

## License

暂无开源许可证，默认保留所有权利。
