# BidGuard（标书智检）工程交接与迭代维护手册

> **文档定位**：本文件为项目的**权威工程交接基准（Single Source of Truth）**。依据项目维护铁律，**每次阶段性开发或优化执行完毕后，必须通过全部自动化测试、同步更新本交接文档的架构说明与第八章《里程碑交接台账》，并提交同步至 GitHub 远端仓库。**

- **当前版本**：`v0.9.0`
- **主干分支**：`main`
- **远端仓库**：`https://github.com/artxom/BidCheck.git`
- **技术栈**：Python 3.11+ / FastAPI / SQLite (WAL) / lxml / PyMuPDF / AsyncOpenAI + React 19 / TypeScript / Vite 6 / Tailwind CSS v4 + PyInstaller (`--onedir`) + Inno Setup 6 (`BidGuard-v<ver>-Setup-x64.exe`) & GitHub Actions Windows CI

---

## 一、项目目标与核心设计准则

### 1.1 业务核查边界
1. **查“有无实质响应”与“形式红线”，不评判方案文笔优劣**：聚焦资格审查项、废标红线、商务资信评分点、技术服务评分点、采购需求（功能/非功能/实施维保）及第四章标准文书格式。
2. **多标段精准隔离**：自动从文件名、封面及目录识别分标号（如 `C标段`），规划清单时自动剔除非目标标段的专属评分表与需求表。
3. **按需多模态验图**：仅对营业执照、资质认证、审计财报、完税社保、身份证、业绩合同扫描件等图片证明条款启用视觉模型核验，避免无效视觉 Token 浪费。
4. **增量复检闭环**：支持基于 SQLite 条目级检查点进行全量并发核查或仅针对 `partial` / `missing` / `failed` 条目快速增量复检。

### 1.2 交互与视觉设计准则（macOS 原生克制风格）
1. **单一对话主控**：用户所有意图表达、清单裁剪、标段切换与复检指令均只与 **Master Agent** 沟通。
2. **前台透明可观测**：顶部状态胶囊（Activity Capsule）实时推送当前阶段、完成度百分比、滑动窗口剩余时间（ETA）、活跃并发数、累计 Token 与费用明细。
3. **克制文案与质感分层**：剔除一切教学式长句提示词，采用短标签与高信噪比布局；界面支持 **浅色（Light）/ 深色（Dark）/ 自动跟随系统（System）** 三态无缝切换，具备毛玻璃材质（Vibrancy）、微高光内描边与原生分段控件质感。

---

## 二、系统架构与模块职责矩阵

### 2.1 全链路数据流架构

```text
┌──────────────────────────────────────────────────────────────────────────────┐
│                     Frontend SPA (React 19 + Tailwind v4)                    │
│  ┌──────────────┐   ┌─────────────────────────┐   ┌───────────────────────┐  │
│  │   Sidebar    │   │     MasterChatPane      │   │     InspectorPane     │  │
│  │ 项目切换/缓存 │   │ 双文档槽 + Master 会话流 │   │  实况  │  报告 │ 原文  │  │
│  └──────────────┘   └───────────┬─────────────┘   └───────────┬───────────┘  │
│                                 │ REST + EventSource (SSE)    │              │
└─────────────────────────────────┼─────────────────────────────┼──────────────┘
                                  ▼                             ▼
┌──────────────────────────────────────────────────────────────────────────────┐
│                        FastAPI Monolith (backend/main.py)                    │
│  ┌──────────────────────┐  ┌──────────────────────┐  ┌────────────────────┐  │
│  │   Document Engine    │  │  Multi-Agent Kernel  │  │   LLM & SSE Bus    │  │
│  │ • docx_parser (lxml) │  │ • master_agent.py    │  │ • AsyncOpenAI 网关 │  │
│  │ • pdf_parser (fitz)  │  │ • worker_engine.py   │  │ • 四角色独立并发锁 │  │
│  │ • 6类固有红线扫描器   │  │ • report_agent.py    │  │ • Token/费用台账   │  │
│  │ • BM25+标题层级检索  │  │ • html 交互快照导出  │  │ • 动态 ETA 估算器  │  │
│  └──────────┬───────────┘  └──────────┬───────────┘  └─────────┬──────────┘  │
│             └─────────────────────────┼────────────────────────┘             │
│                                       ▼                                      │
│            SQLite WAL (data/bidguard.db) + AST/JPEG/WebP 按需缓存            │
└──────────────────────────────────────────────────────────────────────────────┘
```

### 2.2 后端代码模块清单

| 路径 | 核心职责 |
| :--- | :--- |
| `launcher.py` | 单窗口独立桌面启动器：Windows 无控制台流重定向、SSL `certifi` 兜底、`runtime.json` 单实例复用与 Win32 置顶聚焦、隔离 `--user-data-dir` Edge/Chrome `--app=` 单一主应用窗（彻底移除独立 tkinter 后台窗口）结合 `/api/lifecycle/stream` SSE 存活监听实现关窗自动退出、CI `--self-test` |
| `backend/main.py` | FastAPI 生命周期初始化（`APP_VERSION` / `/api/health` 含 `configured` 状态）、单窗口桌面客户端存活 SSE（`/api/lifecycle/stream` & `/api/lifecycle/closing`）、CORS、挂载四大 API 路由及托管 `frontend/dist` 单页应用 |
| `backend/config.py` | `resolve_runtime_paths` 源码/PyInstaller `_MEIPASS`/安装版 `.installed` 多模式路径解析、8 家主流模型供应商预设、参考单价目录（`MODEL_PRICING_RULES`）、视觉能力推断（`infer_vision_capability`）与四角色定义 |
| `backend/schemas.py` | Pydantic 核心契约（`AppSettings`、`SetupStatus`、`ChecklistItem`（含强制条款标记与原文引用核实字段）、`ScoringDocSummary`、`OverallScoringDimension`、`ScoringCriterionItem`、`ScoringPlan`、`ScoringSummary`（含 `failed_criteria`、`failed_weighted_max`、`evaluated_rate_pct`、`is_complete`）、`TelemetrySnapshot`、`InspectionReport`、`ProjectDetail`）与防否定倒挂的枚举归一化 / LLM 载荷校验器 |
| `backend/db.py` | SQLite WAL 连接池锁管理、强制配置就绪校验、自动增量列迁移（`scoring_doc_json` / `scoring_plan_json`）、项目 CRUD、检查项与评分项原子断点持久化、会话历史与 `token_ledger` 聚合统计 |
| `backend/parsers/excel_parser.py` | 统一电子表格与内嵌 OLE2 工作簿解析器：支持 `.xlsx`/`.xlsm`（`openpyxl` 合并单元格展开、隐藏表过滤、`ROUND_HALF_UP` 无缓存公式安全求值与 `%` 百分比保留）、零依赖纯 Python OLE2 CFB 容器解包（`Package` / `\x01Ole10Native` / BIFF8 `.xls` 含隐藏表过滤与百分比格式识别）、`.csv` 自动编码与分隔符嗅探、以及共享批注/横幅/编号汇总行识别 |
| `backend/parsers/template_comparator.py` | 招标内嵌 Excel 模板格式一致性确定性比对引擎：自动将招标附件模板与投标正文表格及内嵌 Excel 对齐，执行 NFKC 与 `*`/`★`/`▲` 表头归一化、严格括号计量单位一致性校验（如 `元` vs `万元` 致命拦截且不误伤 `人民币`/`含平台费`），核查列数、缺列、多余列、列顺序、表头差异、固定行项、空白单元格与占位符，并自动跳过纯评分表、批注/横幅行、编号汇总行与填写引导行 |
| `backend/parsers/docx_parser.py` | 原生 OOXML 流式解析段落/表格/文本框（DrawingML/VML）/单 `<w:drawing>` 多 `<a:blip>` 组合图与 VML 图片引用及 `word/embeddings/*`（`<w:object>` / `<o:OLEObject>`）内嵌 Excel 附件锚定；支持 `word/numbering.xml` 自动编号还原、跳过修订删除与 `mc:Fallback` 重复、解包 `w:sdt`/`w:customXml`、保留带图 TOC 样式段与嵌套表行边界、以及结合目录 `PAGEREF`/书签验证与版面页码校准器生成 `paragraph_pages` 与精准 `page_hint` |
| `backend/parsers/pdf_parser.py` | 基于 PyMuPDF (`fitz`) `dict` 版面布局解析：自动识别剥离多页重复页眉页脚、基于正文字号中位数与加粗/编号启发式分章、按同页 Y 坐标交错挂载书签/段落/表格/图片并消除表格内文重复、表行对齐与空单元格预警、PDF 嵌入式 Excel 附件提取与精准 `paragraph_pages` |
| `backend/parsers/indexer.py` | 封面/标段元数据提取、全节无截断 BM25F 检索器（NFKC/ISO 常见拼错归一/`★`/`▲`/标段复合词分词、防否定短语误加分、精准段落级证据锚定 `find_best_passages`）、支持斜杠/顿号合写（如 `A/B/E标段`）的共享多标段隔离（`extract_lot_codes_from_text`）、`★`/`▲` 强制条款确定性提取与无损摘要兜底、高覆盖紧凑大纲（最多 9 类去重兄弟标题+重复计数）、7 类零 Token 确定性红线扫描器（精准收紧空节致命词、覆盖二级签章页、去重与非机构词豁免）、AST v4 版本化缓存 |
| `backend/llm/gateway.py` | `LLMGateway`（四角色路由、`/models` 能力与清单拉取、确定性默认 `temperature=0.0`、`reasoning_effort="low"` 与 HTTP 400 自动降级、`finish_reason="length"` 空/不可抢救输出自动翻倍 `max_tokens` 单次升配重试（封顶 8192）与 `repair_truncated_json`、多模态单次图片上限升至 6 张、孤立 `</think>` 清理、401/403/404 快速失败、429 `Retry-After` 退避、单轮 JSON 修复重试、CJK 感知独立 Token 兜底估算）与 `ProjectEventBus`（含增量复检准确 ETA 基准 `base_completed`） |
| `backend/llm/prompts.py` | 针对中国大陆招投标定制的多角色防幻觉 System Prompts（要求逐字复制 `verbatim_quotes`、可编辑 `.docx` 签章占位行不误判废标红线、封顶加分资质项防全有全无误判、严格数值门槛核验、`★`/`▲` 强制条款提取、视觉验图防编造、双层评分体系规划、分工模拟评标、评分异常禁误归因投标质量与跨项去重报告总装） |
| `backend/agents/scoring_engine.py` | 三级评分表获取与多 Agent 分工评分引擎（独立上传 Excel → 招标文件按共享多标段隔离与单元/正文分值规则提取及完整表格摘要兜底 → 行业惯例加权构思）、双文档联合检索评分（防否定词串标、多实体证明召回补齐、跨节轮询与首中尾均匀采图 `select_vision_media_ids` 至多 5 张）、单条 `[0, max_score]` 钳制与 `Decimal`/`ROUND_HALF_UP` 确定性加权汇总（异常项显式暴露 `failed_criteria`/`is_complete` 与限定评级） |
| `backend/agents/master_agent.py` | 0-Token 上传预检确认（含内嵌 Excel 模板比对与评分表状态）、双文档规划拆解、`★`/`▲` 强制条款确定性覆盖补齐与清单去重、双层评分表构建、按推理模型思维链 Token 与耗时校准的 `_estimate_plan_metrics` 预估、任务锁与 `/cancel` 取消控制 |
| `backend/agents/worker_engine.py` | 异步并发逐项核查与并发分工评分（单条超时与评分异常隔离、原子 `update_scoring_criterion` 落盘、`asyncio.CancelledError` 安全回退）、多实体与兄弟节多样性检索（`top_k=9` 防同类叶节饥饿）、事后原文引用核实（`verify_worker_quotes` 自动降级未核实 `passed` 并跨节重定位）、5 图轮询/均匀采样视觉核验、单轮 Schema 修复重试、单调视觉降级与扩展致命红线硬锁 |
| `backend/agents/report_agent.py` | 全局响应统计（致命红线去重防重复计分、明确区分确定性预警与形式瑕疵、含失败项一致计入）、跨 Worker 发现去重、模板比对汇总、加权模拟评分总装（向总装模型显式注入 `failed_criteria` 防误归因）、单调封标结论与就绪度硬门禁 |
| `backend/exporters/` | 共享实时评分与条款视图（`_scoring_view.py` 实时重算含异常项与 `ROUND_HALF_UP` 的评分汇总、分离 `★强制` 与 `▲关键`），驱动 3 级分层 WebP 压缩（体积直降 ~70% 且支持超限占位）与 v4 AST 全字段序列化的交互式静态 HTML（`html_exporter.py`）、正式 Word（`docx_exporter.py`）与风险优先排序多 Sheet Excel（`xlsx_exporter.py`）三端一致导出 |
| `packaging/` & `scripts/build_windows.ps1` | Windows `.ico` 多尺寸图标生成、`packaging/bidguard.spec`（`--onedir` 捆绑 `frontend/dist` / `docx` / `certifi` / `pymupdf` / `PIL` WebP / VC++ 运行库 DLL，剔除 `tkinter`）、`packaging/bidguard.iss`（Inno Setup 单文件中文安装程序）与一键构建带版本号的 `BidGuard-v<ver>-Setup-x64.exe` + `BidGuard-v<ver>-Windows-x64.zip` |
| `.github/workflows/release.yml` | GitHub Actions `windows-latest` 流水线：前端编译 → `pytest` 门禁 → PyInstaller 打包 → `BidGuard.exe --self-test` 冒烟 → Inno Setup 编译 → 自动发布带版本号的 `BidGuard-v<ver>-Setup-x64.exe` 与 `BidGuard-v<ver>-Windows-x64.zip` 至 GitHub Release |
| `backend/routers/*.py` | `projects.py`（8MB 流式上传、样本挂载、含 v4 AST `number_label`/`paragraph_pages`/`page_estimated`/`empty_cells` 的章节与图片预览）、`chat_stream.py`（对话、运行、SSE）、`reports.py`（导出）、`settings.py`（配置与连通性测试） |

### 2.3 前端代码模块清单

| 路径 | 核心职责 |
| :--- | :--- |
| `frontend/index.html` | 页面骨架与首屏防闪烁（FOUC-free）深浅色模式同步脚本 |
| `frontend/src/theme.ts` | `useTheme` 状态钩子：管理 `light` / `dark` / `system` 三态、`localStorage` 持久化与系统 `prefers-color-scheme` 实时监听 |
| `frontend/src/index.css` | Tailwind v4 `@custom-variant dark` 类驱动声明、macOS 材质样式体系、`:focus-visible` 蓝环与完整多页浅色高对比 `@media print` 打印/导 PDF 规则 |
| `frontend/src/snapshot.ts` | 离线静态 HTML 快照适配器：读取内嵌 `#bidguard-report-snapshot` JSON，提供同步 v4 章节详情检索、内嵌 WebP 扫描件解析与 `hasSnapshotMedia`/`getSnapshotOmittedMediaCount` 省略图感知 |
| `frontend/src/App.tsx` | 全局布局状态编排：在线三栏工作台模式 + 离线宽屏（`>=1080px`）报告/原文左右联动分栏模式（执行记录默认收起为抽屉）、`EventSource` 实时事件订阅、全局快捷键（`⌘,`、`⌘\`） |
| `frontend/src/components/TopToolbar.tsx` | 顶栏：侧栏/执行记录抽屉开关、自适应全宽项目标题与标段/离线徽章、居中实时遥测胶囊（离线窄窗自动折叠为图标浮层）、一键「导出报告」/离线「打印」按钮、深浅色切换、设置入口 |
| `frontend/src/components/Sidebar.tsx` | 左栏：macOS Source List 风格项目列表、状态指示点、缓存占用展示与一键清理 |
| `frontend/src/components/MasterChatPane.tsx` | 中栏：双文档槽（自动剥离内部上传前缀显示文件名、含招标内嵌 Excel 数量提示）+ 独立评分表上传条与 Master 会话流 |
| `frontend/src/components/InspectorPane.tsx` | 右栏容器：`实况` / `报告` / `原文` 三段式 macOS 分段控制器；通过 CSS `hidden` + 滚动位置恢复保持切换 `原文` 零状态丢失，宽屏离线模式自动切换左右联动分栏 |
| `frontend/src/components/LiveRunView.tsx` | 实况视图：可折叠形式预警卡片、实时评分表任务区（含 `异常`/`估算`/`待现场` 明确状态）、五大维度分组清单（含 `★`/`▲` 与 `未核实` 徽章）与自定义 macOS 复选框 |
| `frontend/src/components/ReportView.tsx` | 报告视图：结论优先层级（顶部「封标结论与就绪度卡」+ 可点击五维分类健康条 + 核心风险/优先整改，下方「模拟最终评分卡」含评分异常警示、行业惯例琥珀提示与主要扣分项）、对齐的 `红线风险` 筛选与风险优先排序、实时搜索（`/`）/快捷筛选/键盘上下步进（`j`/`k`）、本地持久化「已整改」销项勾选与一键「复制整改清单」 |
| `frontend/src/components/EvidenceView.tsx` | 原文视图：未定位章节保护卡（杜绝静默退回封面）、逐字引文 `<mark>` 高亮与自动滚动定位、`~P42` 估算页码与多页段落分隔线、可搜索章节大纲浮层与前后章翻页、仅高亮实标空单元格的吸顶表头表格、分页扫描件画廊（含省略图占位）与支持旋转/缩放/键盘翻页的全屏灯箱 |
| `frontend/src/utils/setupHelpers.ts` | 前端配置完整性校验与智能模型推荐辅助模块（验证 Base URL / API Key / 四角色绑定、自动对齐供应商与模型） |
| `frontend/src/components/ModelPicker.tsx` | 共享可搜索 macOS 模型下拉选择器（支持实时 `/models` 列表、预设常用模型兜底、手动输入模型 ID、`VL` 标识与单价联动） |
| `frontend/src/components/SetupGate.tsx` | 强制首次初始化配置门禁：两步式原生向导（第一步「配置 API」→ 第二步「选择模型」），未完成前严禁进入主工作台，支持浅色/深色/自动外观 |
| `frontend/src/components/SettingsModal.tsx` | 设置面板：供应商密钥、共享 `ModelPicker`、四角色模型/并发/自动单价联动、保存后配置失效自动重新锁回配置门禁、底部外观三态切换器 |

---

## 三、数据存储、状态机与接口契约

### 3.1 本地运行时存储结构（`data/`，已排除在 Git 之外）
- `data/bidguard.db`：SQLite 数据库（启用 `WAL` 模式 + 线程可重入锁 `_DB_LOCK`），包含 5 张表：
  - `app_kv`：全局键值配置（`key='settings'` 存储供应商 API Key 与四角色路由 JSON）
  - `projects`：项目主表（名称、阶段、目标标段、双文档摘要 JSON、报告 JSON、遥测快照 JSON）
  - `checklist_items`：核查清单明细表（复合主键 `(project_id, item_id)`，每完成一项立即落盘防丢）
  - `messages`：Master 会话消息流（支持 `text`、`precheck_card`、`plan_card`、`report_ready`、`error`）
  - `token_ledger`：每次大模型调用的输入/输出 Token、耗时与成本流水表
- `data/uploads/`：流式接收的上传标书文件副本
- `data/ast_cache/`：解析后的 `DocumentAST` JSON 缓存（避免重复解析百兆文件）
- `data/media_cache/`：按需提取并压缩后的扫描件 `.jpg` 及 HTML 快照 `.webp` 缓存（支持在侧栏底部一键清理）
- `data/reports/`：导出的交互式静态 `.html` 报告（以及兼容接口 `.docx` / `.xlsx` 临时文件）

### 3.2 项目状态机（`stage`）
`idle`（就绪 / 待导入 / 待生成清单 / 已停止） → `parsing`（解析文档中） → `planning`（Master 拆解规划中，实时计时） → `awaiting_confirm`（待确认执行 / 待复检） → `inspecting`（并发核查中） → `assembling_report`（汇总报告中） → `completed`（已完成） / `error`（异常）。

### 3.3 核心 API 与 SSE 契约

| 方法 | 路径 | 说明 |
| :--- | :--- | :--- |
| `GET / POST` | `/api/projects` | 获取项目列表 / 创建新项目 |
| `GET / DELETE` | `/api/projects/{id}` | 获取项目完整详情 / 中止在途任务并删除项目及关联缓存 |
| `GET` | `/api/workspace-samples` | 列出工作区根目录可直接零拷贝挂载的本地示例标书 |
| `POST` | `/api/projects/{id}/documents/upload` | `8MB` 分块流式上传 `.docx` / `.pdf`（双文档齐备后输出 0-Token 预检确认卡，不自动偷跑大模型） |
| `POST` | `/api/projects/{id}/documents/mount-local` | 直接挂载工作区本地大体积标书或本地评分表 `.xlsx/.xls/.csv` |
| `POST / DELETE` | `/api/projects/{id}/scoring-table/upload` \| `/scoring-table` | `8MB` 流式上传独立评分表（`.xlsx/.xlsm/.xls/.csv`，0-Token 本地解析）或移除以回退至自动提取/行业惯例构建 |
| `PATCH` | `/api/projects/{id}/checklist/{item_id}` | 启用或跳过单条核查项（同步重算计划预估） |
| `POST` | `/api/projects/{id}/chat` | 向 Master Agent 发送自然语言指令 |
| `POST` | `/api/projects/{id}/plan` | 显式触发或按指定标段生成核查清单与双层评分体系（支持 `async_run=true` 异步可取消执行） |
| `POST` | `/api/projects/{id}/run` | 启动后台并发核查与多 Agent 分工评分（`recheck_only=true` 时仅复检问题项与未评分/失败/零分及失分明显（`<85%`）的已评分项） |
| `POST` | `/api/projects/{id}/cancel` | 中止当前项目正在运行中的规划或核查后台任务 |
| `GET` | `/api/projects/{id}/events` | **SSE 实时流**：推送 `telemetry`、`item_updated`、`checklist_replaced`、`scoring_plan_updated`、`chat_message`、`report_ready`、`doc_mounted` |
| `GET` | `/api/projects/{id}/outline` | 获取响应文件目录大纲与固有红线扫描列表 |
| `GET` | `/api/projects/{id}/sections/{sec_id}` | 获取指定章节原文段落、表格与图片 ID |
| `GET` | `/api/projects/{id}/media/{media_id}` | 按需转码并返回章节内嵌扫描件 JPEG |
| `GET` | `/api/projects/{id}/export/html` | 导出真同源单文件交互式静态 HTML 报告（内嵌前端产物、全书章节表格与 WebP 扫描件） |
| `GET` | `/api/projects/{id}/export/docx` \| `/xlsx` | 导出 Word 核查报告 / Excel 整改销项表（向后兼容接口） |
| `GET / PUT` | `/api/settings` | 读取 / 保存供应商密钥与四角色路由配置（附带 `setup_status` 就绪态） |
| `POST` | `/api/settings/complete` | 严格校验并激活首次初始化配置（缺少有效 API 或必填角色模型时返回 `400`） |
| `POST` | `/api/settings/models` | 调用供应商 OpenAI 兼容 `/models` 接口动态拉取可用模型清单、视觉能力标识与参考单价 |
| `POST` | `/api/settings/test` \| `/clear-cache` | 测试模型连通性 / 清理图片与导出缓存 |

---

## 四、本地启动、开发联调与验证规程

### 4.1 标准单体启动（推荐）
```bash
./run.sh
```
- 默认监听 `http://127.0.0.1:8000`（可通过 `PORT=8080 ./run.sh` 指定端口）。
- `run.sh` 会自动检测 `frontend/src`、`frontend/index.html`、`frontend/package.json` 是否比 `frontend/dist/index.html` 更新；若有前端改动会自动执行 `npm run build`，确保刷新浏览器即刻生效。

### 4.2 前端独立热更新联调（可选）
若需修改 UI 并实时 HMR 预览（`vite.config.ts` 已内置 `/api -> http://127.0.0.1:8000` 代理）：
```bash
# 终端 1：启动后端
.venv/bin/uvicorn backend.main:app --reload --host 127.0.0.1 --port 8000

# 终端 2：启动前端 Vite 开发服
cd frontend && npm run dev
```
> 注意：联调结束后务必执行 `(cd frontend && npm run build)`，确保单体生产静态包同步更新。

### 4.3 自动化回归验证门禁
每次修改代码后必须顺序通过以下两条命令：
```bash
(cd frontend && npm run build)
.venv/bin/pytest -v
```

### 4.4 Windows 零依赖独立打包与 GitHub 自动发版（`v0.5.0` → `v0.7.0`）
1. **运行时多模式路径契约（`backend/config.py`）**：
   - **只读静态资产（`FRONTEND_DIST_DIR`）**：冻结态（`sys.frozen`）下解析自 `sys._MEIPASS/frontend/dist`；
   - **可写业务数据（`DATA_DIR`）**：
     - **安装版（含 `.installed` 标记）**：持久化存储于 `%LOCALAPPDATA%\BidGuard\data`，覆盖安装或版本升级绝不丢失历史项目与配置；
     - **绿色便携版（无 `.installed` 标记）**：优先使用可执行文件同级 `data/`，若目录只读（如 `Program Files`）自动回退至 `%LOCALAPPDATA%\BidGuard\data`（亦支持 `BIDGUARD_DATA_DIR` 覆盖）。
2. **本地 Windows 一键打包命令**：
   ```powershell
   pip install -e ".[dev,packaging]"
   pwsh -NoProfile -ExecutionPolicy Bypass -File scripts/build_windows.ps1
   ```
   产出位于 `release/`：
   - **`BidGuard-Setup-x64.exe`**（单文件中文图形安装程序，Inno Setup 6 构建，免管理员权限、创建桌面快捷方式、内置完整运行环境含 VC++ DLL / Pillow WebP / PyMuPDF / certifi）；
   - **`BidGuard-Windows-x64.zip`**（绿色免安装便携压缩包，解压即双击 `BidGuard.exe` 启动）；
   - 打包前自动运行 `dist/BidGuard/BidGuard.exe --self-test`，冒烟校验 SPA、强制首启 API/模型配置门禁、WebP/JPEG/PDF/DOCX/certifi 与 `tkinter`。
3. **GitHub Actions 自动发版（`.github/workflows/release.yml`）**：
   - 推送任意 `v*` 标签（如 `git tag -a v0.7.0 -m "Release v0.7.0" && git push origin v0.7.0`）、在 GitHub 网页端发布 Release，或手动触发 `workflow_dispatch`，均会在 `windows-latest` 上完成全量编译测试并将 `BidGuard-Setup-x64.exe`、`BidGuard-Windows-x64.zip` 及各自 `.sha256` 校验文件自动发布至 GitHub Release。

---

## 五、安全与保密红线（严禁入库清单）

招投标文档通常包含商业机密、报价明细、身份证件、财务审计数据及客户合同，本地数据库亦包含大模型 API Key。提交 Git 前必须严格遵守：

1. **禁止入库文件类型**：`*.docx`、`*.doc`、`*.pdf`、`*.xlsx`、`*检查报告.html`、`*核查报告.html`、`~$*`、`data/`、`.env`、`.env.*`（`.env.example` 除外）、`frontend/dist/`、`frontend/node_modules/`。
2. **提交前强制安全自检命令**：
   ```bash
   git status
   git diff --cached --name-only
   ```
   确认暂存区中**绝无**任何标书原件、`bidguard.db` 或硬编码的 `sk-...` 密钥。

---

## 六、每次阶段执行后的强制交接规程（SOP）

项目根目录已同步配置 **[AGENTS.md](../AGENTS.md)** 守则。后续无论是人工开发还是 AI Agent 执行阶段任务，在任务收尾时**必须严格执行以下 5 步闭环**：

1. **编译与测试门禁**：运行 `(cd frontend && npm run build)` 与 `.venv/bin/pytest -v`，确保零报错通过。
2. **更新交接文档**：
   - 若新增/变更了架构模块、数据库字段、API 路由或运行依赖，同步更新本文档第 二～四 章及 `README.md`；
   - 在本文档 **第八章《里程碑交接台账》** 顶部或末尾追加本次迭代记录（包含日期、版本号、核心改动、修改文件清单、验证结果与遗留风险）。
3. **保密审计**：执行 `git status` 确认无涉密标书与运行时缓存混入。
4. **原子化 Git 提交**：遵循 Conventional Commits 规范（如 `feat(ui): ...`、`fix(parser): ...`、`docs(handover): ...`）提交到本地 `main` 分支。
5. **同步远端 GitHub**：执行 `git push` 推送至 GitHub 远端仓库，确保本地与远端 `HEAD` 一致。

---

## 七、GitHub 仓库首次绑定与日常同步指南

本项目已绑定远端仓库 **`https://github.com/artxom/BidCheck.git`**（默认通过 HTTPS 443 推送；如已配置 GitHub SSH 密钥并需切换为 SSH，可执行 `git remote set-url origin git@github.com:artxom/BidCheck.git`）。

### 7.1 发布新版本并触发 Windows 自动打包（Releases）

每当需要发布新版本（生成带版本号的 `BidGuard-v<ver>-Setup-x64.exe` 安装包与 `BidGuard-v<ver>-Windows-x64.zip` 便携包）时，只需在 `main` 分支创建并推送语义化版本标签：
```bash
git tag -a v0.9.0 -m "Release v0.9.0"
git push origin v0.9.0
```
或在 GitHub 仓库主页 **Releases -> Draft a new release** 直接创建标签并点击 **Publish release**，GitHub Actions 将在约 3–5 分钟内自动将带版本号的安装包、便携包与 `.sha256` 校验文件上传至该 Release。

### 7.2 后续每次阶段迭代后的日常同步命令

首次执行过 `git push -u origin main` 绑定上游后，未来每次阶段任务完成并由 Agent 或您提交本地 Commit 后，只需一行命令即可同步至 GitHub：

```bash
git push
```

查看本地与 GitHub 远端同步状态：
```bash
git status -sb
git log --oneline -n 5
```

### 7.3 常见推送问题速查
- **HTTPS 提示输入密码失败**：GitHub 已停用账号登录密码认证，需在 `GitHub Settings -> Developer settings -> Personal access tokens (Tokens classic / Fine-grained)` 生成具备 `repo`（或 `Contents: Read and write`）权限的 Token 作为密码输入；或改用 `gh auth login`（GitHub CLI）/ SSH 密钥。
- **修改已绑定的远端地址**（如从 HTTPS 切换为 SSH）：
  ```bash
  git remote set-url origin git@github.com:您的用户名/仓库名.git
  ```
- **误将敏感文件加入暂存区的紧急撤销**：
  ```bash
  git reset HEAD <文件名>
  ```

---

## 八、里程碑交接台账（Milestone Handover Log）

### Milestone 9.0 — `v0.9.0` 版本升级与 GitHub Actions Windows 独立安装包发布（2026-12-25）
- **阶段目标**：将 Milestone 8.5（全链路解析/检索、LLM 防幻觉核查与评分/模板/导出准确度重构）与 Milestone 8.6（实战报告执行修复、3 级 WebP 70% 报告瘦身与报告阅读/整改 UX 全面重构）正式打包发版为 `v0.9.0`，通过 GitHub Actions `windows-latest` 流水线自动构建并发布带版本号 Windows 独立安装包与绿色便携包。
- **核心变更内容**：
  - 统一将 `APP_VERSION` 与打包配置版本升至 `0.9.0`（`backend/config.py`、`pyproject.toml`、`packaging/bidguard.iss`、`scripts/build_windows.ps1`、`.github/workflows/release.yml`、`README.md`、`docs/HANDOVER.md`）；
  - 推送 `v0.9.0` 标签触发 `.github/workflows/release.yml` 完成前端构建、91/91 `pytest` 门禁、PyInstaller 打包、`BidGuard.exe --self-test` 冒烟、Inno Setup 编译并发布 `BidGuard-v0.9.0-Setup-x64.exe` 与 `BidGuard-v0.9.0-Windows-x64.zip`（含 `.sha256`）至 GitHub Release。
- **涉及主要文件**：
  - `backend/config.py`、`pyproject.toml`、`packaging/bidguard.iss`、`scripts/build_windows.ps1`、`.github/workflows/release.yml`、`README.md`、`docs/HANDOVER.md`
- **验证记录**：
  - `(cd frontend && npm run build)` 零错误通过，`.venv/bin/pytest -v` **91/91** 通过
  - GitHub Actions `Release Windows App`（`v0.9.0`）全绿通过并生成 Release 制品

---

### Milestone 8.6 — `v0.8.0` 实战报告全维度诊断修复与离线/在线报告阅读体验重构（2026-12-25）
- **阶段目标**：基于真实 453 页银行竞争性磋商响应文件生成的 19.44 MB 离线 HTML 核查报告做端到端取证审计，根治全部线上执行缺陷（可编辑 `.docx` 未盖章红线风暴、推理模型评分截断崩溃、多标段招标评分表漏提降级行业惯例、`58.9/100 良好` 评分矛盾、4 图视觉截断、多实体/兄弟节检索饥饿、致命红线重复计分、19 MB 报告体积膨胀），并从标书审核与整改工作流视角彻底重构报告与原文交互体验。
- **核心变更内容**：
  1. **后端执行准确度、评分韧性与检索深度修复（`backend/schemas.py` / `gateway.py` / `prompts.py` / `docx_parser.py` / `indexer.py` / `scoring_engine.py` / `worker_engine.py` / `report_agent.py` / `master_agent.py` / `config.py`）**：
     - **评分表精准提取与异常透明**：在 `indexer.py` / `scoring_engine.py` 新增共享 `extract_lot_codes_from_text`（支持 `A/B/E标段`、`A、B、E标段`、`第一、二、三标段` 等合写多标段），以 `build_lot_excluded_section_ids` 替代朴素前缀过滤，扩展磋商评审标题词与单元格/正文分值规则匹配，并在 `has_explicit=False` 兜底时传入含表格与内嵌 Excel 的标段摘要；在 `ScoringSummary` 新增 `failed_criteria`、`failed_weighted_max`、`evaluated_rate_pct`、`is_complete`，统一 `Decimal`/`ROUND_HALF_UP` 舍入，存在异常评分项时强制限定评级（如 `评分不完整（已评良好）`）、剔除异常项出 `top_deductions` 并向报告总装显式告警防误归因。
     - **推理模型防截断崩溃与视觉采图升级**：上调评分（`2048→4096`）、评分视觉（`1024→2048`）、核查视觉（`2048→3072`）与报告总装（`6144→8192`）输出上限，并在 `LLMGateway.chat_json` 遇到空/不可抢救 `finish_reason="length"` 且 `max_tokens <= 4096` 时自动翻倍单次升配重试（封顶 `8192`）；多模态图片上限由 `4→6`、核查与评分视觉由 `[:3]→[:5]` 并切换 `select_vision_media_ids`（跨节轮询 + 长扫描批首中尾均匀采样）。
     - **消除可编辑 `.docx` 盖章误报风暴与检索饥饿**：Prompt 明确可编辑 Word 草稿已具备完整签章占位行时不因缺红章图降级（仅给封标前盖章提醒）且封顶加分资质项不按全有全无误判，Worker 显式传入 `file_type`；收紧 `empty_section` 致命关键词使 `企业信用等级证书` 保持 `warning`（不误触发废标红线），扩展 `seal_signature_slot` 至二级签章节并纳入 `控股`/`承诺函`/`无违法`；升级 `_retrieve_checklist_candidates`（`top_k=9`、同类标题限流防 `社保` 淹没 `履历`/`学历`、`covered_bcs` 优先专项回补+淘汰保护）与 `build_response_outline_summary`（最多 9 类兄弟标题+重复计数）；修复 `report_agent` 致命红线重复计分、单 `<w:drawing>` 多 `<a:blip>` 组合图提取及推理模型 `_estimate_plan_metrics` 预估校准。
  2. **离线 HTML 3 级分层 WebP 瘦身与三端导出/API 同步（`backend/routers/projects.py` / `backend/exporters/_scoring_view.py` / `html_exporter.py` / `docx_exporter.py` / `xlsx_exporter.py`）**：
     - API 与 HTML 快照全量透出 v4 AST `number_label`、`page_estimated`、`paragraph_pages` 及 `tables[].empty_cells`；
     - `html_exporter.py` 实现 3 级 WebP 压缩（T1 引证图 `920/q62/m4`、T2 命中节图 `640/q48/m4`、T3 未引用节 `420/q38/m4` 上限 200 张并记录 `omitted_media_count`，缓存键参数化防旧缓存命中），20 扫描件合成基准体积由 `6.51 MiB → 1.94 MiB`（降幅 **70.2%**）；
     - `_scoring_view.py` 与 DOCX/XLSX/HTML 同步输出评分异常警示、限定评级、风险优先排序（XLSX）及分离 `★强制`/`▲关键` + `[引用未核实]` 标记。
  3. **报告阅读体验与交互闭环全面重构（`frontend/src/types.ts` / `snapshot.ts` / `index.css` / `App.tsx` / `TopToolbar.tsx` / `InspectorPane.tsx` / `ReportView.tsx` / `EvidenceView.tsx` / `LiveRunView.tsx` / `MasterChatPane.tsx`）**：
     - **结论优先与零矛盾卡片**：将「封标结论与就绪度卡」置顶、「模拟最终评分卡」置下；渲染此前未展示的五维可点击「分类健康条」、「核心风险」与「主要扣分项」；对齐 `红线` KPI 与 `红线风险` 筛选数并统一风险优先排序；清晰透出 `★`/`▲`、`未核实`（剥离正文原始前缀）、`视觉已验`、`异常`/`估算`/`待现场` 及醒目的 `行业惯例构建` 提示。
     - **宽屏离线左右联动分栏与零状态丢失**：离线报告默认收起「执行记录」为抽屉，宽屏（`>=1080px`）采用左侧报告/清单 + 右侧实时联动原文双栏；单栏切换 `原文` 改用 CSS `hidden` 保持挂载并恢复 `scrollTop`，筛选/搜索/滚动零重置，且提供 `← 返回报告`。
     - **完整审校与整改工作流**：新增实时搜索（`/`）、多维快捷开关（`仅强制`/`仅未核实`/`仅未整改`）、`localStorage` 持久化「已整改 X/Y」销项勾选、一键「复制整改清单」Markdown、键盘步进（`j`/`k`）以及无裁剪多页浅色高对比 `@media print` 打印/导 PDF。
     - **原文核对增强与 WCAG AA 全量达标**：杜绝未定位条款静默回落封面（显示明确引导卡）；支持逐字引文 `<mark>` 高亮与自动滚动、`~P42` 估算页码与多页段落分隔线、可搜索章节大纲浮层与前后翻页、仅标红实标 `empty_cells` 的吸顶表头表格、分页扫描件画廊（含省略图占位）与支持 `90°` 旋转/缩放/翻页的灯箱；全量修复浅色模式色板对比度至 WCAG AA ≥ 4.5:1。
- **涉及主要文件**：
  - 后端执行与解析：`backend/schemas.py`、`backend/config.py`、`backend/llm/gateway.py`、`backend/llm/prompts.py`、`backend/parsers/docx_parser.py`、`backend/parsers/indexer.py`、`backend/agents/scoring_engine.py`、`backend/agents/worker_engine.py`、`backend/agents/report_agent.py`、`backend/agents/master_agent.py`
  - 导出与路由：`backend/routers/projects.py`、`backend/exporters/_scoring_view.py`、`backend/exporters/html_exporter.py`、`backend/exporters/docx_exporter.py`、`backend/exporters/xlsx_exporter.py`
  - 前端 UI：`frontend/src/types.ts`、`frontend/src/snapshot.ts`、`frontend/src/index.css`、`frontend/src/App.tsx`、`frontend/src/components/TopToolbar.tsx`、`frontend/src/components/InspectorPane.tsx`、`frontend/src/components/ReportView.tsx`、`frontend/src/components/EvidenceView.tsx`、`frontend/src/components/LiveRunView.tsx`、`frontend/src/components/MasterChatPane.tsx`
  - 自动化测试与文档：`tests/test_report_execution_fixes.py`（新增 13 项）、`tests/test_export_and_snapshot.py`（新增 6 项）、`docs/HANDOVER.md`
- **验证记录**：
  - `(cd frontend && npx tsc --noEmit --noUnusedLocals --noUnusedParameters && npm run build)` 零错误零告警通过，编译产物 CSS 零 `prefers-color-scheme`
  - `.venv/bin/pytest -v` **91/91** 全量自动化测试通过（原 72 项 + 新增 19 项离线合成回归测试），全库 Python AST 未用导入审计为 0
  - Headless Microsoft Edge CDP 实测合成离线 HTML 报告（浅色/深色 × `1440×900` / `1024×768` / `820×768` / `390×844` 共 8 组视口）：0 控制台报错、0px 横向溢出、浅色模式 DOM WCAG AA 对比度 0 失败、`@media print` 多页无裁剪且自动强制浅色、左右联动/单栏滚动保持/引文高亮/旋转缩放灯箱/勾选销项/复制清单全闭环验证通过
  - 涉密安全自检通过：零客户报告原件或标书文件（`*.docx`/`*.pdf`/`*.xlsx`/`*.html`）、零 `data/` 缓存或密钥进入仓库

---

### Milestone 8.5 — `v0.8.0` 全链路准确度与鲁棒性深度重构（解析/检索 + LLM 核查防幻觉 + 评分/模板/导出）（2026-12-25）
- **阶段目标**：对 BidGuard 全核心流水线（DOCX/PDF 解析与证据检索、LLM 规划/核查/汇总防幻觉与韧性、评分引擎/内嵌 Excel 模板比对与多端导出一致性）进行系统性弱点诊断与精度升级，消除真实标书中的漏图、错页、跨标段误排、幻觉误放行、多标段评分表翻倍及导出数据漂移等关键问题。
- **核心变更内容**：
  1. **文档解析（DOCX/PDF）与 BM25F 证据检索精度升级（`backend/parsers/models.py` / `docx_parser.py` / `pdf_parser.py` / `indexer.py`）**：
     - 升级 `CURRENT_AST_VERSION = 4`（向后兼容新增 `number_label`、`paragraph_pages`、`page_estimated`、`page_of_paragraph()` 与 `MandatoryClause`）；
     - **DOCX 解析**：修复 TOC 样式段落无条件丢弃导致漏图与漏正文条款的问题（带图/OLE 对象永不跳过，TOC 区外仅匹配制表符或连续引导点+页码的目录行；在真实样本上找回 14 张扫描件、消除 3 处误报 `empty_section` 含 1 处误报致命红线，并找回被丢弃的 C 标需求条款）；新增 `_NumberingResolver` 还原 `word/numbering.xml` 自动编号；跳过修订删除与 `mc:Fallback` 重复，解包 `w:sdt`/`w:customXml`，提取 DrawingML/VML 文本框与 VML 图片；保留嵌套表行边界并修复多列 `gridSpan` 下的 `vMerge` 与非重复 Markdown 渲染；实现过期书签校验、按文档序单调目录匹配与版面页码校准器（真实招标 6 章页码精确度 `3/6 → 6/6`，响应样本留出 69 条目录锚点的页码估计 MAE `4.1 → 0.5` 页，`≤2` 页准确率 `72% → 98%`）；
     - **PDF 解析**：升级至 `page.get_text("dict")` 版面解析，自动剥离多页重复页眉页脚、按字号/加粗/编号启发式分章、按同页 Y 坐标交错挂载书签/段落/表格/图片并消除表格内文重复；
     - **BM25F 检索与红线扫描**：消除 `paragraphs[:60]`/`tables[:5]`/`markdown[:1200]` 截断盲区，升级全节 BM25F（支持 NFKC、ISO 常见拼错归一 `IS09001→ISO9001`、标段复合词与 `★`/`▲` 分词、中文否定短语防误加分、段落级精准锚定 `find_best_passages`；300 抽样已知条款 R@1 在招标长节深处 `51% → 71%`、响应文档全量 `77% → 91%`）；统一边界感知多格式标段隔离（防止 `Java包`/`第11标段` 误碰 `A包`/`1标段`）；新增 `extract_mandatory_clauses` 与无损招标摘要兜底；细化页眉页脚错买方校验（豁免项目名与常见非机构 `*中心`/`*局`/`本公司` 词组，消除误报致命红线）。
  2. **LLM 核查流水线防幻觉、韧性与一致性加固（`backend/schemas.py` / `backend/llm/gateway.py` / `prompts.py` / `backend/agents/master_agent.py` / `worker_engine.py` / `report_agent.py` / `frontend/src/types.ts`）**：
     - **网关与遥测**：强化 `extract_json_payload`（清理孤立 `</think>`、末尾有效代码块优先、尾随逗号容错）；新增 `repair_truncated_json` 在 `finish_reason="length"` 时抢救完整数组项（仍对空响应/不可用片段快速失败）；新增 401/403/404 `NonRetryableLLMError`、429 `Retry-After` 退避、单轮 JSON 修复重试、确定性默认 `temperature=0.0`、CJK 感知独立输入/输出 Token 兜底估算，以及 `ProjectEventBus` `base_completed` 修正增量复检 ETA；
     - **事后引用核实与强制条款保底**：Prompt 强制要求逐字摘录 `verbatim_quotes`；`worker_engine` 新增 `verify_worker_quotes` 对逐字引文与精确数值/标准号做原文回溯核验（豁免 `P12`/`tbl_0001` 等引用元数据与纯扫描件章节，支持跨节重定位并补检重定位节致命红线），对未核实的 `passed` 自动降级为 `partial` 并标注 `【原文引用未核实】`；`master_agent` 新增确定性 `★`/`▲` 强制条款扫描与 `_ensure_mandatory_clause_coverage`（跳过含 `★`/`▲` 的表头行与图例说明句，确保无漏检且 `★` 强制升格为 `fatal`）及清单去重；
     - **归一化与汇总门禁**：修复 `normalize_compliance_status` / `normalize_verdict` 中英文否定与部分词序漏洞（如 `not passed`/`partially passed`/`暂不可封标`）；单条 Worker 超时与评分异常隔离改用原子 `update_scoring_criterion` 防并发写覆盖；`report_agent` 将失败项一致计入分类与严重度统计、跨 Worker 发现去重、强化单调封标结论门禁（`fatal_issues > 0` 覆盖 `needs_fix` 并封顶 `readiness_score <= 75`）并本地化中文模板风险文案。
  3. **评分引擎、内嵌 Excel/模板比对与三端导出一致性升级（`backend/agents/scoring_engine.py` / `excel_parser.py` / `template_comparator.py` / `backend/exporters/_scoring_view.py` & `docx/xlsx/html_exporter.py`）**：
     - **评分提取与证据召回**：多标段未锁定标段时自动对各标段重复评分表去重（真实四标段样本由 `40 行 / 400 分` 修正为 `10 行 / 100 分`）；支持全角数字/百分号、括号满分、`0-x` 区间（排除分档表）、空白评委打分列、跨页重复表头与小计行防重复计分；强化 `aggregate_scoring_summary` 单项 `[0, max_score]` 钳制与全跳过维度状态；升级招标防否定词检索（`非功能需求` 不再注入 `功能需求`）与响应多实体证明召回补齐（同时扫描表格与内嵌 Excel，真实样本 `SC-O01` 找回此前漏检的 `CMMI5 认定证书` 3.5/5 分、`SC-T07` 召回额外功能承诺与承诺函）及跨节轮询视觉采图；
     - **Excel 与模板比对**：统一 `is_note_or_banner_row` 与 `classify_summary_row` 覆盖编号汇总行（如 `2 | 合计`）与填写引导行；`.xlsx` 与 BIFF8 `.xls` 均跳过隐藏表，支持 `ROUND_HALF_UP` 无缓存公式安全求值（防 `InvalidOperation`）、BIFF8 百分比格式与 CSV 分隔符嗅探；模板表头执行 NFKC + `*`/`★`/`▲` 归一化，并实现严格括号计量单位提取（`元` vs `万元`、`元/台` vs `元/套` 标为 `fatal`，`人民币`/`含平台费`/`分项汇总` 零误报）；
     - **导出一致性**：新增共享 `_scoring_view.py` 实时重算 `ScoringSummary` 并本地化枚举状态，DOCX/XLSX/HTML 三端数值完全同步，支持小数权重格式化（`12.5%`）、DOCX 展示「已实评」小计、XLSX 无报告时亦可导出评分表、HTML 同步 `deterministic_findings` 并剥离内嵌 Excel `source_key`。
- **涉及主要文件**：
  - 解析与检索：`backend/parsers/models.py`、`backend/parsers/docx_parser.py`、`backend/parsers/pdf_parser.py`、`backend/parsers/indexer.py`
  - 核查与网关：`backend/schemas.py`、`backend/llm/gateway.py`、`backend/llm/prompts.py`、`backend/agents/master_agent.py`、`backend/agents/worker_engine.py`、`backend/agents/report_agent.py`
  - 评分、模板与导出：`backend/agents/scoring_engine.py`、`backend/parsers/excel_parser.py`、`backend/parsers/template_comparator.py`、`backend/exporters/_scoring_view.py`（新增）、`backend/exporters/docx_exporter.py`、`backend/exporters/xlsx_exporter.py`、`backend/exporters/html_exporter.py`
  - 前端类型与文档：`frontend/src/types.ts`、`docs/HANDOVER.md`
  - 自动化回归测试：`tests/test_parsing_accuracy.py`（新增）、`tests/test_checking_accuracy.py`（新增）、`tests/test_scoring_accuracy.py`（新增）
- **验证记录**：
  - `(cd frontend && npm run build)` 零报错通过
  - `.venv/bin/pytest -v` **72/72** 全量自动化测试通过（原 29 项 + 新增 43 项离线合成回归测试）
  - 涉密安全自检通过：零标书原件（`*.docx`/`*.pdf`/`*.xlsx`）、零 `data/` 缓存或密钥文件进入暂存区

---

### Milestone 8.4 — `v0.8.0` 单一桌面应用窗口重构与带版本号安装包发布（2026-12-14）
- **阶段目标**：消除安装版打开后同时出现“独立后台状态小窗 + 前台工作台窗”的双窗口体验，重构为打开即呈现单一桌面应用窗口且关窗自动退出本地服务；同时在 Windows 安装包、便携包文件名及安装向导中显式注明版本号，并发布 `v0.8.0` GitHub Release。
- **核心变更内容**：
  1. **单一桌面应用窗口与关窗自动退出闭环（`launcher.py` / `backend/main.py` / `frontend/src/App.tsx` / `packaging/bidguard.spec`）**：
     - 彻底移除独立 `tkinter` 后台控制窗口，并在 `packaging/bidguard.spec` 中排除 `tkinter`/`_tkinter`（减小安装包体积、杜绝任何多余弹窗）；
     - `launcher.py` 为 Edge/Chrome `--app=` 独立无框窗口创建专属隔离配置目录 `data/app_profile`（自动关闭 `background_mode` 与 `startup_boost` 并保留既有偏好），双击二次启动时在 Windows 端优先通过 Win32 API 置顶聚焦已打开的主窗口；
     - 在 `backend/main.py` 新增 `/api/lifecycle/stream`（SSE 存活通道）与 `/api/lifecycle/closing`（`pagehide`/`beforeunload` 关闭信标），在 `frontend/src/App.tsx`（仅在线模式、离线 HTML 报告跳过）自动建立存活连接；`_wait_for_app_exit` 结合隔离浏览器进程状态与 SSE 存活状态实现：最小化长期常驻、刷新（`F5`/`Ctrl+R`）与休眠唤醒容错不误退、关闭唯一主应用窗口即自动安全退出服务与残留辅助进程。
  2. **安装包与发布制品全链路注明版本号（`packaging/bidguard.iss` / `scripts/build_windows.ps1` / `.github/workflows/release.yml`）**：
     - Inno Setup 输出改为 `BidGuard-v{#AppVersion}-Setup-x64.exe`（安装向导标题、欢迎页、卸载列表均标注 `v{#AppVersion}`），绿色便携包同步改为 `BidGuard-v<ver>-Windows-x64.zip` 及对应 `.sha256`；
     - `scripts/build_windows.ps1` 与 `.github/workflows/release.yml` 自动从 `backend/config.py` 读取 `APP_VERSION` 构造并校验带版本号制品后上传 GitHub Release。
- **涉及主要文件**：
  - 后端与启动器：`launcher.py`、`backend/main.py`
  - 前端：`frontend/src/App.tsx`
  - 打包与发版：`packaging/bidguard.spec`、`packaging/bidguard.iss`、`scripts/build_windows.ps1`、`.github/workflows/release.yml`
  - 测试与文档：`tests/test_ui_and_handover.py`、`README.md`、`docs/HANDOVER.md`
- **验证记录**：
  - `(cd frontend && npx tsc --noEmit --noUnusedLocals --noUnusedParameters && npm run build)` 零报错通过
  - `.venv/bin/pytest -v` **29/29** 全量自动化测试通过（新增 `test_single_window_desktop_lifecycle_and_profile_preferences` 覆盖隔离配置写入、真实 Uvicorn SSE 存活流与关闭信标、刷新重连容错及关窗退出清理，并通过 `launcher.py --self-test` 冒烟）
  - 创建并推送 `v0.8.0` 标签触发 GitHub Actions `Release Windows App` 自动构建并发布 `BidGuard-v0.8.0-Setup-x64.exe` 与 `BidGuard-v0.8.0-Windows-x64.zip`

---

### Milestone 8.3 — `v0.8.0` 二轮对抗审查加固与真机浏览器实测闭环（2026-12-14）
- **阶段目标**：对 Milestone 8.2 实施全面对抗性代码与实机浏览器审查，修复 10 处隐蔽边界缺陷，涵盖 `\x01Ole10Native` 含点中文文件名与截断/伪造 ZIP 魔数逃逸、多 Sheet 同表头副本防误匹配、`报价评分标准`/`技术响应评分表` 及「分数/打分细则」评分簿误判、单表已加权明细评分尺度失真、`综合评分表` 双倍计分、`Sheet3` 污染技术维度、非合并单元格权重延续行断裂、`proj.target_lot` 重规划优先级倒挂、以及已完成项目重规划后旧报告态残留问题，并补齐 Headless Microsoft Edge CDP 实测闭环。
- **核心修复内容**：
  1. **`\x01Ole10Native` 魔数与 SFX 偏移校验加固（`backend/parsers/excel_parser.py`）**：
     - 升级 `_is_valid_zip_bytes` 校验 `min(info.header_offset) == 0` 拒绝伪造前缀/SFX 漂移，新增 `_trim_zip_by_eocd` 按 EOCD 记录精准裁剪尾部元数据；
     - 收紧 `_unwrap_ole10_native` 扩展名校验（仅对 `_KNOWN_NON_SPREADSHEET_EXTS` 放行原始载荷，不再将 `附件1.报价表` 等含点中文名误判为已知非 Excel 扩展名），并对 ZIP/OLE2 截断载荷与前置伪 `PK\x03\x04` 迭代扫描定位真实工作簿。
  2. **模板比对评分表排除与副本防误配加固（`backend/parsers/template_comparator.py`）**：
     - 调整 `_is_pure_scoring_rubric_sheet` 优先级，使 `报价评分标准` / `技术响应评分表` 等显式评分表名优先豁免（不被 `TEMPLATE_FORCE_HINTS` 反向误标为缺失报价模板），同步扩展 `分数` / `最高分` / `占比` / `打分` 等表头词表；
     - 在 `_score_candidate_match` 中增加非泛化工作表名直配加权，并在 `compare_embedded_excel_formats` 新增 `_is_duplicate_of_matched_sibling` 守卫，防止投标同时提供同一张表的内嵌 Excel 与正文表格副本时误顶替遗漏的同表头兄弟 Sheet。
  3. **评分提取与兜底数学四项修复（`backend/agents/scoring_engine.py`）**：
     - 统一 `SCORING_VALUE_COL_HINTS` / `SCORING_CRIT_COL_HINTS` 并按工作表粒度隔离同节内的非评分模板，确保通用章节（如 `附件二`）下含「分数/打分细则」的默认命名评分簿可被准确识别且不混入同节报价模板；
     - `_extract_rows_from_table_grid` 在非汇总类别延续行上同步向下继承 `last_cat_weight`，解决非合并单元格加权表总分算错为 `120` 分的问题；`_build_plan_from_det_rows` 放宽部分合并权重节选下限至 `> 0`，并在含子项且已按直接分值标权的表中保留原始分值尺度（避免将 `35分/35%` 放大为 `58.33` 分与评分细则冲突）；
     - `_build_plan_from_uploaded_workbook_fallback` 扩展识别 `综合评分表` / `概览` / `主表` 作为总评分表防止双倍计分，并对 `Sheet3` 等泛化命名子表采用多数维度归属与未填充维度隔离，杜绝污染已有完整子表的 `DIM-TECH`。
  4. **重规划状态闭环、标段优先级与低分估算复检（`backend/agents/master_agent.py` / `backend/agents/worker_engine.py` / `frontend/src/components/MasterChatPane.tsx` / `frontend/src/App.tsx`）**：
     - 修正 `generate_inspection_plan` 中 `proj.target_lot` 优先于过期 `response_ast.metadata["target_lot"]`，并为「重新规划」快捷口令补齐运行中任务冲突守卫；
     - `execute_inspection_workflow(..., recheck_only=True)` 同步重评低于 `65%` 满分的 `estimated` 项（如初稿单薄的 POC 估算项）并统一初始进度标签；
     - `MasterChatPane.tsx` 改按 `hasReportAfterPlan` 与 `hasNewerReplanPrompt` 精确判定按钮主次态（已完成项目重规划后的新 `plan_card` 准确显示主色「开始核查」，连续多条评分表提示仅最新一条高亮，发送中同步禁用），`App.tsx` 在触发规划时切回 `live` 视图并清理失效选中态。
- **涉及主要文件**：
  - 后端：`backend/parsers/excel_parser.py`、`backend/parsers/template_comparator.py`、`backend/agents/scoring_engine.py`、`backend/agents/master_agent.py`、`backend/agents/worker_engine.py`
  - 前端：`frontend/src/components/MasterChatPane.tsx`、`frontend/src/App.tsx`
  - 测试与文档：`tests/test_excel_and_scoring.py`、`docs/HANDOVER.md`
- **验证记录**：
  - `(cd frontend && npm run build)` 与 `npx tsc --noEmit --noUnusedLocals --noUnusedParameters` 零错误通过，Python AST 全库未用导入审计为 0
  - `.venv/bin/pytest -v` **28/28** 全量自动化测试通过（新增 2 组高强度对抗回归测试，覆盖上述全部 10 项修复）
  - Headless Microsoft Edge CDP 实测本地临时隔离实例（`1440×900` 与 `900×700` × 浅色/深色 4 组视口零横向溢出、0 JS 报错、内联「重新规划」按钮尺寸与主色态正确，实测点击触发携带锁定 `C标段` 的 `/plan`、右栏自动切至 `实况`、旧提示降级次级且新 `plan_card` 显示主色「开始核查」）

---

### Milestone 8.2 — `v0.8.0` 独立复审缺陷修复与交互闭环加固（2026-12-14）
- **阶段目标**：修复独立代码审查中定位的 5 类边界缺陷与交互断点，涵盖多 Sheet 模板一对一防重复认领、WPS/旧版 Packager `\x01Ole10Native` 偏移容错与中文文件名保留、无特征命名内嵌评分 Excel/三表独立评分簿/单表加权评分兜底、Master Agent 自然语言重规划与 AST 缓存同步、评分表变更内联「重新规划」按钮、复检重评部分失分项及静态代码清理。
- **核心修复内容**：
  1. **多 Sheet 模板一对一最优匹配防重复认领（`backend/parsers/template_comparator.py`）**：
     - 将 `compare_embedded_excel_formats` 升级为全局最高相似度优先的一对一贪心分配，确保同一张投标表格/内嵌表至多匹配一张招标模板 Sheet；彻底修复招标包含两张同表头模板（如 `硬件报价表` + `软件服务报价表`）且投标遗漏其一时误报 `consistent` 的问题，并同步扩展 `_is_pure_scoring_rubric_sheet` 识别泛化表头评分簿。
  2. **`\x01Ole10Native` 魔数校验、偏移容错与中文文件名保留（`backend/parsers/excel_parser.py`）**：
     - 在 `_unwrap_ole10_native` 中增加基于声明扩展名的魔数校验（ZIP/OLE2/CSV）与边界保护，当 WPS Office 或旧版 Packager 产生 `temp_len` 偏移或越界时自动降级至魔数扫描（支持校验长度前缀裁剪尾部 Unicode 元数据），并始终通过 `_sanitize_filename` 保留已解析的原始中文文件名而非退回 `embedded.xlsx`。
  3. **三类评分表提取与加权兜底修复（`backend/agents/scoring_engine.py`）**：
     - `extract_tender_scoring_candidates` 新增对内嵌 Excel `sh.headers` 与横幅标题行的评分列检测，支持提取以 Word 默认名（如 `Microsoft_Excel_Worksheet1.xlsx / Sheet1`）挂在通用章节（如 `附件二`）下的评分簿；
     - 重构 `_build_plan_from_uploaded_workbook_fallback` 保留并按维度挂载 `other_sheet_rows`（如 `总评分表 + 技术评分表 + 商务评分表` 三表工作簿），用真实子表明细替换占位单指标并精确校准 `raw_max_score` 与 `weight`；
     - 升级 `_build_plan_from_det_rows` 完整保留单 Sheet 上传 Excel 或单表招标评分表中的显式小数权重（支持原始 100 分加权、仅列权重、已加权防双倍乘权、合并单元格维度权重与多项不等权重精确折算）。
  4. **Master Agent 重规划、AST 缓存持久化、内联 CTA 与复检评分闭环（`backend/agents/master_agent.py` / `backend/parsers/indexer.py` / `backend/routers/projects.py` / `backend/agents/worker_engine.py` / `frontend/src/components/MasterChatPane.tsx` / `frontend/src/App.tsx`）**：
     - 在 `handle_user_chat` 中处理 `action == "update_plan"`（且 `not plan_modified`）的自然语言重新规划指令；
     - 新增 `save_ast_cache`，在 `generate_inspection_plan` 发生 `final_lot != detected_lot` 重扫时同步落盘 AST JSON 缓存、更新 SQLite `response_doc.deterministic_count` 并推送 `doc_mounted`，确保 `/outline` 立即反映目标标段过滤结果；
     - 在上传或移除独立评分表（已有检查计划时）的消息上附带 `meta.offer_replan: true`，于 `MasterChatPane` 原地渲染 macOS 风格内联「重新规划」按钮（支持深浅色与已有新计划降级为次级样式）；
     - 升级 `execute_inspection_workflow(..., recheck_only=True)` 同步重评失分明显的已评分项（`score_status == "scored"` 且 `awarded_score < max_score * 0.85` 或 `<= 0`）及失败/待评项，同时跳过高分项与正常报价估算项以节省 Token。
  5. **静态代码清理与可读性收口**：
     - 清理 `backend/exporters/xlsx_exporter.py`（未用 `asyncio`）、`backend/parsers/template_comparator.py`（未用 `SectionNode`/`TableBlock`）、`backend/parsers/indexer.py`（未用 `json`）及 `backend/agents/worker_engine.py`（未用 `Any`）中的冗余导入，全量 Python AST 与 TypeScript `--noUnusedLocals --noUnusedParameters` 审计零告警。
- **涉及主要文件**：
  - 后端：`backend/parsers/template_comparator.py`、`backend/parsers/excel_parser.py`、`backend/parsers/indexer.py`、`backend/agents/scoring_engine.py`、`backend/agents/master_agent.py`、`backend/agents/worker_engine.py`、`backend/routers/projects.py`、`backend/exporters/xlsx_exporter.py`
  - 前端：`frontend/src/components/MasterChatPane.tsx`、`frontend/src/App.tsx`
  - 测试与文档：`tests/test_excel_and_scoring.py`、`docs/HANDOVER.md`
- **验证记录**：
  - `(cd frontend && npm run build)` 与 `npx tsc --noEmit --noUnusedLocals --noUnusedParameters` 零报错通过
  - `.venv/bin/pytest -v` **26/26** 全量自动化测试通过（新增 4 组专项回归测试，覆盖多 Sheet 一对一防重复认领、偏移 `\x01Ole10Native` 中文文件名恢复、泛化内嵌评分 Excel / 三表评分簿 / 单表多种加权形式、以及 `final_lot` AST 缓存同步 + `meta.offer_replan` + `action="update_plan"` + 部分失分复检全闭环）

---

### Milestone 8.1 — `v0.8.0` 缺陷复审与鲁棒性加固（2026-12-14）
- **阶段目标**：对 `v0.8.0` 内嵌 Excel 提取/比对与双层多 Agent 评分引擎进行深度对抗性审查，彻底修复跨标段招标检索串标、加权总评分双倍乘权、表头列映射错位、重复子表头误报、非 Excel OLE2 误识别与 Windows 路径脱敏等高危缺陷，并补齐实时在线浏览器多视口深浅色交互验证。
- **核心修复内容**：
  1. **多标段招标检索防串标与真实需求精准召回（`backend/parsers/indexer.py` / `backend/agents/scoring_engine.py` / `backend/agents/worker_engine.py` / `backend/agents/master_agent.py`）**：
     - 新增 `build_lot_excluded_section_ids` 并扩展 `SectionRetriever.search`（支持排除非目标标段与第五章合同样板、降权第二章纯评分表、加权目标标段与第三章采购需求、以及中文否定短语防误加分如 `功能需求` vs `非功能需求`）；
     - 重构 `score_single_criterion` 的招标检索词构造与同义词扩展（不再直接拷贝 `scoring_rules` 导致只召回第二章评标表），并在切换/锁定 `target_lot` 时同步重跑确定性扫描与模板比对；在真实四标段招标书实测中将跨标段误召回从 24 处降至 **0 处**，精准召回 `C标段功能需求`、`非功能需求`、`免费维保`、`知识产权`、`投标报价要求` 等真实第三章需求节。
  2. **加权评分数学防双倍乘权与评分表解析加固（`backend/agents/scoring_engine.py`）**：
     - 修复双 Sheet 独立评分表兜底与 `_normalize_llm_scoring_plan` 在 `总评分表` 仅列权重（如 `50%/30%/20%`）或已加权分值（如 `50%/50`）时的双倍乘权数学缺陷（此前错误算作 `38/100`，现准确还原为 `100/100` 且与技术评分表原始分严格对齐）；
     - 修复 `_extract_rows_from_table_grid` 在 `[评分维度, 权重, 原始满分, 说明]` 列序下误将 `权重` 列识别为指标名称（产生 `"50%"` 维度名）的列映射缺陷；升级 `extract_tender_scoring_candidates` 对 Word/PDF 评分表采用 `detect_effective_headers` 以支持首行合并标题横幅；修复百分比 `awarded_score`（`"80%"`）解析与 `estimated + None` 归一化为 `not_evaluable`；异常分支补齐 `record_item_finished` 遥测统计。
  3. **Excel/OLE2 解析安全与双层表头/重复列比对加固（`backend/parsers/excel_parser.py` / `backend/parsers/docx_parser.py` / `backend/parsers/template_comparator.py`）**：
     - 修复 `is_likely_spreadsheet_bytes` 误将 OLE2 `Package` 内嵌 `.docx/.pptx` 识别为 Excel 的缺陷，实现 MS-CFB 大小写不敏感流查找；新增 `_sanitize_filename` 剥离 Windows 反斜杠绝对路径防止在 POSIX 上泄露本地路径至 UI/HTML；
     - 为 `_parse_xlsx_bytes` 新增基于 AST 的无缓存公式安全求值兜底（支持 `SUM`/`AVERAGE`/`MIN`/`MAX` 与单元格四则运算及 `%` 格式化）；新增 `detect_effective_headers` 组合双层合并表头（如 `不含税报价(元)-单价/合价`），并将 `template_comparator` 升级为基于列索引的一对一顺序匹配（彻底消除重复子表头误报 `column_order_mismatch` 与漏报删除重复列）；补齐内嵌 Excel 汇总行空单元格豁免、前导段落标题上下文继承及解析失败模板显式预警。
  4. **前端界面、导出与路由边界加固（`ReportView.tsx` / `MasterChatPane.tsx` / `LiveRunView.tsx` / `EvidenceView.tsx` / `routers/projects.py` / `routers/chat_stream.py` / `exporters/*.py`）**：
     - 修复 `ReportView` 含「待现场/待评」维度时 Hero 总分数字误标红与评级徽标冲突的问题，明确展示「已评得分率」；运行中锁定 `ScoringSlotBar` 上传与移除操作，移除独立评分表后输出对话引导提示；`EvidenceView` 显式呈现解析失败内嵌 Excel 提示；Word/Excel 导出直计制维度改显「直计」并统一中文章节编号，HTML 导出补齐评分项 `media_ids` 采集；`/outline`、`/sections`、`/media` 补齐源文件缺失兜底。
- **涉及主要文件**：
  - 后端：`backend/parsers/excel_parser.py`、`backend/parsers/docx_parser.py`、`backend/parsers/template_comparator.py`、`backend/parsers/indexer.py`、`backend/agents/scoring_engine.py`、`backend/agents/worker_engine.py`、`backend/agents/master_agent.py`、`backend/agents/report_agent.py`、`backend/routers/projects.py`、`backend/routers/chat_stream.py`、`backend/exporters/docx_exporter.py`、`backend/exporters/xlsx_exporter.py`、`backend/exporters/html_exporter.py`
  - 前端：`frontend/src/components/ReportView.tsx`、`frontend/src/components/MasterChatPane.tsx`、`frontend/src/components/LiveRunView.tsx`、`frontend/src/components/EvidenceView.tsx`
  - 测试与文档：`tests/test_excel_and_scoring.py`、`docs/HANDOVER.md`
- **验证记录**：
  - `(cd frontend && npm run build)` TypeScript 检查与 Vite 生产构建零报错通过
  - `.venv/bin/pytest -v` **22/22** 全量自动化测试通过（新增 4 组覆盖 OLE2 非 Excel 拦截/Windows 路径脱敏/无缓存公式求值、重复子表头/双层合并表头/解析失败模板、防双倍乘权/列映射/横幅表头与真实四标段零串标招标检索的回归测试）
  - 真实 Headless Microsoft Edge CDP 实测本地在线服务（`1440×900` / `1024×768` / `900×700` × 浅色/深色共 6 组视口零横向溢出、0 JS 异常、Hero 评分卡配色正确、点击「评分明细」与「模板比对」交互切换、以及「移除独立评分表」实时更新与提示闭环）

---

### Milestone 8 — `v0.8.0`（2026-12-14）
- **阶段目标**：补齐两大核心能力——① **招标文件内嵌 Excel 附件提取与投标格式一致性比对**（自动提取 Word/PDF 中内嵌的报价表等 Excel 模板，并与投标文件正文表格或内嵌附件对比列数、表头、顺序、固定行项与填报完整性）；② **独立评分表上传区、三级评分体系构建与多 Agent 分工模拟评分**（支持上传独立 Excel 评分表、自动从招标文件提取或按行业惯例构思，覆盖「总评分表含加权/报价/POC」与「技术评分表」，由多 Agent 分工联合检索招标与投标内容打分，并在报告顶部醒目展示评分情况与最终评分）。
- **核心变更内容**：
  1. **Word/PDF 内嵌 Excel 提取与模板格式比对引擎（`backend/parsers/excel_parser.py` / `template_comparator.py` / `docx_parser.py` / `pdf_parser.py` / `indexer.py` / `models.py`）**：
     - 新增零新增第三方二进制依赖的 `excel_parser.py`：支持 `.xlsx`/`.xlsm`（`openpyxl` 合并单元格展开与 `%` 百分比保留）、纯 Python OLE2 CFB 解包器（兼容 `Package` 流、`\x01Ole10Native` 嵌入文件流及 Excel 97-2003 BIFF8 `.xls`）与多编码 `.csv`，内置智能表头行检测；
     - 升级 `docx_parser.py`（`CURRENT_AST_VERSION = 3`）提取 `word/embeddings/*` 与 `<w:object>/<o:OLEObject>` 并精准锚定所属章节及页码，`pdf_parser.py` 同步提取 PDF 嵌入式 Excel 附件，`indexer.py` 将内嵌 Excel 纳入检索与招标摘要；修正 Word 表格「合计/总计」汇总行空单元格误报；
     - 新增 `template_comparator.py`：自动将招标内嵌 Excel 模板（智能跳过纯评分表）与投标正文表格及内嵌 Excel 匹配，精确识别列数不一致、缺列、新增列、列序调换、表头表述变化、模板预设行缺失、空白漏填与占位符，并自动降权通用列（`序号/备注`）防误匹配；同步输出 `TemplateFormatComparison` 与 `template_format_mismatch` 确定性红线。
  2. **三级双层评分体系与多 Agent 分工评分引擎（`backend/agents/scoring_engine.py` / `master_agent.py` / `worker_engine.py` / `report_agent.py` / `llm/prompts.py` / `schemas.py` / `db.py` / `routers/projects.py`）**：
     - 新增 `POST /api/projects/{id}/scoring-table/upload` 与 `DELETE /api/projects/{id}/scoring-table`（0-Token 本地解析，支持 `.xlsx/.xlsm/.xls/.csv`），SQLite `projects` 表平滑自动迁移 `scoring_doc_json` 与 `scoring_plan_json` 列；
     - 实现三级获取优先级：① 用户独立上传评分表（含多 Sheet `总评分表 + 技术评分表` 防重复计分兜底）→ ② 从招标文件按目标标段精准提取 → ③ 招标文件无明确评分表时按政企招标行业惯例构思加权总评分表与技术评分表；
     - 多 Agent 并发分工评分（`score_single_criterion`）：每个评分项同步检索《招标文件》对应要求与《投标文件》对应响应内容，按需调用视觉模型核验证照/案例扫描件，对超界分值严格钳制并对报价表留空/待补充施加零分硬锁，透明区分「实评」与「基准估算/待现场（报价、POC）」，通过 `aggregate_scoring_summary` 完成精确加权汇总。
  3. **工作台评分表上传区、醒目报告总评卡片与全格式导出同步（`MasterChatPane.tsx` / `ReportView.tsx` / `LiveRunView.tsx` / `EvidenceView.tsx` / `InspectorPane.tsx` / `App.tsx` / `exporters/*.py`）**：
     - 在中栏顶部双文档槽下方新增克制纤薄的 macOS 风格「评分表上传条」（支持拖拽、文件选择、工作区样本与一键移除），浅色/深色/窄窗口零溢出；
     - 在 `ReportView` 顶部置顶醒目展示 **「模拟最终评分」Hero 卡片**（大号最终综合评分、评级、来源徽标、技术标得分、实评项得分与总评分表各加权维度进度条），新增 `评分明细` 与 `模板比对` 筛选视图，点击条目直跳 `EvidenceView` 查看评分依据、招标要求证据、原文与内嵌 Excel 渲染；
     - 离线单文件 HTML 报告（同步脱敏 `scoring_doc.metadata.source_path`）、Word 报告（`.docx`）与 Excel 销项表（`.xlsx`）全部同步输出模拟评分总览与模板格式比对表；升级版本号至 `v0.8.0`，`.gitignore` 增补 `*.xls` / `*.xlsm`。
- **涉及主要文件**：
  - 新增：`backend/parsers/excel_parser.py`、`backend/parsers/template_comparator.py`、`backend/agents/scoring_engine.py`、`tests/test_excel_and_scoring.py`
  - 修改：`backend/parsers/models.py`、`backend/parsers/docx_parser.py`、`backend/parsers/pdf_parser.py`、`backend/parsers/indexer.py`、`backend/schemas.py`、`backend/db.py`、`backend/config.py`、`backend/llm/prompts.py`、`backend/agents/master_agent.py`、`backend/agents/worker_engine.py`、`backend/agents/report_agent.py`、`backend/routers/projects.py`、`backend/exporters/html_exporter.py`、`backend/exporters/docx_exporter.py`、`backend/exporters/xlsx_exporter.py`、`frontend/src/types.ts`、`frontend/src/api.ts`、`frontend/src/App.tsx`、`frontend/src/components/MasterChatPane.tsx`、`frontend/src/components/InspectorPane.tsx`、`frontend/src/components/LiveRunView.tsx`、`frontend/src/components/ReportView.tsx`、`frontend/src/components/EvidenceView.tsx`、`pyproject.toml`、`packaging/bidguard.iss`、`.gitignore`、`README.md`、`docs/HANDOVER.md`
- **验证记录**：
  - `(cd frontend && npm run build)` TypeScript 检查与 Vite 生产单文件打包零报错通过
  - `.venv/bin/pytest -v` 18 项全量自动化测试通过（涵盖 OOXML `.xlsx` / OLE2 `Package` / `\x01Ole10Native` / BIFF8 `.xls` / GB18030 `.csv` 提取、模板一致/缺列/换序/占位符/防误匹配比对、三级评分表获取、多 Agent 双文档分工评分加权汇总、HTML/DOCX/XLSX 导出脱敏与旧版 SQLite 自动迁移）
  - Headless Microsoft Edge 实测导出单文件静态 HTML 报告完整渲染，确认「模拟最终评分」Hero 卡片、总评分表加权维度、评分明细与模板比对 DOM 零报错呈现
- **已知边界与下一阶段建议**：
  - 报价分（依赖全量竞争对手报价基准价）与现场 POC 演示分在单标自检模式下透明标记为「估算」或「待现场评定」，后续可支持用户在评分表卡片上手动录入模拟报价基准价或微调权重并即时重算总分。

---

### Milestone 7 — `v0.7.0`（2026-12-12）
- **阶段目标**：交付**真正零环境依赖的 Windows 独立可执行软件**（提供单文件图形安装版 `BidGuard-Setup-x64.exe` 与绿色便携版 `BidGuard-Windows-x64.zip` 双形态），并实现**强制首启大模型 API 与角色模型选择配置门禁**——打开软件后必须填写自己的大模型 API 并完成各角色模型选择配置，方能解锁进入主工作台。
- **核心变更内容**：
  1. **后端配置门禁与契约加固（`backend/schemas.py` / `backend/db.py` / `backend/routers/settings.py` / `backend/llm/gateway.py` / `backend/main.py` / `backend/routers/chat_stream.py`）**：
     - 在 `AppSettings` 新增 `setup_completed` 字段并新增 `SetupStatus` 模型与 `evaluate_setup_status` 权威校验器：强制要求至少一家启用供应商具备合法 `http(s)://` Base URL 与非空 API Key，且 `master`、`text_worker`、`report_assembler`（以及启用状态下的 `vision_worker`）全部绑定有效供应商与非空模型；
     - 冻结桌面态（`IS_FROZEN`）禁止静默读取宿主环境变量密钥，确保全新安装 100% 由用户显式填写自身 API；旧版 `v0.6.0` 已配置数据库自动平滑迁移；
     - 新增 `POST /api/settings/complete` 严格激活接口（未完善配置一律返回 `400`），`PUT /api/settings` 自动同步 `setup_status`（清空密钥或移除必填模型立即失效重新上锁），`/api/health` 返回 `configured` 状态；加固 `LLMGateway.resolve_role` 校验 `base_url` 与 `model`。
  2. **原生两步式强制初始化向导与重锁闭环（`frontend/src/components/SetupGate.tsx` / `ModelPicker.tsx` / `utils/setupHelpers.ts` / `SettingsModal.tsx` / `App.tsx`）**：
     - 首屏先查询 `/api/settings`（离线静态 HTML 报告快照模式不受影响），在 `setup_status.is_configured !== true` 时完全阻塞工作台渲染与快捷键，仅展示不可跳过的全屏两步配置门禁：第一步「配置 API」（8 家主流供应商预设 + 自定义兼容网关 + 实时 `/models` 模型同步 + 连通性测试）→ 第二步「选择模型」（四角色路由状态徽标、自动映射至已配密钥供应商、按推荐填充 / 主控同步至文本报告、视觉角色可选开关与缺模型防误解锁保护）；
     - 抽离共享 `ModelPicker`（支持实时 `/models` 搜索、常用预设模型兜底与手动输入模型 ID）；若用户后续在设置面板清空密钥或破坏必填模型，保存后立即自动重新锁回配置门禁；新增 `resolveSetupStatus` 兜底容错，防止旧版未重启后端缺失 `setup_status` 字段导致前端白屏；新增内联 SVG 图标消除 `/favicon.ico` 404。
  3. **Windows 零依赖打包与单文件安装程序升级（`launcher.py` / `packaging/bidguard.spec` / `packaging/bidguard.iss` / `scripts/build_windows.ps1` / `.github/workflows/release.yml`）**：
     - `packaging/bidguard.spec` 新增 `collect_all("PIL")`（确保 WebP/JPEG 编码器原生库完整打入）、显式捆绑 `vcruntime140.dll` / `vcruntime140_1.dll` / `msvcp140.dll`（无 VC++ 运行库的裸机 Windows 亦可直接运行）以及 `bidguard.ico` 与 `tkinter`；
     - 新增 Inno Setup 6 中文图形安装脚本 `packaging/bidguard.iss`，生成免管理员权限的单文件安装程序 `BidGuard-Setup-x64.exe`，通过 `.installed` 标记将用户数据持久化至 `%LOCALAPPDATA%\BidGuard\data`；
     - 升级 `launcher.py`：新增 `certifi` SSL 证书兜底、`runtime.json` 跨端口单实例窗口复用、Edge → Chrome `--app=` → 默认浏览器三层降级、控制窗嵌入 `.ico` 图标与配置就绪态提示，并将 `--self-test` 升级为同时校验首启门禁 400/200 闭环及 JPEG/WebP/PDF/DOCX/certifi/tkinter；
     - 同步升级 `APP_VERSION` 与 `pyproject.toml` 至 `0.7.0`，`.gitignore` 新增 `BidGuard-*.exe`。
- **涉及主要文件**：
  - 新增：`frontend/src/components/SetupGate.tsx`、`frontend/src/components/ModelPicker.tsx`、`frontend/src/utils/setupHelpers.ts`、`packaging/bidguard.iss`
  - 修改：`backend/config.py`、`backend/schemas.py`、`backend/db.py`、`backend/llm/gateway.py`、`backend/main.py`、`backend/routers/settings.py`、`backend/routers/projects.py`、`backend/routers/chat_stream.py`、`backend/exporters/html_exporter.py`、`frontend/index.html`、`frontend/src/types.ts`、`frontend/src/api.ts`、`frontend/src/App.tsx`、`frontend/src/components/SettingsModal.tsx`、`launcher.py`、`packaging/bidguard.spec`、`scripts/build_windows.ps1`、`.github/workflows/release.yml`、`pyproject.toml`、`.gitignore`、`tests/test_ui_and_handover.py`、`README.md`、`docs/HANDOVER.md`
- **验证记录**：
  - `(cd frontend && npm run build)` 类型检查与 Vite 单文件构建零报错通过
  - `.venv/bin/pytest -v` 12 项全量自动化测试通过（含强制首启门禁 400/200/重锁/旧库迁移、`resolve_runtime_paths` 安装态与便携态、`launcher.py --self-test` 完整冒烟）
  - Headless Microsoft Edge CDP 实测全新空库启动拦截、`1440×900` / `1024×768` / `900×700` 浅色与深色模式零溢出、Step 1→Step 2→禁用可选视觉→解锁进入工作台→刷新保持→清空密钥即时重锁全链路通过
  - GitHub Actions `windows-latest` 原生编译、全量 `pytest`、`BidGuard.exe --self-test` 冒烟，自动构建并发布 `BidGuard-Setup-x64.exe` 与 `BidGuard-Windows-x64.zip` 至 `v0.7.0` Release
- **已知边界与下一阶段建议**：
  - Windows 安装程序与便携可执行文件未购买商业 Authenticode 代码签名证书，首次在部分 Windows 终端运行若触发 Microsoft Defender SmartScreen 提示，点击「更多信息 → 仍要运行」即可。

---

### Milestone 6 — `v0.6.0`（2026-11-16）
- **阶段目标**：将报告导出升级为与工作台像素级同源的**单文件静态交互式 HTML 报告**，使报告审阅者双击 `.html` 文件即可在浏览器离线完整交互查看报告结论、实况清单、全部章节原文、长表格及扫描件大图。
- **核心变更内容**：
  1. **真同源 React + Tailwind v4 静态快照架构（`frontend/vite.config.ts` / `frontend/src/snapshot.ts` / `frontend/src/api.ts` / `frontend/src/App.tsx`）**：配置 Vite 单 CSS/单 JS 打包（`cssCodeSplit: false`、`inlineDynamicImports: true`）；新增 `OfflineReportSnapshot` 契约与 `snapshot.ts` 离线适配器，离线打开 HTML 时自动读取内嵌 `#bidguard-report-snapshot` JSON，零网络请求与零 SSE 连接同步渲染只读交互态工作台。
  2. **全链路交互升级与导出入口收敛（`TopToolbar.tsx` / `MasterChatPane.tsx` / `InspectorPane.tsx` / `LiveRunView.tsx` / `ReportView.tsx` / `EvidenceView.tsx`）**：将工作台顶栏与会话报告卡的 Word/Excel 按钮统一收敛为一键 **`导出报告`** 按钮（`Blob` 下载含加载态）；离线报告保留 Activity Capsule 用量浮层、浅色/深色切换、`⌘\` 面板折叠（`< 860px` 抽屉化）、`实况`/`报告`/`原文` 三段联动；`ReportView` 完整展示全部 `priority_actions`，`EvidenceView` 补充展示 `vision_note` 与 `remediation` 并支持 `>35` 行长表格一键展开/收起及全屏灯箱 `Esc` 关闭。
  3. **单文件 HTML 导出引擎与并发 WebP 压缩（`backend/exporters/html_exporter.py` / `backend/routers/reports.py`）**：新增 `GET /api/projects/{id}/export/html`；按 `source_key` 去重读取响应文件全量内嵌图片（支持 `.docx`/`.pdf` 与已缓存 `.jpg` 兜底），通过 `ThreadPoolExecutor` 并发合成白底并压缩为 `max_side=1000` WebP 缓存于 `MEDIA_CACHE_DIR`；剔除 `source_path` 本地绝对路径并对 JSON/CSS/JS 做防注入转义（保留 `/export/docx` 与 `/export/xlsx` 路由向后兼容）。
  4. **涉密防误提交与版本号更新（`.gitignore` / `backend/config.py` / `backend/main.py`）**：将 `*检查报告.html` 与 `*核查报告.html` 纳入 `.gitignore`，升级 `APP_VERSION` 至 `0.6.0`。
- **涉及主要文件**：
  - 新增：`backend/exporters/html_exporter.py`、`frontend/src/snapshot.ts`
  - 修改：`backend/config.py`、`backend/main.py`、`backend/routers/reports.py`、`frontend/vite.config.ts`、`frontend/src/types.ts`、`frontend/src/api.ts`、`frontend/src/App.tsx`、`frontend/src/components/TopToolbar.tsx`、`frontend/src/components/MasterChatPane.tsx`、`frontend/src/components/InspectorPane.tsx`、`frontend/src/components/LiveRunView.tsx`、`frontend/src/components/ReportView.tsx`、`frontend/src/components/EvidenceView.tsx`、`.gitignore`、`tests/test_ui_and_handover.py`、`tests/test_engine.py`、`README.md`、`docs/HANDOVER.md`
- **验证记录**：
  - `(cd frontend && npm run build)` 类型检查与单文件资产打包零报错通过（CSS `57.24 kB` / JS `323.84 kB`）
  - `.venv/bin/pytest -v` 11 项全量自动化测试通过（含合成 `.docx` XSS 转义、`source_path` 脱敏、45 行表格、RGBA->WebP 转码及真实样本全链路 HTML 导出测试）
  - 真实 636 页 / 488 图样本（`proj_167124d0da`）冷导出耗时 `2.49s`、缓存复用 `0.11s`，产出单文件 `22.87 MB`
  - Headless Microsoft Edge CDP 实测 `file://` 离线运行及 `1440×900` / `1024×768` / `390×844` 三视口零横向溢出、0 JS 异常、0 网络外联、图片全加载、572 行表格展开与灯箱 `Esc` 关闭全部通过；重启本地 `127.0.0.1:8000` 验证在线界面一键导出 `200 OK`
- **已知边界与下一阶段建议**：
  - 静态 HTML 报告内嵌全书文本与 WebP 压缩图，600+ 页标书导出包约 `20–25 MB`，支持任意现代浏览器离线秒开；`/export/docx` 与 `/export/xlsx` 后端接口继续保留以供脚本或兼容调用。

---

### Milestone 5 — `v0.5.0`（2026-11-16）
- **阶段目标**：补齐独立免 Python 的 Windows 桌面可执行打包能力、建立 GitHub Actions 自动发版 Release 流水线（产出 `BidGuard-Windows-x64.zip`），并完成 GitHub 远端库（`artxom/BidCheck`）起始版本上传。
- **核心变更内容**：
  1. **冻结运行时适配（`backend/config.py` / `backend/main.py` / `backend/exporters/docx_exporter.py`）**：新增 `resolve_runtime_paths`，自动识别 PyInstaller `_MEIPASS` 只读前端资产目录与可执行文件同级便携 `data/` 目录（含只读目录向 `%LOCALAPPDATA%\BidGuard\data` 安全回退）；修正 SPA `is_relative_to` 路径校检与 Windows Word 导出默认微软雅黑字体；`/api/health` 新增 `app` 与 `version` 字段。
  2. **独立桌面启动器与打包工程（`launcher.py` / `packaging/` / `scripts/build_windows.ps1`）**：实现无控制台日志兜底重定向、端口自动探测、Edge `--app=` 独立应用窗打开（含默认浏览器降级）、紧凑 `tkinter` 托盘控制窗及 `--self-test` 冒烟模式；完成多分辨率 `.ico` 图标生成脚本、PyInstaller `--onedir` `.spec` 与一键打 zip + SHA256 的 PowerShell 脚本（禁止将运行前测试产生的 `data/` 打入发布包）。
  3. **GitHub Actions 自动发版（`.github/workflows/release.yml`）**：监听 `v*` 标签推送、`release.published` 及 `workflow_dispatch`，在 `windows-latest` 上自动执行前端构建、`pytest` 全量门禁、PyInstaller 打包、`BidGuard.exe --self-test` 实跑校验，并通过 `softprops/action-gh-release@v2` 将 `BidGuard-Windows-x64.zip` 上传至 GitHub Releases。
  4. **CI 兼容与工程修复（`pyproject.toml` / `.gitignore` / `tests/`）**：补齐 `[build-system]`、`backend*` 包发现声明、显式 `httpx` / `certifi` 与 `packaging` 依赖；修复 `tests/test_ui_and_handover.py` 误引未声明的 `httpx2` 并新增冻结路径、图标生成、`launcher.py --self-test`、无本地样本 CI 合成 `.docx` 解析导出与发版工作流结构验证。
- **涉及主要文件**：
  - 新增：`launcher.py`、`packaging/generate_icon.py`、`packaging/bidguard.spec`、`scripts/build_windows.ps1`、`.github/workflows/release.yml`
  - 修改：`pyproject.toml`、`.gitignore`、`backend/config.py`、`backend/main.py`、`backend/exporters/docx_exporter.py`、`tests/test_ui_and_handover.py`、`README.md`、`docs/HANDOVER.md`
- **验证记录**：
  - `(cd frontend && npm run build)` 类型检查与 Vite 生产构建零错误通过
  - `.venv/bin/pytest -v` 10 项全量自动化测试通过（含 `launcher.py --self-test` 与合成 `.docx`/`.xlsx` 导出测试）
- **已知边界与下一阶段建议**：
  - Windows 安装包未做商业 Authenticode 代码签名，首次双击运行若遇 Windows Defender SmartScreen 蓝屏提示，点击「更多信息 -> 仍要运行」即可；macOS 本机无法交叉编译 Windows PE 二进制，实际 `BidGuard.exe` 与 `BidGuard-Windows-x64.zip` 由 GitHub Actions `windows-latest` 云端原生编译与冒烟校验生成。

---

### Milestone 4 — `v0.4.0`（2026-11-16）
- **阶段目标**：将双文件上传后的自动规划重构为 0-Token 预检确认闭环，解决推理模型（`deepseek-v4-pro` / `deepseek-flash`）默认思考链耗尽 `max_tokens` 导致的空 JSON 截断与同参盲目重试问题，并修复招标摘要合同泄漏、公共表格误删及目录截断缺陷。
- **核心变更内容**：
  1. **0-Token 上传预检确认与任务可取消闭环**：移除 `backend/routers/projects.py` 上传后自动启动大模型的偷跑逻辑，改为输出 `precheck_card`（展示页数、标段选择器、18 处本地形式预警及预计输入 Token），由用户显式点击「生成检查计划」后启动；新增 `POST /api/projects/{id}/cancel` 及顶栏/底部「停止」控制、规划阶段每秒耗时心跳与 `/chat`、`/plan` 异常防卡死保护。
  2. **推理模型防截断适配与网关止血**：在 `backend/llm/gateway.py` 缓存 `/models` 能力元数据，为支持 `effort` 的模型自动协商 `reasoning_effort="low"` 与 `response_format={"type": "json_object"}`（遇 HTTP 400 自动零损耗剥离降级），将各角色 `max_tokens` 提升至 `16384 / 4096 / 2048 / 6144`，关闭 SDK 隐式重试；遇到 `finish_reason="length"` 截断立即抛出 `NonRetryableLLMError` 并诊断思考 Token 消耗，严禁同参重试；每次调用记账后立即推送 SSE 遥测并修正单次耗时计时器；升级 `test_connection` 防止推理模型 `max_tokens=16` 空回复假阳性。
  3. **章节层级状态机与全书紧凑目录修复**：新增 `CURRENT_AST_VERSION = 2`（自动刷新旧 AST 缓存）；拆分 `CN_CHAPTER_RE` 与 `CN_APPENDIX_RE` 并加入章级归属保护（修复第五章合同附件越权弹出及第四章 `附件：身份证...` 污染面包屑，并放宽 `CN_H2_RE` 冒号结尾标题识别），使 `build_tender_digest` 彻底剔除第五章合同样板并完整保留第三/四章非功能需求；`build_response_outline_summary` 默认输出全书紧凑骨架目录（~3.8k 字符完整覆盖 `P1–P636`）。
  4. **严格遵守用户单价手工维护要求**：保留既有 `MODEL_PRICING_RULES` 与缓存折扣系数未做改动。
- **涉及主要文件**：
  - 后端：`backend/schemas.py`、`backend/parsers/models.py`、`backend/parsers/docx_parser.py`、`backend/parsers/pdf_parser.py`、`backend/parsers/indexer.py`、`backend/llm/gateway.py`、`backend/agents/master_agent.py`、`backend/agents/worker_engine.py`、`backend/agents/report_agent.py`、`backend/routers/projects.py`、`backend/routers/chat_stream.py`
  - 前端：`frontend/src/types.ts`、`frontend/src/api.ts`、`frontend/src/App.tsx`、`frontend/src/components/TopToolbar.tsx`、`frontend/src/components/MasterChatPane.tsx`
  - 文档与测试：`docs/HANDOVER.md`、`tests/test_ui_and_handover.py`
- **验证记录**：
  - `(cd frontend && npm run build)` 类型检查与 Vite 生产构建零报错通过
  - `.venv/bin/pytest -v` 9 项全量自动化测试通过（含 0-Token 预检验证、第五章剔除与非功能需求完整保留测试、`finish_reason="length"` 截断零重试测试、HTTP 400 参数降级测试、`/cancel` 任务中止测试）
  - 重启本地 `127.0.0.1:8000` 服务并验证 `/api/health` 与最新静态资源包加载
- **已知边界与下一阶段建议**：
  - 当前 `deepseek-v4-pro` 等单价由用户在设置面板手工维护；若接入支持直返 `usage.cost` 的聚合网关可自动读取账单实扣金额。

---

### Milestone 3 — `v0.3.0`（2026-11-16）
- **阶段目标**：将设置面板的模型选择升级为通过供应商 `/models` API 动态拉取实时清单并自动联动单价，同时把执行前预估升级为基于真实文档检索分块与角色单价的精确测算，并加固缓存命中与直返费用计费精度。
- **核心变更内容**：
  1. **动态模型列表 API 接入**：在 `backend/llm/gateway.py` 新增 `LLMGateway.list_models`（5 分钟 TTL 内存缓存、自动剥离 Gemini `models/` 前缀、过滤 embedding/whisper 等非对话模型、解析 OpenRouter `pricing` 或内置参考单价目录 `MODEL_PRICING_RULES`、推断多模态 `VL` 视觉支持），并暴露 `POST /api/settings/models` 接口。
  2. **macOS 可搜索模型选择器与单价联动**：重构 `frontend/src/components/SettingsModal.tsx`，在「供应商」页提供基于实时 API 模型列表的下拉测试选择器与状态反馈；在「模型路由」页实现带搜索过滤、自适应上下防裁切弹向（第 3、4 角色向上展开）、`VL` 视觉置顶标记、自定义接入点兜底及选中模型自动回填输入/输出单价。
  3. **Token 与费用测算/计费精度升级**：在 `backend/schemas.py` 新增 `TelemetrySnapshot.estimated_plan_cost`；在 `backend/agents/master_agent.py` 实现 `_estimate_plan_metrics`，依据响应文件实际命中的候选章节字符数、扫描件图片数与四角色绑定单价计算执行前预估费用及耗时，并在 `TopToolbar` 用量浮层与规划卡片中展示；在 `LLMGateway.chat_json` 中新增 `cached_tokens` / `prompt_cache_hit_tokens` 缓存命中折扣与 `usage.cost` 网关实扣金额识别。
- **涉及主要文件**：
  - 后端：`backend/config.py`、`backend/schemas.py`、`backend/llm/gateway.py`、`backend/routers/settings.py`、`backend/routers/projects.py`、`backend/agents/master_agent.py`
  - 前端：`frontend/src/types.ts`、`frontend/src/api.ts`、`frontend/src/components/SettingsModal.tsx`、`frontend/src/components/TopToolbar.tsx`
  - 文档与测试：`docs/HANDOVER.md`、`tests/test_ui_and_handover.py`
- **验证记录**：
  - `(cd frontend && npm run build)` 类型检查与 Vite 生产编译零错误通过
  - `.venv/bin/pytest -v` 7 项全量自动化测试通过（新增动态模型拉取过滤/价格解析、分块费用预估、缓存命中计费测试）
  - 重启本地 `127.0.0.1:8000` 服务并验证 `/api/health`、`POST /api/settings/models` 契约与页面静态加载
- **已知边界与下一阶段建议**：
  - 国内部分中转网关或私有部署端点若不实现标准 `/models` 或不返回 `pricing` 字段，选择器会自动保留输入自定义模型 ID 能力，单价框支持用户按实际协议折扣微调。

---

### Milestone 2 — `v0.2.0`（2026-11-16）
- **阶段目标**：精简全站冗余提示文案，升级原生 macOS 视觉层次与操控质感，支持深色模式（Dark Mode），建立严格的工程交接文档体系与 GitHub 同步规程。
- **核心变更内容**：
  1. **深色模式与三态外观引擎**：新增 `frontend/src/theme.ts` 与 `frontend/index.html` 首屏防闪烁脚本，基于 Tailwind v4 `@custom-variant dark (&:where(.dark, .dark *))` 实现 `浅色 / 深色 / 自动跟随系统` 三态切换（支持顶栏一键切换与设置面板三态选择，自动持久化至 `localStorage` 并实时响应 macOS 系统外观变化）。
  2. **macOS 原生材质、防溢出与操控质感升级**：在 `frontend/src/index.css` 建立高饱和毛玻璃工具栏（`.macos-toolbar`）、对称居中遥测胶囊、渐变源列表侧栏（`.macos-sidebar`，窄窗口自动抽屉化防裁切）、微高光内描边卡片（`.macos-card`）、内凹槽控件（`.macos-well` / `.macos-capsule` / `.macos-segmented`）、原生上下双箭头下拉框（`.macos-select`，防止长章节名横向撑破原文检视器）、光泽按钮与浮层提示条；修复空会话区假滚动条、左侧文档槽样本浮层越界、历史规划卡主按钮竞争与设置四角色面板裁切问题。
  3. **全站克制化文案与后端鲁棒性加固**：全面剔除前端空状态、设置项说明、筛选器与后端 Master 规划卡/报告卡中的教学式冗长提示词；将五大检查维度统一精简为四字标签（`资格审查`、`商务资信`、`技术方案`、`采购需求`、`形式红线`）；修复全局红线检查项 `is_global_redline` 关键词匹配、异常失败项报告结论防误判硬锁及不存在项目的 `/chat`、`plan` 路由 `404` 边界处理。
  4. **工程化启动与交接门禁体系**：升级 `run.sh` 支持检测前端源码变更自动增量重编译；在 `.gitignore` 排除 `*.tsbuildinfo`；新增 `AGENTS.md`、`.env.example`、重写 `README.md`、新建 `docs/HANDOVER.md` 及全覆盖回归测试 `tests/test_ui_and_handover.py`。
- **涉及主要文件**：
  - 前端：`frontend/index.html`、`frontend/package.json`、`frontend/src/index.css`、`frontend/src/theme.ts`、`frontend/src/types.ts`、`frontend/src/api.ts`、`frontend/src/App.tsx`、`frontend/src/components/*.tsx`（全部 8 个组件）
  - 后端：`backend/main.py`、`backend/config.py`、`backend/schemas.py`、`backend/db.py`、`backend/llm/gateway.py`、`backend/llm/prompts.py`、`backend/routers/projects.py`、`backend/routers/chat_stream.py`、`backend/agents/*.py`
  - 工程与文档：`.gitignore`、`pyproject.toml`、`run.sh`、`.env.example`、`AGENTS.md`、`README.md`、`docs/HANDOVER.md`、`tests/test_ui_and_handover.py`
- **验证记录**：
  - `cd frontend && npm run build`（`tsc -b && vite build` 零错误通过，验证 `.macos-*` 与 `:where(.dark,.dark *)` 规则）
  - `.venv/bin/pytest -v` 全量通过（含百兆真实标书解析、导出、API 边界与全局红线核查测试）
  - 真实 Chromium (Microsoft Edge Headless CDP) 多分辨率（`1440×900` / `1024×768` / `900×700`）浅色与深色模式逐屏渲染截图与 DOM 几何零溢出实测通过
- **已知边界与下一阶段建议**：
  - 当前导出 Word/Excel 报告采用固定商务浅底打印配色（符合线下纸质审阅与打印习惯，不受网页深色模式影响）；
  - 后续迭代可按需增加「自定义核查规则模板保存」或「新旧两版响应文件差异对比视图」。

---

### Milestone 1 — `v0.1.0`（2026-11-16，Commits `cd404d5` ~ `61cccca`）
- **阶段目标**：完成标书自动检查工作台首版全栈核心能力交付。
- **核心变更内容**：
  1. `cd404d5`：工程初始化、`.gitignore` 涉密隔离、原生 OOXML（`.docx`）/ PyMuPDF（`.pdf`）流式解析器、目录 `PAGEREF` 页码锚定、6 类确定性红线扫描器与混合章节检索器。
  2. `9b8f916`：SQLite WAL 仓储、多供应商 OpenAI 兼容网关、四角色路由与并发信号量、Master / Worker / Vision / Report 多 Agent 协同内核与实时遥测总线。
  3. `4439cd6`：FastAPI REST + SSE 服务层与初版 macOS 三栏式 React 前端工作台。
  4. `61cccca`：Word（`.docx`）核查报告与 Excel（`.xlsx`）整改销项表导出器、`run.sh` 一键启动脚本及真实百兆标书样本端到端自动化测试。
