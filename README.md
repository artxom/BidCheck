# 标书智检 (BidGuard)

面向中国大陆政企招投标场景的响应完整性与形式红线自动核查工作台。采用 **Master Agent 全局主控 + 确定性红线扫描 + 并发文本/视觉核验 + 报告总装** 架构，配备原生 macOS 质感三栏工作台（支持浅色 / 深色 / 跟随系统外观）。

> 工程架构、接口契约、每次迭代交接规范与 GitHub 同步指南详见：**[docs/HANDOVER.md](docs/HANDOVER.md)**

---

## 核心特性

- **百兆标书秒级拆解与内嵌 Excel 提取**：原生流式解析 `.docx`（OOXML）与 `.pdf`（PyMuPDF），自动提取 Word/PDF 中内嵌的 `.xlsx` / OLE2 `Package` / `Ole10Native` / BIFF8 `.xls` 附件模板，并与投标文件正文表格或内嵌 Excel 自动比对列数、表头、顺序、固定行项与填报完整性。
- **双层评分体系与多 Agent 分工模拟打分**：提供独立评分表上传区（支持 `.xlsx/.xlsm/.xls/.csv`），留空时自动从招标文件提取（按目标标段隔离），若招标文件无明确评分表则结合行业惯例自动构思加权总评分表与技术评分表；并发评分专员同步检索招标要求与投标响应给出逐项得分与提分建议，报告顶部醒目呈现最终综合评分与各加权维度分布。
- **零 Token 固有红线预警**：内置封面留空、`（待补充）` 占位符、关键表空单元格、招标 Excel 模板格式不一致、采购人抬头/标段防串标错名、空章节及落款签章位确定性扫描，并对大模型结果施加防漏判硬锁。
- **四角色模型路由与实时遥测**：支持阿里云百炼（通义千问）、DeepSeek、火山豆包、硅基流动、OpenAI、Gemini、OpenRouter 及任意 OpenAI 兼容网关；前台胶囊实时展示进度、并发数、Token 消耗、费用与动态 ETA。
- **macOS 原生克制体验**：三栏分屏（项目侧栏 · Master 会话 · 实况/报告/原文检视器），精简无冗余提示文案，支持浅色、深色与跟随系统自动切换。
- **同源交互式单文件 HTML 报告导出**：一键导出与工作台像素级一致的单文件静态 HTML 报告，双击即可在任意浏览器离线完整交互查看报告结论、实况清单、全书章节原文、展开长表格与扫描件大图预览。

---

## 快速启动

### 方式一：Windows 零依赖独立桌面版（推荐终端用户）

**无需安装 Python、Node.js 或 VC++ 运行库**：
- **单文件安装版（推荐）**：在 GitHub 右侧 **Releases** 下载带版本号的安装包 `BidGuard-v0.9.0-Setup-x64.exe`，双击按向导安装（无需管理员权限），安装完毕打开即呈现单一桌面应用窗口（无独立后台控制窗，关闭主窗口即自动安全退出）；
- **绿色便携版**：下载 `BidGuard-v0.9.0-Windows-x64.zip` 完整解压至任意本地目录，双击 **`BidGuard.exe`** 直接运行。

**首次启动配置流程（必填）**：
1. 软件打开后将自动进入初始化配置向导（未完成配置前无法进入主工作台）；
2. **第一步「配置 API」**：选择大模型供应商（或自定义 OpenAI 兼容网关），填写自己的 `Base URL` 与 `API Key`，支持一键拉取模型列表与连通性测试；
3. **第二步「选择模型」**：为主控规划、文本核查、视觉验图（可选）及报告总装绑定模型后，点击「完成配置并进入工作台」即可使用（配置保存在本地数据库，后续启动自动免重配）。

> 如需在本地 Windows 环境自行打包：`pwsh -NoProfile -ExecutionPolicy Bypass -File scripts/build_windows.ps1`，将在 `release/` 下生成带版本号的 `BidGuard-v0.9.0-Setup-x64.exe` 与 `BidGuard-v0.9.0-Windows-x64.zip`。推送 `v*` 标签（如 `git tag -a v0.9.0 -m "Release v0.9.0" && git push origin v0.9.0`）即可触发 GitHub Actions 自动编译测试并发布至 Releases。

### 方式二：macOS / Linux 源码一键启动

环境要求：**macOS / Linux**，**Python ≥ 3.11**，**Node.js ≥ 20**。

```bash
chmod +x run.sh
./run.sh
```

启动后浏览器访问 `http://127.0.0.1:8000`（`run.sh` 会自动维护 `.venv` 并在前端源码变更时自动重新编译静态产物）。

### 常用快捷键

| 快捷键 | 功能 |
| :--- | :--- |
| `⌘ ,` (`Ctrl + ,`) | 打开设置（供应商 API Key / 四角色路由 / 外观切换） |
| `⌘ \` (`Ctrl + \`) | 展开 / 收起左侧项目栏 |
| `Esc` | 关闭设置面板或扫描件大图预览 |

---

## 目录结构

```text
.
├── launcher.py              # 独立桌面启动器（支持 Windows 无控制台适配、端口自适应与 --self-test）
├── backend/
│   ├── main.py              # FastAPI 单体入口与静态 SPA 托管
│   ├── config.py            # 源码/PyInstaller 冻结双模式路径解析、主流供应商预设与四角色定义
│   ├── schemas.py           # 全局 Pydantic 数据契约
│   ├── db.py                # SQLite (WAL) 仓储、断点持久化与 Token 台账
│   ├── parsers/             # OOXML (.docx) / PDF 解析器、确定性扫描与混合检索器
│   ├── llm/                 # OpenAI 兼容异步网关、角色并发信号量与 SSE 事件总线
│   ├── agents/              # Master 主控、并发 Worker 引擎、Report 组装 Agent
│   ├── exporters/           # 交互式单文件 HTML 快照报告（及兼容 Word/Excel）导出器
│   └── routers/             # 项目/上传、会话/SSE、报告导出、系统设置 API
├── frontend/                # React 19 + TypeScript + Tailwind v4 macOS 工作台
├── packaging/               # Windows 多分辨率 .ico 图标生成、PyInstaller (.spec) 与 Inno Setup 安装脚本 (.iss)
├── scripts/
│   └── build_windows.ps1    # Windows 独立可执行程序与发布 Zip 一键构建脚本
├── .github/workflows/
│   └── release.yml          # GitHub Actions 自动构建与 Release 资产发布流水线
├── tests/                   # 端到端解析、多 Agent 编排、UI 产物、打包自检与文档门禁测试
├── docs/
│   └── HANDOVER.md          # 工程交接手册、迭代 SOP、GitHub 提交流程与版本台账
├── AGENTS.md                # 每次迭代强制交接与 GitHub 同步守则
├── .env.example             # 可选环境变量模板
└── run.sh                   # macOS / Linux 一键构建与启动脚本
```

---

## 验证与测试

```bash
# 1. 前端类型检查与生产构建
(cd frontend && npm run build)

# 2. 后端与全链路自动化测试
.venv/bin/pytest -v
```

---

## 安全与涉密防护说明

本项目 `.gitignore` 已默认拦截所有 `*.docx`、`*.doc`、`*.pdf`、`*.xlsx`、`*检查报告.html` 标书与报告文件以及包含 API Key 与解析缓存的 `data/`、`.env` 目录。**严禁使用 `git add -f` 强行提交真实招标文件、投标响应文件、导出报告或本地数据库。**

首次关联与同步至 GitHub 仓库请直接参阅 **[docs/HANDOVER.md § 七、GitHub 仓库首次绑定与日常同步指南](docs/HANDOVER.md#七github-仓库首次绑定与日常同步指南)**。
