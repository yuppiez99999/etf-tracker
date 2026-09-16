<!-- 版权署名 · 请勿删除 -->
<div align="center">

# 📊 ETF Tracker · 国家队资金监测系统

**追踪中央汇金等国家队 ETF 持仓变化，实时监测资金流向信号**

[![License](https://img.shields.io/badge/License-Non--Commercial-red.svg)](./LICENSE)
[![Attribution](https://img.shields.io/badge/Attribution-Required-blue.svg)](#-商业许可)
[![Python](https://img.shields.io/badge/Python-3.10%2B-3776ab.svg?logo=python&logoColor=white)](https://www.python.org/)
[![CI](https://img.shields.io/badge/CI-GitHub%20Actions-2088FF.svg?logo=githubactions&logoColor=white)](./.github/workflows/ci.yml)
[![Ruff](https://img.shields.io/badge/Code%20Style-ruff-261230.svg)](https://docs.astral.sh/ruff/)
[![Data](https://img.shields.io/badge/Data-Wind%20MCP%20%7C%20akshare-ff6f00.svg)](#-数据源优先级)
[![Tests](https://img.shields.io/badge/Tests-pytest-0A9EDC.svg?logo=pytest&logoColor=white)](./tests)
[![Author](https://img.shields.io/badge/Author-%E5%AE%89%E7%84%B6%20yuppiez328-brightgreen.svg)](https://cnb.cool/yuppiez328)

**作者：安然（yuppiez328）** · [项目仓库](https://cnb.cool/yuppiez328/etf-tracker)

</div>

---

> ## ⚖️ 许可速览 · 请务必阅读
>
> | | |
> |---|---|
> | ✅ **可以** | 个人学习、学术研究、教学演示、非商业技术验证 |
> | ❌ **不准商业** | 任何直接/间接盈利用途，含商业产品集成、付费服务、实盘交易、商业模型训练 |
> | ✍️ **必须署名** | 必须保留「ETF Tracker / 安然（yuppiez328）/ 项目地址」署名，禁止删除或篡改 |
>
> 完整条款见 [LICENSE](./LICENSE)。

---

## ✨ 特性一览

| 能力 | 说明 |
|------|------|
| 📈 实时行情 | 覆盖 24 只主流 ETF，输出最新价、涨跌幅与成交额 |
| 💰 资金流向 | 基于 K 线成交额 × 涨跌幅估算近 N 日净流入/流出 |
| 🔥 信号检测 | 净流入突破阈值时标记国家队潜在加仓/减仓信号，分高/中/低置信度 |
| 🏆 规模排名 | 以成交额排名反映资金关注度，定位国家队偏好的大盘 ETF |
| 🧱 数据源降级 | Wind MCP → akshare → 模拟数据，任一层失效报告仍可产出 |
| 📝 报告归档 | 自动生成 `latest.md` 并按日期归档，支持目录重定向 |
| 🎨 终端美化 | ANSI 彩色面板、进度步骤、信号高亮，控制台即仪表盘 |

---

## 🚀 快速开始

### 1 · 环境要求

- Python **3.10+**
- 推荐使用虚拟环境

### 2 · 安装依赖

```bash
pip install -r requirements.txt
```

或通过 `pyproject.toml` 安装：

```bash
pip install -e .
```

### 3 · 运行

```bash
# 默认：自动数据源降级 + 5 日窗口 + 自动归档
python etf_tracker.py

# 指定数据源与窗口
python etf_tracker.py --source akshare --days 10

# 只盯几只标的，并发 4 线程采集
python etf_tracker.py --codes 510300,588000,512880 --workers 4

# 演示模式：不访问网络，用于自检
python etf_tracker.py --source mock --no-archive

# 静默模式（CI / 定时任务，stdout 只输出报告路径）
python etf_tracker.py --quiet --output /var/reports/etf.md
```

### 4 · 查看报告

报告自动生成在 `reports/` 目录下：

```bash
cat reports/latest.md          # 最新报告
ls  reports/archive/           # 按日归档
```

- `latest.md` - 最新报告
- `report_YYYYMMDD.md` - 按日归档报告
- `report_YYYYMMDD.json` - **机器可读产物**，供主量化系统直接消费，无需解析 Markdown
- `etf_tracker.log` - 结构化日志（`--quiet` 模式）

默认归档至 `reports/archive/YYYY-MM-DD/`，可通过 `--archive-dir` 或环境变量 `ETF_TRACKER_ARCHIVE_DIR` 重定向。

---

## 🖥️ 终端界面预览

```
╭────────────────────────────────────────────────────────────╮
│  📊  ETF 国家队资金监测系统                                  │
│     监测标的 24 只 · 窗口 5 日 · 数据源 auto                 │
╰────────────────────────────────────────────────────────────╯
  ⏱  报告时间  2026-06-06 09:21:02
  🛰️  Wind MCP  可用      akshare  可用

  [1/4] 📊 获取实时行情 …… 完成
  [2/4] 💰 计算 5 日资金流向 …… 完成
  [3/4] 🔥 检测国家队信号 …… 4 条
  [4/4] 🏆 构建规模排名 …… 完成

  🔴 高置信度信号
  └─ 科创50ETF (588000)  净流入 +171.86 亿  趋势 持续流入

  💰 资金总览
  ├─ 📥 总净流入  +212.40 亿
  ├─ 📤 总净流出  -38.12 亿
  └─ 📊 净流向    +174.28 亿

  ✅ 报告生成完成  reports/report_20260606.md
```

---

## 🧭 CLI 参数

| 参数 | 默认值 | 说明 |
|------|--------|------|
| `--days` | `5` | 资金流监测窗口天数 |
| `--source` | `auto` | 数据源：`auto` 降级 / `wind` / `akshare` / `mock` |
| `--top` | `15` | 报告展示的排名条数 |
| `--codes` | 全部 | 只监测指定标的，逗号分隔（如 `510300,588000`），未知代码直接报错退出 |
| `--workers` | `8` | 并发采集线程数，`1` 为串行 |
| `--output` | `reports/report_YYYYMMDD.md` | 显式指定报告输出路径，父目录自动创建 |
| `--no-latest` | 关闭 | 不写入 `reports/latest.md` |
| `--no-json` | 关闭 | 不产出 `report.json`（机器可读产物） |
| `--quiet` | 关闭 | 静默模式：stdout 仅输出报告路径，诊断信息写入 `reports/etf_tracker.log` |
| `--no-archive` | 关闭 | 不归档到每日报告目录 |
| `--archive-dir` | 环境变量 `ETF_TRACKER_ARCHIVE_DIR` > `reports/archive` | 归档根目录 |
| `--log-level` | INFO | 日志级别：`DEBUG`/`INFO`/`WARNING`/`ERROR` |

### 定时任务 / 主系统集成示例

```bash
# 只盯核心宽基，静默输出路径，不归档（stdout 可直接被上游脚本消费）
python etf_tracker.py --codes 510300,510500,159915 --quiet --no-archive

# 全部标的都采集失败时退出码为 1，便于定时任务告警
python etf_tracker.py --quiet || echo "ETF 数据采集失败" | mail -s alert ops@example.com
```

---

## 🛰️ 数据源优先级

```text
1. Wind MCP   ✅ 首选  HTTP 直连 mcp.wind.com.cn（前复权 qfq）
              需配置 WIND_API_KEY 或 ~/.wind-aifinmarket/config
2. akshare    🟡 备选  新浪 ETF 历史行情，涨跌幅由相邻收盘价计算
3. 模拟数据   🧱 兜底  全链路不可用时生成，报告标注「模拟数据」
```

### 功能一览

| 功能 | 说明 |
|------|------|
| 实时行情 | 监控列表中ETF的最新价格和涨跌幅（由同一份 K 线推导，不额外请求） |
| 资金流向 | 分析最近N天净流入/流出情况（涨跌幅方向 × 成交额估算），含最长连续流入/流出天数 |
| 信号监测 | 按 2/10/50 亿阈值分级，标记潜在国家队加仓/减仓信号 |
| 规模排名 | 展示ETF成交额排名（国家队偏好大盘ETF）|
| 数据源健康度 | 按实际来源统计覆盖标的数与占比，模拟数据占比 ≥50% 时在报告内显著告警 |
| 机器可读产物 | `report.json`（schema_version 1.0）含信号、资金流、健康度与失败留痕 |
| 降级链留痕 | 数据源失败的标的与原因写入报告末尾，不再静默吞掉 |

### 工程设计

- **单次采集**：每只标的只发起 1 次 K 线请求，行情快照由同一份 K 线推导（旧版每只 ETF 请求 2 次，请求量减半）
- **并发采集**：线程池批量拉取，`--workers` 可调（实测 24 只 3.6s → 0.45s，约 8 倍）
- **层次解耦**：数据源 / 分析计算 / 报告渲染三层分离，纯计算函数可离线单测
- **结构化日志**：`logging` 模块 + 级别控制，替代裸 `print`

---

## 🎯 国家队信号阈值

| 信号 | 阈值 | 置信度 |
|------|------|--------|
| 加仓 | 窗口净流入 > 10 亿 | 🟡 中 |
| 加仓 | 窗口净流入 > 50 亿且趋势连续 | 🔴 高 |
| 减仓 | 窗口净流出 > 10 亿 | 🟡 中 |
| 减仓 | 窗口净流出 > 50 亿 | 🔴 高 |
| 关注 | 窗口净流入/出 > 2 亿 | 🟢 低 |

---

## 🗂️ 监测标的

24 只主流标的，覆盖 **宽基核心 / 蓝筹核心 / 成长科技 / 小盘风格 / 防御红利 / 金融 / 医药 / 科技 / 新能源 / 避险资产**
（完整清单见 `etf_tracker.py` 的 `CONFIG` 区）。

| 代码 | 名称 | 市场 |
|------|------|------|
| 510300 | 沪深300ETF华泰柏瑞 | SH |
| 510500 | 中证500ETF南方 | SH |
| 510050 | 上证50ETF华夏 | SH |
| 159915 | 创业板ETF易方达 | SZ |
| 588000 | 科创50ETF华夏 | SH |

---

## ⚙️ 配置修改

编辑 `etf_tracker.py` 中的 `CONFIG` 区域：

```python
CONFIG = {
    "etf_list": [
        {"code": "510300", "name": "沪深300ETF", "market": "sh", "category": "宽基核心"},
        # 继续添加 ETF ...
    ],
    "state_keywords": ["中央汇金", "证金", "社保", "国家队"],
}
```

可调整：增删监测标的、修改信号阈值（默认 10 亿）、调整窗口天数（CLI `--days`）。

---

## 🛠️ 开发

```bash
# lint + format
pip install ruff
ruff check .
ruff format --check .

# 单测（不依赖网络）
pip install -e . pytest
pytest -v

# 离线端到端自检（不访问网络，校验 md/json 产物与告警文案）
python etf_tracker.py --source mock --no-archive --quiet --output /tmp/report.md
```

ruff 规则配置见 `pyproject.toml`（`BLE001` / `DTZ005` / `PLW1510` / `S110` 为该工具的设计选择豁免）。
CI 覆盖三档：`lint`（ruff check + format）、`test`（3.10/3.12 双版本 pytest）、
`smoke`（mock 端到端跑通并断言报告关键章节与 JSON 产物）。

```text
etf_tracker.py          主程序：数据源探测 / 资金流估算 / 信号检测 / 报告与终端渲染
tests/                  pytest 单元测试，核心分析逻辑不依赖网络
run_for_quant_system.ps1  Windows 侧接入主量化系统的启动脚本
reports/                生成的报告（latest.md + 按日归档）
```

---

## ⚠️ 风险提示

1. **资金流为估算值** — 由 K 线成交额与涨跌幅反推，与 ETF 真实申赎数据存在差异。
2. **国家队动作属推断** — 大额资金流也可能来自机构、外资等其他主体。
3. **T+1 滞后** — 系统为盘后监测，不包含实时交易信号。
4. **仅供参考** — 本项目不构成任何投资建议，投资需谨慎。

---

## 📜 商业许可

本项目采用 **[ETF Tracker 非商业许可协议 v1.0](./LICENSE)**，核心两条：

### ❌ 不准商业

任何形式的商业使用均被禁止，包括但不限于：

- 集成进商业产品 / 商业服务；
- 用于投顾服务、代客理财、付费社群、付费课程；
- 用于量化实盘交易、基金/券商/私募生产环境；
- 提供付费行情监测、信号推送等 SaaS 服务；
- 用于训练商业 AI 模型。

> 需要商业授权请联系作者 `yuppiez328`，取得书面许可后方可使用。

### ✍️ 必须署名

使用、修改或分发时，必须完整、显著地保留以下信息：

```text
ETF Tracker · ETF 国家队资金监测系统
作者：安然（yuppiez328）
项目地址：https://cnb.cool/yuppiez328/etf-tracker
许可协议：ETFTracker Non-Commercial License v1.0
```

署名需出现在：源码文件头部、README 与公开文档显著位置、生成的报告页眉/页脚、衍生作品的版权或致谢处。
**禁止删除、隐藏、篡改署名，禁止将本项目包装为原创。**

---

<div align="center">

**仅用于学习研究 · 不作为投资意见 · 望周知**

Made with ❤️ by [安然 yuppiez328](https://cnb.cool/yuppiez328)

<sub>© 2026 安然（yuppiez328）· 保留所有权利 · Non-Commercial License · Attribution Required</sub>

</div>
