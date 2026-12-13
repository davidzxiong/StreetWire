# StreetWire（路边社）— 投研舆情与小作文情报平台方案设计

> **项目定位**：面向 `D:\Workspace\DDXResearch` 投研体系的 **P3 级独立舆情与传闻雷达模块**。聚焦“小作文冲击盘面”与“官方信息以非正式传闻形式抢跑”的实战痛点，通过 **分级信源管理 → 反爬可控的定向采集 → 确定性清洗与持仓穿透 → 独立历史库沉淀 → 本地高密度信息流看板**，将碎片化市场噪音转化为可溯源、可验证、可与盘面定价对照的投研情报流。

---

## 一、项目定位与命名（StreetWire / 路边社）

### 1.1 英文命名释义
* **正式项目名**：**StreetWire**（目录：`D:\Workspace\DDXResearch\StreetWire\`）
* **语义设计**：
  * **Street**：一语双关——既指中文语境的“路边社 / 街头传闻”，也呼应华尔街买方与交易台行话 **"the Street"**（市场一线共识与交易台风声）。
  * **Wire**：指代金融终端时代最经典的 **News Wire / Squawk Wire**（电报快讯线），体现时效性、分级路由与交易级可读性。

### 1.2 对标顶级资管与私募的核心设计原则
参考海外多策略对冲基金（依赖 Bloomberg ASKB、Newsquawk、RavenPack、AlphaSense、Dataminr 的事件驱动架构）及国内一线主观/量化私募舆情平台实践，**StreetWire** 不做“纯爬虫 + 信息流水账”，而是锚定以下 **5 项机构级能力**：

1. **静态分级 + 动态胜率审计（Tiering & Hit-Rate Audit）**
   * 所有信源在接入时赋予初始可信等级（`T0`–`T3`），同时通过人工“证实 / 证伪 / 噪音”事后打标流水，为后续计算各信源历史命中率（Hit Rate）与抢跑时间差（Lead Time）留出完整数据结构。
2. **两级去重与“独立信源共振”识别（Deduplication & Corroboration）**
   * A 股与海外社媒的最大噪音在于“同一条谣言经数十个账号/频道复制放大”。系统区分“单一信源病毒转发”与 **“2 个以上独立信源交叉提及”**，将重复搬运自动折叠并显式标注独立信源数。
3. **持仓与七大核心赛道实体穿透（Entity & Portfolio Resolution）**
   * 只读联动工作区单一事实来源 [portfolio_config.json](file:///d:/Workspace/DDXResearch/tools/portfolio_config.json)，自动把传闻中的代码、简称与行业黑话映射至 `L1 底仓`、`L2 机动仓`、`Watchlist`、`core_universe` 与 `global_macro_anchors`，第一时间回答“这条传闻跟我哪笔持仓、哪个观察锚有关”。
4. **盘面 Price-In 联动对照（Price-In Context）**
   * 只读读取现有 [radar_snapshot.json](file:///d:/Workspace/DDXResearch/tools/output/radar_snapshot.json) 与 [research_history.db](file:///d:/Workspace/DDXResearch/tools/output/research_history.db) 中的最新行情快照，在命中持仓的情报卡片上直接显示当日/近期涨跌幅与信号状态，防止被“涨完之后看图编小作文”误导追高。
5. **强溯源与防污染物理隔离（Provenance & Isolation）**
   * 每一条入库情报强制保留原文、首发时间戳、信源等级与原始 URL；整个 StreetWire 独立成目录、独立建库，**严禁自动修改** [verified_fundamentals.json](file:///d:/Workspace/DDXResearch/tools/verified_fundamentals.json) 或现有交易风控参数。

---

## 二、既定架构决策清单

以下为已拍板锁定的核心工程决策，后续编码严格依此执行：

| 决策维度 | 锁定方案 | 工程含义与约束 |
|---|---|---|
| **1. 首批信源范围** | **X + 雪球 + 财联社电报** | 首批上线 `@realDonaldTrump` 等 X 账号、雪球指定大 V UID（模板占位）、财联社电报；**微信生态暂不做**，其余高价值源纳入第九章 TODO Backlog |
| **2. X / 雪球采集路线** | **方案 B 先行**（本机 **Chrome** + `playwright`） | 复用本机已安装的 Chrome（`channel="chrome"`），绑定独立隔离目录 `StreetWire/secrets/browser_profile/`；小号手动登录一次持久化会话 + Network Response 拦截 JSON；严禁使用主力账号、严禁绕过验证码 |
| **3. 清洗与加工策略** | **脚本入库先行，LLM 加工待定** | 第一阶段采用纯确定性规则完成正文清洗、两级去重、实体/持仓匹配与可解释打分后直接入库（零 Token 成本）；数据库预先保留 `llm_*` 字段，后续可无缝挂载大模型批处理 |
| **4. 存储隔离方案** | **新建独立 SQLite 数据库** | 数据落盘至 `StreetWire/output/intel_history.db`（开启 WAL 模式 + FTS5 全文索引），与 `tools/output/research_history.db` 彻底物理隔离 |
| **5. 交互展示形态** | **本地 Web 看板为主 + CLI 为辅** | 使用 Python 3.13 标准库 `ThreadingHTTPServer` 仅监听 `127.0.0.1:8765`，单页 HTML/CSS/Vanilla JS（零 Node/npm 构建链），提供刷流、多维过滤、表单管源与证实/证伪打标 |
| **6. 目录与依赖边界** | **独立文件夹收敛** | 全部代码、配置、隔离凭据与产出置于 `D:\Workspace\DDXResearch\StreetWire\`；既有 [tools/](file:///d:/Workspace/DDXResearch/tools/) 保持零第三方依赖纯净性，仅由 `StreetWire` 单向只读引用其配置与行情快照 |

---

## 三、整体架构图与目录规划

### 3.1 系统数据流图

```mermaid
flowchart TD
    subgraph SSOT["0. 配置与只读外部锚"]
        SRC["StreetWire/rumor_sources.json<br/>信源注册表(T0-T3/占位账号/别名词表)"]
        PORT["../tools/portfolio_config.json<br/>(只读) L1/L2持仓/观察池/七大板块/宏观锚"]
        RADAR["../tools/output/radar_snapshot.json<br/>(只读) 最新行情涨跌与信号快照"]
        SEC["StreetWire/secrets/browser_profile/<br/>Chrome 隔离登录态 (gitignored)"]
    end

    subgraph Ingest["1. 分级采集层 (providers/)"]
        C1["intel_cls.py<br/>财联社电报(标准库 urllib + SHA1/MD5签名)"]
        C2["intel_x.py<br/>X 采集(Chrome Playwright + UserTweets拦截)"]
        C3["intel_xueqiu.py<br/>雪球采集(Cookie快路径 + Chrome降级拦截)"]
    end

    subgraph Process["2. 确定性清洗与匹配管线 (intel_cleaner.py)"]
        P1["正文标准化 & 时区统一(UTC+8)"]
        P2["两级去重(item_uid/SHA256 + 48h SimHash折叠)"]
        P3["持仓/核心池实体穿透 + 确定性重要度打分"]
    end

    subgraph Store["3. 独立存储层 (intel_store.py)"]
        DB["StreetWire/output/intel_history.db<br/>5张核心表 + FTS5全文索引 (WAL模式)"]
    end

    subgraph Present["4. 展示与操作接口"]
        WEB["intel_web.py + web/intel_dashboard.html<br/>本地看板 (127.0.0.1:8765)"]
        CLI["streetwire.py<br/>CLI (login / fetch / status / export / serve)"]
        MD["StreetWire/output/rumor_brief.md<br/>分级情报简报(供AI对话深研)"]
    end

    SRC --> C1 & C2 & C3 & P3
    SEC --> C2 & C3
    PORT --> P3
    C1 & C2 & C3 -->|"熔断保护"| P1
    P1 --> P2 --> P3 --> DB
    RADAR -.->|"只读Price-In参考"| WEB
    DB <--> WEB
    DB --> CLI --> MD
    WEB <-->|"双向同步信源增删改"| SRC
```

### 3.2 目录与文件职责清单

```text
D:\Workspace\DDXResearch\StreetWire\
├── .gitignore                        # 忽略 secrets/、output/intel_history.db*、__pycache__/
├── StreetWire_方案设计.md             # 本文档（架构与实施蓝图）
├── rumor_sources.json                # [SSOT] 信源配置与自定义实体别名（与看板双向同步）
├── secrets\                          # [gitignored] 敏感凭据隔离区
│   ├── browser_profile\              # Chrome 独立用户数据目录（与日常个人浏览器隔离）
│   └── cookies.json                  # 可选：雪球/X 手动导入 Cookie 备份
├── output\                           # 本地持久化与简报产出目录
│   ├── intel_history.db              # [gitignored] 独立 SQLite 数据库（WAL + FTS5）
│   ├── rumor_brief.md                # 导出的 Markdown 分级情报简报
│   └── rumor_snapshot.json           # 结构化导出快照
├── providers\                        # 平台采集适配器包
│   ├── __init__.py
│   ├── intel_base.py                 # 统一 IntelRecord 数据结构、熔断器与随机节流工具
│   ├── intel_cls.py                  # 财联社电报适配器
│   ├── intel_x.py                    # X(Twitter) Chrome Playwright 适配器
│   └── intel_xueqiu.py               # 雪球双模适配器（Cookie 快路径 + Chrome 兜底）
├── web\
│   └── intel_dashboard.html          # 单页本地看板 UI（零前端构建依赖）
├── intel_config.py                   # 配置校验、读写 SSOT、合并 portfolio_config 词表
├── intel_cleaner.py                  # 文本清洗、SHA256 + SimHash 去重、实体穿透、重要度打分
├── intel_store.py                    # SQLite 初始化、幂等写入、FTS5 查询、打标与审计统计
├── intel_web.py                      # 本地 HTTP 服务（127.0.0.1:8765）与后台同步任务互斥锁
├── streetwire.py                     # 统一 CLI 入口（login / fetch / status / export / serve）
└── tests\
    └── test_streetwire_pipeline.py   # 全离线单元测试（Mock 网络/DOM/JSON、去重、DB、API）
```

---

## 四、信源注册表 SSOT（`StreetWire/rumor_sources.json`）与首批占位配置

所有信源由 `rumor_sources.json` 统一治理，既支持文本编辑器手改，也支持在本地看板 **Tab 2（信源管理台）** 表单增删改后自动校验写回。

### 4.1 初始配置模板（含首批占位账号）

```json
{
  "meta": {
    "version": "p3.0",
    "browser_channel": "chrome",
    "browser_profile_dir": "secrets/browser_profile",
    "default_lookback_hours": 24,
    "simhash_max_distance": 6,
    "simhash_window_hours": 48,
    "llm_enrichment": {
      "enabled": false,
      "provider": "tbd"
    }
  },
  "tier_definitions": {
    "T0": { "label": "官方/法定公告", "weight": 100, "color": "#22c55e" },
    "T1": { "label": "高胜率一手/关键决策者", "weight": 80, "color": "#3b82f6" },
    "T2": { "label": "专业快讯/深度大V", "weight": 55, "color": "#f59e0b" },
    "T3": { "label": "路边社/匿名小作文", "weight": 25, "color": "#ef4444" }
  },
  "sources": [
    {
      "id": "x_realDonaldTrump",
      "platform": "x",
      "handle": "realDonaldTrump",
      "name": "Donald J. Trump",
      "tier": "T1",
      "sectors": ["宏观/地缘", "有色/化工", "国产半导体", "港股Beta"],
      "enabled": true,
      "mode": "daily",
      "max_items_per_run": 20,
      "note": "关税/制裁/美联储表态触发跨资产定价；注意部分贴文首发 Truth Social，需与快讯搬运源互补"
    },
    {
      "id": "x_firstsquawk",
      "platform": "x",
      "handle": "FirstSquawk",
      "name": "First Squawk（占位示例）",
      "tier": "T2",
      "sectors": ["宏观/地缘", "债市/宏观", "有色/化工"],
      "enabled": true,
      "mode": "daily",
      "max_items_per_run": 25,
      "note": "海外宏观与白宫/美联储突发搬运占位源，可在看板随时替换为 DeItaone 等同类账号"
    },
    {
      "id": "x_semianalysis",
      "platform": "x",
      "handle": "SemiAnalysis_",
      "name": "SemiAnalysis（占位示例）",
      "tier": "T1",
      "sectors": ["光模块/海外算力", "国产半导体"],
      "enabled": true,
      "mode": "daily",
      "max_items_per_run": 15,
      "note": "海外算力链、GPU/光模块供应链深度产业信源占位，可在看板自由增删"
    },
    {
      "id": "x_rumor_placeholder",
      "platform": "x",
      "handle": "replace_with_your_kol",
      "name": "X路边社占位模板",
      "tier": "T3",
      "sectors": ["全市场"],
      "enabled": false,
      "mode": "on_demand",
      "max_items_per_run": 15,
      "note": "占位模板：填入目标 X 账号 handle 并启用即可"
    },
    {
      "id": "cls_telegraph",
      "platform": "cls",
      "handle": "telegraph",
      "name": "财联社电报",
      "tier": "T2",
      "sectors": ["全市场"],
      "enabled": true,
      "mode": "daily",
      "max_items_per_run": 80,
      "only_red_or_important": false,
      "note": "A/H 盘中及盘后最快中文结构化快讯基线，自带加红等级与关联股票代码"
    },
    {
      "id": "xq_kol_placeholder_1",
      "platform": "xueqiu",
      "handle": "1000000001",
      "name": "雪球产业大V占位1（待填UID）",
      "tier": "T2",
      "sectors": ["光模块/海外算力", "国产半导体"],
      "enabled": false,
      "mode": "daily",
      "max_items_per_run": 20,
      "note": "将 handle 替换为雪球主页 URL /u/<数字UID> 并将 enabled 设为 true"
    },
    {
      "id": "xq_kol_placeholder_2",
      "platform": "xueqiu",
      "handle": "1000000002",
      "name": "雪球路边社占位2（待填UID）",
      "tier": "T3",
      "sectors": ["创新药/CXO", "有色/化工"],
      "enabled": false,
      "mode": "on_demand",
      "max_items_per_run": 20,
      "note": "高频传闻/情绪源占位模板，默认仅按需拉取"
    }
  ],
  "custom_entity_aliases": {
    "sz300308": ["中际旭创", "旭创", "300308", "CPO龙头"],
    "sz300502": ["新易盛", "300502", "易盛"],
    "sz159516": ["半导体设备ETF国泰", "159516", "半导体设备"],
    "sh588200": ["科创芯片ETF嘉实", "588200", "科创芯片"],
    "sz159316": ["港股通创新药ETF易方达", "159316", "港股创新药"],
    "hk01810": ["小米集团-W", "小米", "01810", "SU7", "YU7", "雷军"],
    "sh603259": ["药明康德", "药明", "603259", "生物安全法案"],
    "sh601899": ["紫金矿业", "紫金", "601899"],
    "105.NVDA": ["英伟达", "Nvidia", "NVDA", "Blackwell", "Rubin", "黄仁勋"],
    "105.LITE": ["Lumentum", "LITE"],
    "106.COHR": ["Coherent", "COHR"]
  },
  "sector_keywords": {
    "光模块/海外算力": ["光模块", "CPO", "800G", "1.6T", "EML", "硅光", "光芯片", "GB200", "GB300", "CapEx", "Coherent", "Lumentum"],
    "国产半导体": ["光刻机", "出口管制", "实体清单", "国产替代", "先进制程", "HBM", "北方华创", "中微公司", "拓荆科技", "中芯国际"],
    "创新药/CXO": ["FDA", "BD出海", "临床数据", "医保谈判", "集采", "ASCO", "ESMO", "CXO", "生物安全"],
    "有色/化工": ["铜矿", "电解铝", "碳酸锂", "六氟磷酸锂", "原油", "OPEC", "黄金", "关税"],
    "债市/宏观": ["央行", "MLF", "降准", "降息", "国债", "特别国债", "FOMC", "Fed", "Powell", "CPI", "非农", "tariff"]
  }
}
```

### 4.2 自动词表合并机制
`intel_config.py` 在加载时自动以**只读方式**解析 [portfolio_config.json](file:///d:/Workspace/DDXResearch/tools/portfolio_config.json)：
* 自动导入 `l1_holdings`、`l2_contracts`、`watchlist`、`core_universe`、`etf_penetration`（前三大底层权重股）与 `global_macro_anchors` 的代码和中文名称。
* 冲突时以 `rumor_sources.json` 中的 `custom_entity_aliases` 作为追加扩展，不修改原持仓配置文件。

---

## 五、独立 SQLite 数据库 Schema（`StreetWire/output/intel_history.db`）

数据库启动时执行 `PRAGMA journal_mode=WAL;` 与 `PRAGMA foreign_keys=ON;`，确保后台异步抓取写入时，本地 Web 看板并发查询不阻塞。

### 5.1 核心表结构

| 表名 | 核心字段 | 主键 / 约束 | 作用说明 |
|---|---|---|---|
| **`intel_sources`** | `source_id`, `platform`, `handle`, `name`, `tier`, `sectors_json`, `enabled`, `mode`, `last_cursor`, `last_fetched_at`, `consecutive_failures`, `circuit_state`, `last_error`, `updated_at` | `PRIMARY KEY (source_id)` | 记录信源运行态、增量水位线（最新 `tweet_id` / `ctime`）与熔断状态（`OK` / `WARN` / `TRIPPED_AUTH` / `TRIPPED_RATE_LIMIT`） |
| **`intel_items`** | `id`, `item_uid`, `source_id`, `platform`, `author_name`, `source_tier`, `published_at`, `fetched_at`, `title`, `raw_text`, `clean_text`, `url`, `media_urls_json`, `metrics_json`, `content_hash`, `simhash`, `dup_of_id`, `matched_symbols_json`, `matched_sectors_json`, `importance_score`, `is_read`, `is_starred`, `verify_status`, `user_note`, `llm_status`, `llm_summary`, `llm_event_key`, `llm_polarity`, `llm_payload_json` | `id INTEGER PK`, `UNIQUE (item_uid)` | 情报主表；`item_uid` 格式为 `{platform}:{external_id}` 实现严格幂等入库；`dup_of_id` 指向 48h 内最早的同义主条目；`llm_*` 列本期置 `NULL / pending` 预留 |
| **`intel_item_symbols`** | `item_id`, `code`, `name`, `portfolio_bucket`, `match_keyword` | `PRIMARY KEY (item_id, code)` | 标的倒排索引表，`portfolio_bucket` 取值 `L1` / `L2` / `WATCHLIST` / `CORE` / `MACRO` / `MARKET`，支撑毫秒级持仓过滤 |
| **`intel_fetch_runs`** | `run_id`, `trigger`, `target_platform`, `started_at`, `finished_at`, `status`, `summary_json` | `PRIMARY KEY (run_id)` | 审计每次拉取的触发来源、单源新增/去重/耗时与异常，驱动看板顶部 Source Audit Trail |
| **`intel_verifications`** | `id`, `item_id`, `source_id`, `status`, `evidence_url`, `note`, `created_at` | `id INTEGER PK` | 事后证实（`confirmed`）、证伪（`refuted`）、噪音（`noise`）审计流水，用于后续统计信源真实 Hit Rate |
| **`intel_items_fts`** | `title`, `clean_text`, `author_name` | `FTS5` 虚表（`content='intel_items'`） | 通过 SQLite Trigger 与 `intel_items` 自动同步，提供毫秒级本地全文检索 |

---

## 六、三大采集适配器工程细节与反爬/熔断策略

全部适配器继承 `providers/intel_base.py` 约定的统一接口 `fetch_source(source_cfg, cursor, context) -> FetchResult`，输出标准 `IntelRecord`，并共用统一熔断器。

### 6.1 财联社电报适配器（`providers/intel_cls.py`）
* **协议与签名**：基于 Python 标准库 `urllib.request`，按 Web 端公开参数构造请求字典（含 `app=CailianpressWeb`、`os=web`、`sv`、`last_time` 等），按键名 ASCII 升序拼接为 `k1=v1&k2=v2...`，执行 `MD5(SHA1(query))` 生成 32 位小写 `sign`。
* **双端点容灾**：主端点使用 `/v1/roll/get_roll_list`（支持 `last_time` 游标增量翻页）；若接口字段变更或限流，自动降级至 `/api/cache?name=telegraph`。
* **高价值结构化提取**：
  * 提取 `level`（财联社 `A/B` 级加红电报标记，直接映射至排序加权）。
  * 直接吸收响应体中的 `stock_list` 与 `subjects` 题材标签，经 `normalize_code` 标准化后并入实体映射。
* **节流控制**：单次最多抓取 2–3 页，页间等待 `1.0–2.0s` 随机抖动；碰到已小于等于 `last_cursor` 的时间戳立即停止翻页。

### 6.2 X (Twitter) 适配器（`providers/intel_x.py`，Chrome 方案 B）
* **一次性的隔离登录初始化**：
  * 执行 `python StreetWire/streetwire.py login --platform x`。
  * 通过 `playwright` 启动本机 **Chrome**（`launch_persistent_context(user_data_dir="StreetWire/secrets/browser_profile", channel="chrome", headless=False)`），打开 `https://x.com/login`。
  * 用户在独立 Chrome 窗口中用 **专用小号** 手动完成登录与可能的人机检查（脚本不接触账号密码，不尝试自动化破解任何验证）；看到首页时间线后在控制台回车，浏览器会话即长期落盘在该独立目录中，与日常个人 Chrome 数据完全隔离。
* **数据捕获方式（Network Response 拦截为主 + DOM 兜底）**：
  * 常规拉取时优先无头启动同一 `browser_profile`（支持 `--headed` 参数切换可见窗口排查）。
  * 访问 `https://x.com/<handle>` 前挂载 `page.on("response")`，过滤 URL 匹配 `UserTweets` 的 GraphQL 响应包，直接解析原生 JSON（精准抽取 `rest_id`、`full_text`、`created_at`、引用推文 `quoted_status_result`、转发原文、媒体图片 URL、浏览/转赞评计数）。
  * 仅当滚屏 1–2 次仍未捕获 `UserTweets` 包时，才降级解析 `article[data-testid="tweet"]` DOM 节点。
* **反风控与硬熔断红线**：
  * **严禁并发**：X 平台严格串行逐账号抓取（`concurrency = 1`），账号之间随机等待 `4–9 秒`，单账号最多滚动 1–2 屏，遇到 `rest_id <= last_cursor` 立即终止翻页。
  * **状态机硬熔断**：一旦检测到跳转至 `/i/flow/login`、账户锁定页、Challenge 挑战页或接口返回 `401 / 403 / 429`：**立即中止当前 X 平台后续所有账号的抓取**，将状态标记为 `TRIPPED_AUTH` 或 `TRIPPED_RATE_LIMIT`，在看板顶部红色警报提示人工重新运行 `login` 或暂停冷却，绝不死循环重试或绕过反爬验证。

### 6.3 雪球适配器（`providers/intel_xueqiu.py`）
* **双模采集（快路径 + Chrome 兜底）**：
  * **快路径**：使用标准库 `urllib` + `HTTPCookieProcessor`，先请求 `https://xueqiu.com` 获取访客 Cookie（若 `StreetWire/secrets/cookies.json` 配有手动导出的 `xq_a_token` 则优先注入），再请求 `https://xueqiu.com/v4/statuses/user_timeline.json?user_id=<uid>&page=1&type=0&count=20`。
  * **Chrome 降级兜底**：若快路径遇到 `400 / 403`、返回空列表或签名验证报错，自动复用 `StreetWire/secrets/browser_profile`（可通过 `login --platform xueqiu` 提前登录一次雪球小号），访问 `https://xueqiu.com/u/<uid>` 并拦截 `user_timeline.json` 网络响应。
* **内容解析**：清洗 HTML 标签保留可读段落，提取 `$标的名(代码)$` 原生标记，并自动拼接“评论 + 被转发原帖（`retweeted_status`）”上下文，完整保留雪球常见的二次转发小作文原文。
* **节流与熔断**：单源页间随机等待 `2–4s`，遇风控滑块/验证码页立刻熔断并记为 `TRIPPED_AUTH`。

---

## 七、清洗、去重、实体穿透与确定性排序管线（`intel_cleaner.py`）

在暂不接入 LLM 的前提下，所有原始条目统一走 5 步纯确定性流水线：

1. **文本规范化与元数据补齐**
   * HTML 转纯文本并保留段落换行；剥离 URL 追踪参数（`utm_*`、`?s=20`、`?t=` 等）；统一中英文常见全角符号与空白；将源时间统一转换为 `YYYY-MM-DD HH:MM:SS+08:00`（`published_at`），并与入库时间 `fetched_at` 严格区分。
2. **两级去重（核心去噪）**
   * **一级精确去重**：通过 `item_uid` 拦截同源重复拉取；通过标准化正文 `SHA256` 拦截完全一致的跨源搬运。
   * **二级近似去重（跨源共振折叠）**：基于中文 2-gram + 英文词元生成 64-bit `SimHash`，与数据库最近 **48 小时** 内记录计算海明距离（默认阈值 `≤ 6`）。命中近似重复时**不丢弃**，而是将新条目的 `dup_of_id` 指向最早那条主记录，从而把多个来源的“同一则传闻”聚合统计出 `独立信源数` 与 `转发频次`。
3. **持仓与七大板块实体穿透**
   * 合并财联社/雪球/X 原生提取代码、合并后的 [portfolio_config.json](file:///d:/Workspace/DDXResearch/tools/portfolio_config.json) 字典与 `rumor_sources.json` 别名/板块关键词表，对标题与正文执行全扫描。
   * 遵循 [AGENTS.md](file:///d:/Workspace/DDXResearch/Docs/AGENTS.md) 规范，所有命中标的统一渲染为 **`名称（纯代码）`**（例如 `中际旭创（300308）`、`港股通创新药ETF易方达（159316）`、`小米集团-W（01810.HK）`），绝不展示孤立裸代码，并写入 `intel_item_symbols` 倒排表。
4. **可解释重要度排序分（`importance_score`，`0–100`）**
   * 在未引入 LLM 前，保证最关键信息自动排到看板前列：
     $$\text{Score} = 0.45 \times W_{\text{tier}} + 0.35 \times W_{\text{portfolio}} + 0.15 \times W_{\text{corroboration}} + 0.05 \times W_{\text{boost}}$$
     * `W_tier`：`T0=100`、`T1=80`、`T2=55`、`T3=25`
     * `W_portfolio`：命中 `L1/L2` 持仓得 `100`；命中 `Watchlist/core_universe` 得 `75`；命中 `global_macro_anchors` 得 `60`；仅命中板块关键词得 `40`；未命中得 `15`
     * `W_corroboration`：跨独立信源聚合数（1 源=`20`，2 源=`65`，≥3 源=`100`）
     * `W_boost`：财联社 `A/B` 加红快讯或 X 高互动突发推文额外加分
5. **只读盘面 Price-In 参考联动**
   * 看板渲染命中的 `L1/L2/Watchlist` 标的标签时，只读读取本地 `../tools/output/radar_snapshot.json` 最近一次快照中的现价、涨跌幅与四色信号灯，在标签旁以轻量徽章展示（如 `中际旭创（300308）· L2 · 最新 +2.1%`），一眼识别是否“盘面已先涨后出小作文”。

---

## 八、本地 Web 看板（`127.0.0.1:8765`）与 CLI 交互规范

### 8.1 本地 Web 看板设计（`intel_web.py` + `web/intel_dashboard.html`）

运行 `python StreetWire/streetwire.py serve` 后自动启动本地服务并打开浏览器，纯标准库实现、零前端构建工具、默认仅绑定本机回环地址 `127.0.0.1`。

* **顶部全局状态条（Source Audit Trail & 操作区）**：
  * 实时显示各平台健康指示灯：`X` / `雪球` / `财联社`（🟢正常 + 上次同步时间 / 🔴熔断需重登 + 原因提示）。
  * 右侧操作按钮：**[立即拉取全部]**、平台单拉下拉菜单（带后端 `threading.Lock` 互斥锁防止连续点击并发撞风控，轮询展示进度条）、**[导出简报 MD]**。
* **Tab 1：信息流工作台（主刷流页面）**：
  * **左侧筛选栏**：可信等级（`T0/T1/T2/T3`）、平台（`X/雪球/财联社`）、持仓相关性（`全部` / `🎯 仅看 L1+L2 持仓` / `📌 观察池与核心赛道` / `🌍 宏观先导`）、时间窗（`6h / 24h / 3d / 7d / 30d`）、排序（`最新时间` / `重要度优先`）、开关（`折叠重复搬运` 默认开启、`仅看未读`、`仅看标星`）。
  * **顶部检索框**：直接走 SQLite `FTS5` 毫秒级搜索全文与作者。
  * **右侧信息流卡片**：
    * 头部：可信等级色标 + 平台图标 + 作者名 + 精确/相对时间 + `🔗 关联 N 源` 折叠展开按钮。
    * 内容：标题 + 清洗正文（超长折叠，点击展开全文）+ 媒体图片缩略图/链接 + 命中标的胶囊（带只读涨跌幅）+ 板块标签。
    * 底部操作：`↗ 原文` | `☆ 标星` | `✓ 已读` | `📋 复制Markdown块（直接贴给AI核验）` | 事后审计打标（`✅ 证实` / `❌ 证伪` / `🗑️ 噪音`）。
* **Tab 2：信源管理台（Source Manager）**：
  * **新增/编辑信源表单**：选择平台（`x / xueqiu / cls`）→ 输入账号 Handle 或雪球 UID → 填写显示名称 → 选择可信等级（`T1 / T2 / T3`）→ 勾选赛道标签 → 填写备注 → 保存。提交后由后端严格校验并**双向写回 `rumor_sources.json` 与 `intel_sources` 表**。
  * **源状态表**：启停开关、行内调整 `Tier`、查看单源抓取值与熔断状态、一键重置熔断计数。
* **Tab 3：TODO 信源池与验证复盘台（Backlog & Audit）**：
  * 展示第九章的高价值候选信源清单（可勾选笔记）以及已标星/待验证传闻的追踪视图与各信源证实/证伪统计。

### 8.2 后端 REST API 契约

| 方法与路径 | 用途 | 核心参数 / 载荷 |
|---|---|---|
| `GET /api/items` | 分页与多维查询情报流 | `tiers`, `platforms`, `bucket`, `symbol`, `sector`, `since_hours`, `q`, `only_unread`, `only_starred`, `collapse_dups`, `sort`, `limit`, `offset` |
| `GET /api/items/{id}/duplicates` | 获取某主条目的全部折叠转载来源 | 返回 `dup_of_id = id` 的原始列表 |
| `PATCH /api/items/{id}` | 更新阅读、标星与事后证实/证伪状态 | `is_read`, `is_starred`, `verify_status` (`unverified/confirmed/refuted/noise`), `user_note`, `evidence_url` |
| `GET /api/sources` | 查询全部信源配置与运行态 | 合并 `rumor_sources.json` 与 `intel_sources` 状态 |
| `POST /api/sources` / `PATCH /api/sources/{id}` / `DELETE /api/sources/{id}` | 看板增删改信源（双向写回 SSOT） | `platform`, `handle`, `name`, `tier`, `sectors`, `enabled`, `mode`, `note` |
| `POST /api/sources/{id}/reset-circuit` | 人工刷新登录态后手动解除熔断 | 重置 `consecutive_failures=0`, `circuit_state='OK'` |
| `POST /api/fetch` | 异步触发一次采集任务（带互斥锁） | `platform` (`all/x/xueqiu/cls`) 或 `source_id` |
| `GET /api/fetch/status` | 轮询当前拉取进度与最近审计日志 | 返回当前任务状态与 `intel_fetch_runs` 最近记录 |
| `GET /api/stats` | 返回看板顶栏统计与平台健康度 | 未读数、持仓命中数、各平台熔断状态、证实/证伪统计 |
| `POST /api/export` | 立即生成 `output/rumor_brief.md` | `hours`, `tiers` |

### 8.3 CLI 命令速查（`StreetWire/streetwire.py`）

```powershell
# 1. 首次使用或会话过期后：弹出隔离 Chrome 窗口手动登录小号
python StreetWire/streetwire.py login --platform x
python StreetWire/streetwire.py login --platform xueqiu

# 2. 按需拉取（支持全量、单平台、单信源与 --headed 调试）
python StreetWire/streetwire.py fetch
python StreetWire/streetwire.py fetch --platform cls
python StreetWire/streetwire.py fetch --source x_realDonaldTrump --headed

# 3. 检查信源健康度、熔断状态与数据库条数
python StreetWire/streetwire.py status

# 4. 导出近 24 小时高优情报简报（Markdown）
python StreetWire/streetwire.py export --hours 24 --tiers T0,T1,T2

# 5. 启动本地信息流看板（默认 http://127.0.0.1:8765 并自动打开浏览器）
python StreetWire/streetwire.py serve --port 8765
```

---

## 九、高价值信源与功能 TODO 清单（Backlog）

以下信源与能力有意在首批范围之外暂列 TODO，待一期骨架稳定后按 ROI 分批接入：

### 9.1 候选高价值信源 TODO
1. **Truth Social（Trump 第一手首发源）**：Trump 涉关税、美联储、中美科技限制的言论多首发于 Truth Social，X 端常有分钟级延迟。后续可接入公开镜像或高质量秒级财经搬运源互补。
2. **T0 官方公告与监管 RSS 直连**：
   * 复用既有 [fundamentals.py](file:///d:/Workspace/DDXResearch/tools/providers/fundamentals.py) 拉取的 A/H 官方公告并写入 `intel_history.db` 作为 `T0` 基准线，实现“传闻 vs 公告”同屏对比。
   * 接入美联储（Fed Press Releases RSS）、SEC EDGAR（覆盖 `英伟达（105.NVDA）`、`博通（105.AVGO）`、`Lumentum（105.LITE）`、`Coherent（106.COHR）` 等海外算力锚的 8-K 公告流）。
3. **Telegram 公开频道（极低反爬、高信息密度）**：抓取免登录 `t.me/s/<channel>` 公开页面，覆盖全球宏观快讯与供应链情报频道。
4. **国内专业财经快讯互补**：华尔街见闻快讯、金十数据（美债/原油/CPI/非农数据发布秒级流）。
5. **垂直硬核产业媒体 RSS**：SemiAnalysis（海外 AI 算力与光模块）、TrendForce / DigiTimes（半导体与存储供应链）、医药魔方 / 药时代（创新药 BD 与临床进展）、SMM 上海有色网（铜/锂/电解液产业链动态）。
6. **微信生态远期方案（人工投喂收件箱 + 桥接）**：
   * 绝不做微信外挂 Hook；后续在看板增加 **“小作文投喂框”**（直接粘贴微信群文字或拖入微信群截图本地 OCR 入库），公众号则通过独立 `WeWe-RSS` 等标准化 RSS 桥接接入。

### 9.2 能力演进 TODO
* **Phase 2 — LLM 异步结构化加工层**：消费 `intel_items` 中 `llm_status='pending'` 的增量条目，生成事件聚类键（`llm_event_key`）、去水分摘要、多空方向与符合 [AGENTS.md](file:///d:/Workspace/DDXResearch/Docs/AGENTS.md) 规范的“可验证/证伪标准”。
* **Phase 2 — `daily_radar.py` 轻量可选联动**：在日常体检报告末尾增加“近 24 小时持仓相关高优路边社摘要”可选区块。
* **Phase 3 — 信源胜率排行榜**：基于 `intel_verifications` 统计每个信源的 `Hit Rate` 与噪音率，自动给出晋升/降级/静默建议。

---

## 十、分阶段实施路线、风控红线与验收标准

### 10.1 实施里程碑（待确认启动后执行）

| 阶段 | 交付内容 | 验收标准 |
|---|---|---|
| **Step 1：骨架、SSOT 与独立存储** | `.gitignore`、`rumor_sources.json`、`intel_config.py`、`intel_store.py`、`intel_cleaner.py`、`providers/intel_base.py` | 离线单元测试通过：Schema 校验、幂等入库、SimHash 48h 去重折叠、持仓别名匹配（代码必带名称）、FTS5 检索 |
| **Step 2：财联社接入与 CLI 闭环** | `providers/intel_cls.py`、`streetwire.py`（`fetch/status/export`） | 实测拉取财联社实时电报写入 `intel_history.db`，正确提取 `stock_list` 与加红等级并导出 `rumor_brief.md` |
| **Step 3：安装 `playwright` + 接入 X 与雪球** | 安装 `playwright`（复用本机 Chrome）、实现 `login` 流程 + `providers/intel_x.py` + `providers/intel_xueqiu.py` | 实测独立 Chrome Profile 登录、`@realDonaldTrump` 与雪球 UID 增量抓取、触发登录墙/429 时立即熔断不死循环 |
| **Step 4：本地 Web 看板 + 端到端回归** | `intel_web.py`、`web/intel_dashboard.html`、`tests/test_streetwire_pipeline.py` | `http://127.0.0.1:8765` 实测刷流、过滤、表单增删改写回 SSOT、一键异步拉取、打标，且既有 [tools/tests/](file:///d:/Workspace/DDXResearch/tools/tests/) 零回归 |

### 10.2 投研风控与操作红线
1. **严格数据隔离**：StreetWire 的任何传闻、未证实小作文**严禁自动写入** [verified_fundamentals.json](file:///d:/Workspace/DDXResearch/tools/verified_fundamentals.json) 或覆盖交易止损线；`T2/T3` 信源仅作为“触发查证或风险预警”雷达，不可单独作为开仓依据。
2. **交易时段纪律对齐**：遵循 [AGENTS.md](file:///d:/Workspace/DDXResearch/Docs/AGENTS.md) 三时段隔离——推荐日常定时/集中刷流窗口放在 **08:30（盘前隔夜海外与公告）** 与 **14:15（盘中传闻与 Price-In 复核，赶在 14:30 评估窗口前）**，避免盘中高频刷小作文诱发情绪化交易。
3. **账号安全底线**：X 与雪球必须使用**专用小号**配合隔离 Chrome Profile；任何验证码/滑块/风控拦截一律由人工介入处理，脚本严禁执行自动化绕过行为。
