# ETF 国家队资金监测系统

追踪中央汇金等国家队 ETF 持仓变化，实时监测资金流向信号

**数据来源**: Wind MCP (优先，自动探测) / akshare (备选) / 模拟数据 (兜底演示)

---

## 快速开始

### 1. 环境要求

- Python 3.10+
- 推荐使用虚拟环境

### 2. 安装依赖

```bash
pip install akshare pandas
```

或通过 pyproject.toml：

```bash
pip install -e .
```

### 3. 运行程序

```bash
# 默认运行（自动数据源降级 + 5日窗口 + 归档）
python etf_tracker.py

# 指定数据源与窗口
python etf_tracker.py --source akshare --days 10

# 演示模式（不访问网络，用于自检）
python etf_tracker.py --source mock --no-archive
```

### 4. 查看报告

报告自动生成在 `reports/` 目录下：
- `latest.md` - 最新报告
- `report_YYYYMMDD.md` - 按日归档报告
- `report_YYYYMMDD.json` - **机器可读产物**，供主量化系统直接消费，无需解析 Markdown
- `etf_tracker.log` - 结构化日志（`--quiet` 模式）

默认归档至 `reports/archive/YYYY-MM-DD/`，可通过 `--archive-dir` 或环境变量 `ETF_TRACKER_ARCHIVE_DIR` 重定向。

---

## CLI 参数

| 参数 | 默认值 | 说明 |
|------|--------|------|
| `--days` | 5 | 资金流监测窗口天数 |
| `--source` | auto | 数据源模式：`auto`（按优先级降级）/ `wind` / `akshare` / `mock`（强制演示） |
| `--top` | 15 | 报告展示的排名条数 |
| `--codes` | 全量 | 只监测指定标的，逗号分隔（如 `510300,159915`），未知代码直接报错退出 |
| `--workers` | 8 | 并发采集线程数，`1` 为串行 |
| `--output` | `reports/report_YYYYMMDD.md` | 报告输出路径 |
| `--no-latest` | 关闭 | 不更新 `latest.md` |
| `--no-json` | 关闭 | 不产出 `report.json`（机器可读产物） |
| `--quiet` | 关闭 | 静默模式：stdout 仅输出报告路径，诊断信息写入 `reports/etf_tracker.log` |
| `--log-level` | INFO | 日志级别：`DEBUG`/`INFO`/`WARNING`/`ERROR` |
| `--no-archive` | 关闭 | 不归档到每日报告目录 |
| `--archive-dir` | 环境变量 > `reports/archive` | 归档根目录 |

### 定时任务 / 主系统集成示例

```bash
# 只盯核心宽基，静默输出路径，不归档（stdout 可直接被上游脚本消费）
python etf_tracker.py --codes 510300,510500,159915 --quiet --no-archive

# 全部标的都采集失败时退出码为 1，便于定时任务告警
python etf_tracker.py --quiet || echo "ETF 数据采集失败" | mail -s alert ops@example.com
```

---

## 功能说明

| 功能 | 说明 |
|------|------|
| 实时行情 | 监控列表中ETF的最新价格和涨跌幅（由同一份 K 线推导，不额外请求） |
| 资金流向 | 分析最近N天净流入/流出情况（涨跌幅方向 × 成交额估算），含最长连续流入/流出天数 |
| 信号监测 | 按 2/10/50 亿阈值分级，标记潜在国家队加仓/减仓信号 |
| 规模排名 | 展示ETF成交额排名（国家队偏好大盘ETF）|
| 数据源健康度 | 按真实来源逐只计数，模拟数据占比 ≥50% 时报告内显著告警 |
| 机器可读产物 | `report.json`（schema_version 1.0）含信号、资金流、健康度与失败留痕 |
| 失败留痕 | 降级链异常不再静默，写入结构化日志与报告「采集失败留痕」章节 |

### 工程设计

- **单次采集**：每只标的只发起 1 次 K 线请求，行情快照复用同一份数据（请求量减半）
- **并发采集**：线程池批量拉取，`--workers` 可调（实测 24 只 3.6s → 0.45s，约 8 倍）
- **层次解耦**：数据源 / 分析计算 / 报告渲染三层分离，纯计算函数可离线单测
- **结构化日志**：`logging` 模块 + 级别控制，替代裸 `print`

---

## 监测的ETF列表

24 只主流标的，覆盖宽基核心 / 蓝筹核心 / 成长科技 / 小盘风格 / 防御红利 / 金融 / 医药 / 科技 / 新能源 / 避险资产（详见 `etf_tracker.py` CONFIG 区）。

核心标的：

| 代码 | 名称 | 市场 |
|------|------|------|
| 510300 | 沪深300ETF华泰柏瑞 | SH |
| 510500 | 中证500ETF南方 | SH |
| 510050 | 上证50ETF华夏 | SH |
| 159915 | 创业板ETF易方达 | SZ |
| 588000 | 科创50ETF华夏 | SH |

---

## 国家队信号阈值

| 信号类型 | 阈值 | 置信度 |
|----------|------|--------|
| 加仓信号 | 窗口净流入 > 10亿 | 中 |
| 加仓信号 | 窗口净流入 > 50亿 且趋势连续 | 高 |
| 减仓信号 | 窗口净流出 > 10亿 / 50亿 | 中 / 高 |
| 关注信号 | 窗口净流入(出) > 2亿 | 低 |

---

## 配置修改

编辑 `etf_tracker.py` 中的 `CONFIG` 区域：

```python
CONFIG = {
    "etf_list": [
        {"code": "510300", "name": "沪深300ETF", "market": "sh", "category": "宽基核心"},
        # 添加更多ETF...
    ],
    "state_keywords": ["中央汇金", "证金", "社保", "国家队"],
}
```

可修改内容：
- 添加/删除要追踪的ETF
- 修改信号阈值（默认10亿）
- 监测窗口天数通过 CLI `--days` 调整

---

## 数据源优先级

1. **Wind MCP** - 优先数据源，HTTP 直连 `mcp.wind.com.cn`（需 `WIND_API_KEY` 环境变量或 `~/.wind-aifinmarket/config`，前复权 qfq）
2. **akshare** - 备选数据源（新浪 ETF 历史行情，涨跌幅由相邻收盘价计算）
3. **模拟数据** - 兜底方案，所有数据源不可用时保证报告仍可生成（标记"模拟数据"来源）

---

## 开发

```bash
# lint + format
pip install ruff
ruff check .
ruff format --check .

# 单测
pip install -e .
pytest -v

# 离线端到端自检（不访问网络）
python etf_tracker.py --source mock --no-archive --quiet --output /tmp/report.md
```

ruff 规则配置见 `pyproject.toml`（BLE001/DTZ005/PLW1510/S110 为该工具的设计选择豁免）。
CI 包含 lint / test（Python 3.10 & 3.12）/ smoke 三个 job，smoke 会校验报告与 JSON 产物。

---

## 报告示例

```
# 📊 ETF 国家队资金监测报告
生成时间：2026-06-06 09:21:02
数据来源：Wind MCP

## 一、今日行情速览（按成交额排序）

| ETF名称 | 代码 | 最新价 | 涨跌幅 |
|---------|------|--------|--------|
| 沪深300ETF华泰柏瑞 | 510300 | 4.843 | -1.68% |
| 中证500ETF南方 | 510500 | 8.339 | -1.29% |

## 二、国家队信号检测

> 检测到 4 条潜在信号：
> - **加仓信号**：科创50ETF（588000），净流入 171.86亿，置信度：高
```

仅作为学习使用 不作为投资意见 望周知

---

*本报告由 ETF 国家队监测系统自动生成*
*数据来源于万得 Wind 金融数据服务 / akshare*
*数据仅供参考，不构成投资建议*
