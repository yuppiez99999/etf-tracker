"""
ETF 国家队资金监测系统
追踪中央汇金等国家队 ETF 持仓变化

核心逻辑：
1. 覆盖20+主流宽基ETF实时行情
2. 通过K线成交额+涨跌幅估算资金净流入
3. 连续N日资金流趋势检测→国家队加仓/减仓信号
4. 自动构建ETF成交额TOP20排名

数据来源: Wind MCP Skill (优先) / akshare (备选) / 模拟数据 (兜底演示)

版权与许可 / Copyright & License
    作者 (Author)  : 安然 (yuppiez328)
    项目 (Project) : https://cnb.cool/yuppiez328/etf-tracker
    许可 (License) : ETFTracker Non-Commercial License v1.0
    限制           : 不准商业使用，必须保留署名（详见 LICENSE 文件）
    声明           : 数据为估算值，仅供参考，不构成投资建议

工程设计:
    1. 单标的只发起一次 K 线请求, 行情快照由同一份 K 线推导 (消除 2x 网络请求)
    2. 批量采集走线程池, --workers 可调, 整体耗时线性下降
    3. 网络层 / 计算层 / 渲染层分离, 计算层可离线单测
    4. 结构化日志 (logging), 异常不再静默; 失败原因汇总进报告
    5. --codes / --output / --quiet / --workers / --no-json 等 CLI 能力
"""

import argparse
import json
import logging
import os
import random
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    import io

    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")


# ==================== 结构化日志 ====================
LOG_LEVELS = ["DEBUG", "INFO", "WARNING", "ERROR"]

logger = logging.getLogger("etf_tracker")
logger.setLevel(logging.INFO)
logger.propagate = False
_log_handler = logging.StreamHandler(sys.stderr)
_log_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%H:%M:%S"))
logger.addHandler(_log_handler)

# 数据源降级失败留痕（上限 MAX_FETCH_WARNINGS 条，避免长期运行内存膨胀）
MAX_FETCH_WARNINGS = 200
FETCH_WARNINGS: list[dict] = []


def setup_logging(level: str = "INFO", quiet: bool = False) -> None:
    """配置日志级别。quiet 模式下诊断信息写入 reports/etf_tracker.log，不污染 stdout"""
    global QUIET_MODE
    QUIET_MODE = quiet
    logger.setLevel(getattr(logging, level.upper(), logging.INFO))
    if not quiet:
        return
    for h in list(logger.handlers):
        if isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler):
            logger.removeHandler(h)
    try:
        os.makedirs(REPORT_DIR, exist_ok=True)
        fh = logging.FileHandler(os.path.join(REPORT_DIR, "etf_tracker.log"), encoding="utf-8")
        fh.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")
        )
        logger.addHandler(fh)
    except OSError:  # 日志文件不可写时退回 stderr，不影响主流程
        pass


def record_failure(code: str, stage: str, source: str, error: object) -> None:
    """记录一次数据源降级失败，供报告尾部汇总"""
    logger.warning("%s %s 采集失败 [%s]: %s", source, code, stage, error)
    FETCH_WARNINGS.append(
        {
            "code": code,
            "stage": stage,
            "source": source,
            "error": str(error)[:200],
            "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
    )
    del FETCH_WARNINGS[:-MAX_FETCH_WARNINGS]


def reset_warnings() -> None:
    """清空失败留痕（单测与重复运行使用）"""
    FETCH_WARNINGS.clear()


# ==================== 数据源探测 ====================
WIND_FUND_ENDPOINT = "https://mcp.wind.com.cn/vserver_fund_data/mcp/"
_WIND_API_KEY_CACHE: str | None = None


def _get_wind_api_key() -> str | None:
    """Wind MCP API key: 环境变量 > ~/.wind-aifinmarket/config"""
    global _WIND_API_KEY_CACHE
    if _WIND_API_KEY_CACHE is not None:
        return _WIND_API_KEY_CACHE
    env_key = os.environ.get("WIND_API_KEY")
    if env_key:
        _WIND_API_KEY_CACHE = env_key.strip()
        return _WIND_API_KEY_CACHE
    cfg = os.path.join(os.path.expanduser("~"), ".wind-aifinmarket", "config")
    try:
        if os.path.isfile(cfg):
            with open(cfg, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#"):
                        continue
                    if line.startswith("export "):
                        line = line[7:].strip()
                    if line.startswith("WIND_API_KEY="):
                        _WIND_API_KEY_CACHE = line.split("=", 1)[1].strip()
                        return _WIND_API_KEY_CACHE
    except Exception:
        pass
    _WIND_API_KEY_CACHE = None
    return None


def _detect_wind_available() -> bool:
    """Wind MCP 可用性 = API key 已配置（HTTP 直连模式）"""
    return _get_wind_api_key() is not None


def _detect_akshare() -> bool:
    try:
        import akshare  # noqa: F401

        return True
    except ImportError:
        return False


WIND_MCP_AVAILABLE = _detect_wind_available()
AK_AVAILABLE = _detect_akshare()

# 数据源模式: auto(按优先级降级) / wind(强制Wind MCP) / akshare(强制akshare) / mock(强制演示)
SOURCE_MODE = "auto"

# 模拟数据来源标记（报告中据此告警）
MOCK_SOURCE = "模拟数据"
# 安静模式：stdout 仅输出报告路径，所有诊断信息走日志
QUIET_MODE = False


def _source_enabled(source_name: str) -> bool:
    if SOURCE_MODE == "auto":
        return True
    return SOURCE_MODE == source_name


# 模拟数据模式（当所有数据源不可用或强制指定时使用）
def generate_mock_kline(code, days=5):
    """生成模拟K线数据"""
    price_map = {
        "510300": 3.85,
        "510310": 3.86,
        "159919": 3.84,
        "510500": 6.20,
        "510510": 6.18,
        "510050": 2.65,
        "510180": 6.85,
        "159915": 1.98,
        "159952": 1.97,
        "588000": 1.85,
        "588080": 1.84,
        "560010": 1.52,
        "512100": 1.53,
        "159647": 1.25,
        "515080": 1.45,
        "515180": 1.46,
        "512890": 1.38,
        "512880": 1.28,
        "512800": 1.15,
        "512170": 0.78,
        "512010": 0.82,
        "512760": 1.35,
        "515030": 1.42,
        "518880": 8.95,
    }
    base_price = price_map.get(code, 2.0)
    kline = []
    for i in range(days):
        date = (datetime.now() - timedelta(days=days - i - 1)).strftime("%Y-%m-%d")
        change_pct = random.uniform(-2, 3)
        base_price = base_price * (1 + change_pct / 100)
        amount = random.uniform(50000000, 500000000)  # 5000万 - 5亿
        kline.append(
            {
                "date": date,
                "close": round(base_price, 2),
                "change_pct": round(change_pct, 2),
                "volume": int(amount / base_price),
                "amount": amount,
                "net_flow": amount * (1 if change_pct >= 0 else -1),
            }
        )
    return kline


# ==================== 终端 UI 工具 ====================

APP_NAME = "ETF 国家队资金监测系统"
APP_AUTHOR = "安然 (yuppiez328)"
APP_PROJECT = "https://cnb.cool/yuppiez328/etf-tracker"
APP_LICENSE = "ETFTracker Non-Commercial License v1.0"

# 彩色输出开关：非 TTY（重定向到文件/CI 日志）或 NO_COLOR 时自动关闭
_USE_COLOR = sys.stdout.isatty() and not os.environ.get("NO_COLOR")


class C:
    """ANSI 颜色/样式常量，_USE_COLOR 为 False 时全部降级为空串"""

    RESET = "\033[0m" if _USE_COLOR else ""
    BOLD = "\033[1m" if _USE_COLOR else ""
    DIM = "\033[2m" if _USE_COLOR else ""
    RED = "\033[31m" if _USE_COLOR else ""
    GREEN = "\033[32m" if _USE_COLOR else ""
    YELLOW = "\033[33m" if _USE_COLOR else ""
    BLUE = "\033[34m" if _USE_COLOR else ""
    MAGENTA = "\033[35m" if _USE_COLOR else ""
    CYAN = "\033[36m" if _USE_COLOR else ""
    GREY = "\033[90m" if _USE_COLOR else ""


def _visual_width(text: str) -> int:
    """近似计算显示宽度：CJK 与全角字符按 2 列计"""
    width = 0
    for ch in text:
        width += (
            2
            if (
                "\u1100" <= ch <= "\u115f"
                or "\u2e80" <= ch <= "\ua4cf"
                or "\uac00" <= ch <= "\ud7a3"
                or "\uf900" <= ch <= "\ufaff"
                or "\ufe30" <= ch <= "\ufe6f"
                or "\uff00" <= ch <= "\uff60"
            )
            else 1
        )
    return width


def _pad(text: str, width: int) -> str:
    """按显示宽度右侧补空格"""
    return text + " " * max(0, width - _visual_width(text))


def ui_banner(title: str, subtitle: str = "", footer: str = "", width: int = 62) -> str:
    """绘制圆角面板横幅"""
    lines = ["╭" + "─" * (width - 2) + "╮"]
    lines.append("│ " + _pad(f"{C.BOLD}{title}{C.RESET}", width - 4) + " │")
    if subtitle:
        lines.append("│ " + _pad(f"{C.DIM}{subtitle}{C.RESET}", width - 4) + " │")
    lines.append("├" + "─" * (width - 2) + "┤")
    for row in footer.splitlines() if footer else []:
        lines.append("│ " + _pad(row, width - 4) + " │")
    lines.append("╰" + "─" * (width - 2) + "╯")
    return "\n".join(lines)


def ui_section(title: str, width: int = 62) -> str:
    """绘制分节标题：── 标题 ────"""
    head = f"── {title} "
    return f"{C.CYAN}{head}{'─' * max(0, width - _visual_width(head))}{C.RESET}"


def ui_step(index: int, total: int, text: str, status: str = "") -> str:
    """绘制进度步骤行（status 自带配色时不再叠加绿色）"""
    head = f"  {C.DIM}[{index}/{total}]{C.RESET} {text}"
    if not status:
        return head
    tone = "" if C.RESET and C.RESET in status else C.GREEN
    tail = "" if C.RESET and status.endswith(C.RESET) else C.RESET
    return f"{head} {tone}{status}{tail}"


def ui_kv(key: str, value: str, tone: str = C.CYAN) -> str:
    """绘制键值对行"""
    return f"  {C.DIM}│{C.RESET} {key}  {tone}{value}{C.RESET}"


def ui_rule(width: int = 62) -> str:
    return f"{C.GREY}{'─' * width}{C.RESET}"


def flow_tone(value: float) -> str:
    """资金流正负配色：正红负绿（A股习惯）"""
    return C.RED if value >= 0 else C.GREEN


# ==================== 配置区 ====================

CONFIG = {
    # 扩展至20+主流宽基ETF（覆盖视频中提及的核心标的）
    "etf_list": [
        # 宽基指数ETF - 核心配置
        {"code": "510300", "name": "沪深300ETF华泰柏瑞", "market": "sh", "category": "宽基核心"},
        {"code": "510310", "name": "沪深300ETF易方达", "market": "sh", "category": "宽基核心"},
        {"code": "159919", "name": "沪深300ETF嘉实", "market": "sz", "category": "宽基核心"},
        {"code": "510500", "name": "中证500ETF南方", "market": "sh", "category": "宽基核心"},
        {"code": "510510", "name": "中证500ETF广发", "market": "sh", "category": "宽基核心"},
        {"code": "510050", "name": "上证50ETF华夏", "market": "sh", "category": "蓝筹核心"},
        {"code": "510180", "name": "上证180ETF华安", "market": "sh", "category": "蓝筹核心"},
        {"code": "159915", "name": "创业板ETF易方达", "market": "sz", "category": "成长科技"},
        {"code": "159952", "name": "创业板ETF广发", "market": "sz", "category": "成长科技"},
        {"code": "588000", "name": "科创50ETF华夏", "market": "sh", "category": "成长科技"},
        {"code": "588080", "name": "科创50ETF易方达", "market": "sh", "category": "成长科技"},
        # 中证1000/国证2000 - 小盘风格
        {"code": "560010", "name": "中证1000ETF富国", "market": "sh", "category": "小盘风格"},
        {"code": "512100", "name": "中证1000ETF南方", "market": "sh", "category": "小盘风格"},
        {"code": "159647", "name": "国证2000ETF万家", "market": "sz", "category": "小盘风格"},
        # 红利/低波 - 防御型
        {"code": "515080", "name": "中证红利ETF易方达", "market": "sh", "category": "防御红利"},
        {"code": "515180", "name": "中证红利ETF富国", "market": "sh", "category": "防御红利"},
        {
            "code": "512890",
            "name": "红利低波100ETF华泰柏瑞",
            "market": "sh",
            "category": "防御红利",
        },
        # 行业主题ETF - 国家队关注
        {"code": "512880", "name": "证券ETF国泰", "market": "sh", "category": "金融主题"},
        {"code": "512800", "name": "银行ETF华宝", "market": "sh", "category": "金融主题"},
        {"code": "512170", "name": "医疗ETF华宝", "market": "sh", "category": "医药主题"},
        {"code": "512010", "name": "医药ETF易方达", "market": "sh", "category": "医药主题"},
        {"code": "512760", "name": "半导体ETF国泰", "market": "sh", "category": "科技主题"},
        {"code": "515030", "name": "新能源车ETF华夏", "market": "sh", "category": "新能源主题"},
        {"code": "518880", "name": "黄金ETF华安", "market": "sh", "category": "避险资产"},
    ],
    # 国家队关键词（用于报告标记）
    "state_keywords": ["中央汇金", "证金", "社保", "国家队", "中投"],
    # 信号阈值（窗口累计净流入，单位：元）
    "signal_threshold": {
        "high": 50_000_000_000,  # 50亿以上 - 高置信度（国家队级别资金）
        "medium": 10_000_000_000,  # 10亿以上 - 中等置信度
        "low": 2_000_000_000,  # 2亿以上 - 关注级别
    },
}

DATA_DIR = "./data"
REPORT_DIR = "./reports"
DEFAULT_WORKERS = 8

APP_NAME = "ETF 国家队资金监测系统"
APP_AUTHOR = "安然 (yuppiez328)"
APP_PROJECT = "https://cnb.cool/yuppiez328/etf-tracker"
APP_LICENSE = "ETFTracker Non-Commercial License v1.0"
# 归档根目录优先级: CLI参数 > 环境变量 ETF_TRACKER_ARCHIVE_DIR > reports/archive
ARCHIVE_ENV_VAR = "ETF_TRACKER_ARCHIVE_DIR"


def ensure_dirs():
    os.makedirs(DATA_DIR, exist_ok=True)


def _wind_http_fund(tool_name: str, params: dict) -> dict | None:
    """Wind MCP fund_data HTTP 直连 (urllib, 无新依赖)

    返回解析后的 SSE JSON dict, 或 None。
    """
    api_key = _get_wind_api_key()
    if not api_key:
        return None
    import json as _json
    import urllib.request

    payload = _json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": params},
        }
    ).encode("utf-8")
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    try:
        # 绕过系统代理 (国内 Wind 端点直连)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        req = urllib.request.Request(WIND_FUND_ENDPOINT, data=payload, headers=headers)
        resp = opener.open(req, timeout=60)
        text = resp.read().decode("utf-8", errors="replace")
    except Exception as e:
        print(f"  {C.YELLOW}Wind HTTP 调用失败:{C.RESET} {e}")
        return None

    if not text or not text.strip():
        return None
    # SSE 解析: 提取 "data: {json}" 行
    for line in reversed(text.strip().split("\n")):
        line = line.strip()
        if line.startswith("data: "):
            try:
                return _json.loads(line[6:])
            except Exception:
                return None
    try:
        return _json.loads(text)
    except Exception:
        return None


def _parse_fund_kline_rows(sse_data: dict) -> list[dict]:
    """解析 Wind MCP fund_data K线响应 → [{date, close, volume, amount}, ...]

    fund_data 字段: TIME / OPEN / MATCH(收盘) / HIGH / LOW / TURNOVER(成交额) / VOLUME(成交量)
    """
    if not isinstance(sse_data, dict):
        return []
    result = sse_data.get("result") or sse_data.get("data") or {}
    content = result.get("content") if isinstance(result, dict) else None
    if not content and isinstance(sse_data.get("result"), dict):
        content = sse_data["result"].get("content")
    if not content or not isinstance(content, list):
        return []
    text = content[0].get("text", "") if isinstance(content[0], dict) else str(content[0])
    try:
        import json as _json

        inner = _json.loads(text)
    except Exception:
        return []
    data = inner.get("data", inner)
    rows = data.get("rows", [])
    if not rows:
        return []
    # 字段索引映射
    columns = [c["name"].upper() for c in data.get("columns", [])]
    idx = {name: i for i, name in enumerate(columns)}
    parsed = []
    for row in rows:
        time_val = row[idx["TIME"]] if "TIME" in idx else ""
        date_str = str(time_val)[:10]  # 2026-09-01T... → 2026-09-01
        close = float(row[idx["MATCH"]]) if "MATCH" in idx and row[idx["MATCH"]] else 0
        volume = float(row[idx["VOLUME"]]) if "VOLUME" in idx and row[idx["VOLUME"]] else 0
        amount = float(row[idx["TURNOVER"]]) if "TURNOVER" in idx and row[idx["TURNOVER"]] else 0
        parsed.append({"date": date_str, "close": close, "volume": volume, "amount": amount})
    return parsed


def _fetch_wind_fund_kline(windcode: str, days: int) -> list[dict] | None:
    """通过 Wind MCP 获取 ETF K线 (前复权), 返回最近 days 个交易日"""
    import datetime as dt

    end_date = dt.datetime.now()
    start_date = end_date - dt.timedelta(days=int(days * 1.5) + 10)
    sse = _wind_http_fund(
        "get_fund_kline",
        {
            "windcode": windcode,
            "begin_date": start_date.strftime("%Y%m%d"),
            "end_date": end_date.strftime("%Y%m%d"),
            "price_type": 1,  # 前复权
        },
    )
    if not sse:
        return None
    rows = _parse_fund_kline_rows(sse)
    if not rows:
        return None
    return rows[-days:] if len(rows) > days else rows


# ==================== 数据获取层 ====================

SRC_WIND = "Wind MCP"
SRC_AK = "akshare"
SRC_MOCK = "模拟数据"


def _etf_name(code: str) -> str:
    """从 CONFIG 中查名称，找不到就退回代码本身"""
    return next((e["name"] for e in CONFIG["etf_list"] if e["code"] == code), code)


def _kline_to_rows(raw_rows: list[dict], days: int) -> list[dict]:
    """原始 K 线 (date/close/volume/amount) → 带涨跌幅与估算净流入的分析行

    涨跌幅用相邻收盘价计算（Wind 与 akshare 口径统一，避免数据源间语义漂移）。
    """
    rows = []
    for i, raw in enumerate(raw_rows):
        close = raw.get("close") or 0
        prev_close = raw_rows[i - 1].get("close") if i > 0 else close
        change_pct = (close / prev_close - 1) * 100 if prev_close else 0.0
        amount = raw.get("amount") or 0
        rows.append(
            {
                "date": raw.get("date", ""),
                "close": close,
                "change_pct": round(change_pct, 2),
                "volume": raw.get("volume") or 0,
                "amount": amount,
                # 资金流估算: 成交额 × 涨跌方向（粗粒度代理量，非真实申赎数据）
                "net_flow": amount * (1 if change_pct >= 0 else -1),
            }
        )
    return rows[-days:] if len(rows) > days else rows


def _snapshot_from_kline(code: str, kline: list[dict], source: str) -> dict:
    """由同一份 K 线推导行情快照，避免二次请求"""
    latest = kline[-1]
    return {
        "code": code,
        "name": _etf_name(code),
        "latest_price": latest["close"],
        "change_pct": latest["change_pct"],
        "volume": int(latest["volume"]) if latest["volume"] else None,
        "amount": latest["amount"],
        "source": source,
    }


def _fetch_wind_raw(code: str, market: str, days: int) -> list[dict] | None:
    """Wind MCP 原始 K 线（前复权），失败抛异常由调用方降级"""
    if not (_source_enabled("wind") and WIND_MCP_AVAILABLE):
        return None
    rows = _fetch_wind_fund_kline(f"{code}.{market.upper()}", days=days)
    return rows or None


def _fetch_akshare_raw(code: str, market: str, days: int) -> list[dict] | None:
    """akshare 原始 K 线（新浪 ETF 历史行情）"""
    if not (_source_enabled("akshare") and AK_AVAILABLE):
        return None
    import akshare as ak

    df = ak.fund_etf_hist_sina(symbol=f"{market}{code}")
    if df is None or len(df) == 0:
        return None
    recent = df.tail(days).reset_index(drop=True)
    return [
        {
            "date": str(row.get("date", "")),
            "close": float(row.get("close", 0) or 0),
            "volume": float(row.get("volume", 0) or 0),
            "amount": float(row.get("amount", row.get("volume", 0)) or 0),
        }
        for _, row in recent.iterrows()
    ]


# 数据源降级链: (名称, --source 模式键, 抓取函数)。新增数据源只需在此登记。
SOURCE_CHAIN = (
    ("Wind MCP", "wind", _fetch_wind_raw),
    ("akshare", "akshare", _fetch_akshare_raw),
)


def collect_etf_data(code: str, market: str, days: int = 5) -> dict:
    """单标的采集：只发一次 K 线请求，行情快照由同一份 K 线推导

    返回 {"code", "kline", "source", "info"}；全部数据源失败时返回 {"code", "error"}。
    """
    need = days + 1  # 多取 1 条用于计算首日涨跌幅
    for source_name, mode_key, fetcher in SOURCE_CHAIN:
        if not _source_enabled(mode_key):
            continue
        try:
            raw = fetcher(code, market, need)
            if not raw:
                continue
            kline = _kline_to_rows(raw, days)
            if not kline:
                continue
            return {
                "code": code,
                "kline": kline,
                "source": source_name,
                "info": _snapshot_from_kline(code, kline, source_name),
            }
        except Exception as e:  # 降级链不能中断，记录后换下一个源
            record_failure(code, "采集", source_name, e)

    # 兜底：模拟数据，保证报告一定能出
    if _source_enabled("mock"):
        kline = generate_mock_kline(code, days=days)
        return {
            "code": code,
            "kline": kline,
            "source": MOCK_SOURCE,
            "info": _snapshot_from_kline(code, kline, MOCK_SOURCE),
        }

    err = "所有数据源不可用"
    record_failure(code, "采集", "全部数据源", err)
    return {"code": code, "error": err}


def collect_batch(etf_list: list, days: int = 5, workers: int = 8) -> dict:
    """并发批量采集，返回 {code: collect_etf_data 结果}（保持输入顺序）"""
    t0 = time.perf_counter()
    results: dict[str, dict] = {}
    if workers <= 1 or len(etf_list) <= 1:
        for etf in etf_list:
            results[etf["code"]] = collect_etf_data(etf["code"], etf["market"], days)
    else:
        with ThreadPoolExecutor(max_workers=min(workers, len(etf_list))) as pool:
            futures = {
                pool.submit(collect_etf_data, etf["code"], etf["market"], days): etf["code"]
                for etf in etf_list
            }
            for fut, code in futures.items():
                try:
                    results[code] = fut.result()
                except Exception as e:  # 线程内异常兜底
                    record_failure(code, "并发采集", "worker", e)
                    results[code] = {"code": code, "error": str(e)}
    logger.info(
        "批量采集完成: %d 只 / %.2fs / workers=%d", len(results), time.perf_counter() - t0, workers
    )
    return results


def summarize_source_health(collected: dict) -> dict:
    """按真实来源统计标的数量，输出数据源健康度（含模拟数据占比告警）"""
    counter: dict[str, int] = {}
    failed = []
    for code, item in collected.items():
        if not item or "error" in item:
            failed.append(code)
            continue
        counter[item.get("source", "未知")] = counter.get(item.get("source", "未知"), 0) + 1
    total = len(collected) or 1
    mock_count = counter.get(MOCK_SOURCE, 0)
    return {
        "by_source": counter,
        "failed": sorted(failed),
        "total": len(collected),
        "mock_count": mock_count,
        "mock_ratio": round(mock_count / total, 3),
        "degraded": mock_count > 0 or bool(failed),
        "alarm": mock_count / total >= 0.5,
    }


def get_etf_scale_ranking(etf_info: dict) -> dict:
    """构建 ETF 成交额 TOP20 排名，复用已采集的行情快照，避免重复请求"""
    logger.debug("构建 ETF 成交额排名")
    scale_list = []
    for etf in CONFIG["etf_list"]:
        basic = etf_info.get(etf["code"], {})
        if "error" in basic or not basic:
            continue
        amount = basic.get("amount", 0) or 0  # 成交额作为活跃度代理
        scale_list.append(
            {
                "代码": etf["code"],
                "名称": basic.get("name", etf["name"]),
                "最新价": basic.get("latest_price", 0),
                "涨跌幅%": round(basic.get("change_pct", 0), 2),
                "成交额(亿)": round(amount / 1e8, 2) if amount else 0,
                "类别": etf.get("category", ""),
            }
        )
    scale_list.sort(key=lambda x: x.get("成交额(亿)", 0), reverse=True)
    return {
        "top_etf_by_scale": scale_list,
        "update_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "source": "已采集行情快照",
    }


# ==================== 分析层 ====================


def calculate_fund_flow_summary(etf_list: list, days: int = 5) -> list:
    """逐只并发采集并汇总（兼容旧调用方式，批量场景请用 summarize_collected）"""
    collected = collect_batch(etf_list, days=days)
    results = summarize_collected(etf_list, collected)
    results.sort(key=lambda x: x["total_net_flow_yi"], reverse=True)
    return results


def detect_state_fund_signals(flow_results: list) -> list:
    """
    检测国家队加仓/减仓信号
    逻辑：
    - 高置信度：窗口累计净流入 >= 50亿 且 连续流入/以流入为主
    - 中置信度：窗口累计净流入 >= 10亿
    - 低置信度（关注）：窗口累计净流入 >= 2亿
    - 反向减仓信号同理
    """
    signals = []
    for item in flow_results:
        total_flow_yi = item["total_net_flow_yi"]
        trend = item["trend"]

        # 加仓信号
        if total_flow_yi >= 50 and trend in ["连续流入", "以流入为主"]:
            confidence = "高"
            signal_type = "强加仓信号"
        elif total_flow_yi >= 50:
            confidence = "高"
            signal_type = "大额加仓信号"
        elif total_flow_yi >= 10:
            confidence = "中"
            signal_type = "加仓信号"
        elif total_flow_yi >= 2:
            confidence = "低"
            signal_type = "关注信号"
        # 减仓信号
        elif total_flow_yi <= -50:
            confidence = "高"
            signal_type = "强减仓信号"
        elif total_flow_yi <= -10:
            confidence = "中"
            signal_type = "减仓信号"
        elif total_flow_yi <= -2:
            confidence = "低"
            signal_type = "关注信号(流出)"
        else:
            continue

        signals.append(
            {
                **item,
                "signal_type": signal_type,
                "confidence": confidence,
            }
        )

    return signals


def visualize_flow_bars(flow_data: list, max_bars: int = 50) -> str:
    """
    ASCII可视化资金流柱状图
    正数用 █ 表示，负数用 ░ 表示
    """
    if not flow_data:
        return "无数据"

    # 归一化到 max_bars 个字符
    max_abs = max(abs(d["flow_yi"]) for d in flow_data) if flow_data else 1
    if max_abs == 0:
        return "无数据"

    visualization = []
    for d in flow_data:
        flow = d["flow_yi"]
        # 映射到字符长度
        length = int(abs(flow) / max_abs * max_bars)
        if length == 0 and abs(flow) > 0.01:
            length = 1
        if flow >= 0:
            bar = "█" * length + " " * (max_bars - length)
            marker = f" [+{flow:.2f}亿]"
        else:
            bar = "░" * length + " " * (max_bars - length)
            marker = f" [{flow:.2f}亿]"

        # 日期显示
        date_short = (
            d["date"][5:] if isinstance(d["date"], str) and len(d["date"]) > 5 else str(d["date"])
        )
        visualization.append(f"  {date_short} │ {bar} {marker}")

    return "\n".join(visualization)


# ==================== CLI ====================


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="ETF 国家队资金监测系统 - 追踪国家队 ETF 资金流向信号"
    )
    parser.add_argument("--days", type=int, default=5, help="资金流监测窗口天数（默认5）")
    parser.add_argument(
        "--source",
        choices=["auto", "wind", "akshare", "mock"],
        default="auto",
        help="数据源模式：auto按优先级降级 / 强制指定单一数据源",
    )
    parser.add_argument("--top", type=int, default=15, help="报告展示的排名条数（默认15）")
    parser.add_argument(
        "--codes",
        default=None,
        help="只监测指定标的，逗号分隔（如 510300,588000），默认全部",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=DEFAULT_WORKERS,
        help=f"并发采集线程数（默认{DEFAULT_WORKERS}，1 为串行）",
    )
    parser.add_argument(
        "--output",
        default=None,
        help=f"显式指定报告输出路径（默认 {REPORT_DIR}/report_YYYYMMDD.md）",
    )
    parser.add_argument("--no-latest", action="store_true", help="不写入 latest.md")
    parser.add_argument(
        "--no-json",
        action="store_true",
        help="不产出 report.json（机器可读产物，供主量化系统消费）",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="静默模式：stdout 仅输出报告路径，诊断信息写入日志文件",
    )
    parser.add_argument(
        "--log-level",
        choices=LOG_LEVELS,
        default="INFO",
        help="日志级别（默认INFO）",
    )
    parser.add_argument("--no-archive", action="store_true", help="不归档到每日报告目录")
    parser.add_argument(
        "--archive-dir",
        default=None,
        help=f"归档根目录（默认读取环境变量 {ARCHIVE_ENV_VAR}，再退回 reports/archive）",
    )
    return parser.parse_args(argv)


def _console_banner(window_days: int, top_n: int, etf_count: int, report_time: str) -> None:
    logger.info("=" * 56)
    logger.info("  %s", APP_NAME)
    logger.info("  监测标的 %d 只 | 监测窗口 %d 日 | 展示 TOP%d", etf_count, window_days, top_n)
    logger.info(
        "  数据源模式 %s | Wind MCP %s | akshare %s",
        SOURCE_MODE,
        "可用" if WIND_MCP_AVAILABLE else "不可用",
        "可用" if AK_AVAILABLE else "不可用",
    )
    logger.info("  报告时间 %s", report_time)
    logger.info("=" * 56)


def _consecutive_days(kline: list[dict]) -> tuple[int, int]:
    """(最长连续净流入天数, 最长连续净流出天数)，从窗口末端往前数"""
    longest_in = longest_out = 0
    cur_in = cur_out = 0
    for row in kline:
        if row["net_flow"] > 0:
            cur_in += 1
            cur_out = 0
        elif row["net_flow"] < 0:
            cur_out += 1
            cur_in = 0
        else:
            cur_in = cur_out = 0
        longest_in = max(longest_in, cur_in)
        longest_out = max(longest_out, cur_out)
    return longest_in, longest_out


def classify_trend(kline: list[dict]) -> str:
    """趋势分类：连续流入 / 连续流出 / 以流入为主 / 以流出为主 / 中性"""
    if not kline:
        return "中性"
    positive_days = sum(1 for k in kline if k["net_flow"] > 0)
    if all(k["net_flow"] > 0 for k in kline):
        return "连续流入"
    if all(k["net_flow"] < 0 for k in kline):
        return "连续流出"
    if positive_days >= len(kline) - 1:
        return "以流入为主"
    if len(kline) - positive_days >= len(kline) - 1:
        return "以流出为主"
    return "中性"


def summarize_fund_flow(etf: dict, kline: list[dict], source: str) -> dict:
    """纯计算：单只 ETF 的窗口资金流汇总（无网络依赖，便于单测）"""
    total_net_flow = sum(k["net_flow"] for k in kline)
    positive_days = sum(1 for k in kline if k["net_flow"] > 0)
    longest_in, longest_out = _consecutive_days(kline)
    latest = kline[-1]
    return {
        "code": etf["code"],
        "name": etf["name"],
        "category": etf.get("category", ""),
        "latest_price": round(latest["close"], 4),
        "change_pct": round(latest["change_pct"], 2),
        "daily_amount_yi": round((latest["amount"] or 0) / 1e8, 2),  # 亿元
        "total_net_flow_yi": round(total_net_flow / 1e8, 2),
        "avg_net_flow_yi": round(total_net_flow / len(kline) / 1e8, 2),
        "positive_days": f"{positive_days}/{len(kline)}",
        "longest_inflow_days": longest_in,
        "longest_outflow_days": longest_out,
        "trend": classify_trend(kline),
        "source": source,
        # 详细每日数据（用于可视化）
        "daily_flows": [
            {"date": k["date"], "flow_yi": round(k["net_flow"] / 1e8, 2)} for k in kline
        ],
    }


def summarize_collected(etf_list: list, collected: dict) -> list:
    """把批量采集结果汇总为资金流列表（按窗口累计净流入降序）"""
    results = []
    for etf in etf_list:
        item = collected.get(etf["code"])
        if not item or "error" in item or not item.get("kline"):
            continue
        results.append(summarize_fund_flow(etf, item["kline"], item.get("source", "未知")))
    results.sort(key=lambda x: x["total_net_flow_yi"], reverse=True)
    return results


def build_report_json(
    window_days: int,
    top_n: int,
    etfs: list,
    flow_results: list,
    signals: list,
    scale_ranking: dict,
    health: dict,
    report_time: str,
) -> dict:
    """机器可读产物：主量化系统直接消费，无需解析 Markdown"""
    total_inflow = sum(max(x["total_net_flow_yi"], 0) for x in flow_results)
    total_outflow = sum(abs(min(x["total_net_flow_yi"], 0)) for x in flow_results)
    net_flow = round(total_inflow - total_outflow, 2)
    return {
        "schema_version": "1.0",
        "generated_at": report_time,
        "window_days": window_days,
        "top_n": top_n,
        "etf_count": len(etfs),
        "source_mode": SOURCE_MODE,
        "data_source_health": health,
        "summary": {
            "total_inflow_yi": round(total_inflow, 2),
            "total_outflow_yi": round(total_outflow, 2),
            "net_flow_yi": net_flow,
            "direction": "inflow" if net_flow >= 0 else "outflow",
            "signal_count": len(signals),
            "high_confidence_count": sum(1 for s in signals if s["confidence"] == "高"),
        },
        "signals": [
            {
                "code": s["code"],
                "name": s["name"],
                "category": s["category"],
                "signal_type": s["signal_type"],
                "confidence": s["confidence"],
                "total_net_flow_yi": s["total_net_flow_yi"],
                "trend": s["trend"],
                "source": s["source"],
            }
            for s in signals
        ],
        "fund_flow": [
            {
                "rank": i,
                "code": x["code"],
                "name": x["name"],
                "category": x["category"],
                "latest_price": x["latest_price"],
                "change_pct": x["change_pct"],
                "daily_amount_yi": x["daily_amount_yi"],
                "total_net_flow_yi": x["total_net_flow_yi"],
                "avg_net_flow_yi": x["avg_net_flow_yi"],
                "positive_days": x["positive_days"],
                "longest_inflow_days": x["longest_inflow_days"],
                "longest_outflow_days": x["longest_outflow_days"],
                "trend": x["trend"],
                "source": x["source"],
            }
            for i, x in enumerate(flow_results, 1)
        ],
        "scale_ranking": (scale_ranking or {}).get("top_etf_by_scale", [])[:top_n],
        "warnings": FETCH_WARNINGS[-50:],
        "disclaimer": "资金流为量价估算值，非真实申赎数据，不构成投资建议",
    }


def render_report_markdown(
    window_days: int,
    top_n: int,
    etfs: list,
    flow_results: list,
    signals: list,
    scale_ranking: dict,
    health: dict,
    report_time: str,
) -> str:
    """渲染 Markdown 报告（纯函数，无副作用，便于快照测试）"""
    data_sources = health.get("by_source", {})
    source_text = (
        " / ".join(f"{name} {count}只" for name, count in sorted(data_sources.items()))
        if data_sources
        else "Wind MCP / akshare"
    )
    report = f"""# 📊 ETF 国家队资金监测报告

**生成时间**：{report_time}
**数据来源**：{source_text}
**监测标的**：{len(etfs)} 只主流宽基ETF | **监测窗口**：{window_days} 日

---
"""

    # ============ 数据源健康度（模拟数据告警前置，避免被误读为真实信号） ============
    if health.get("alarm") or health.get("degraded"):
        mock_n = health.get("mock_count", 0)
        total = health.get("total", 0)
        failed = health.get("failed", [])
        report += f"""
## ⛔ 数据源健康度告警

> **本报告数据可信度不足，请勿据此决策**
> - 模拟数据 **{mock_n}/{total}** 只（占比 {health.get("mock_ratio", 0):.0%}）
> - 采集失败标的：{", ".join(failed) if failed else "无"}
> - 原因：Wind MCP / akshare 均不可用，已降级为模拟数据

---
"""

    report += """
## 📈 一、今日行情速览（按成交额排序）

"""

    sorted_by_amount = sorted(
        [v for v in flow_results if "error" not in (v or {})],
        key=lambda x: x["daily_amount_yi"],
        reverse=True,
    )[:top_n]

    report += "| 排名 | ETF名称 | 代码 | 最新价 | 涨跌幅 | 成交额(亿) | 类别 |\n"
    report += "|------|---------|------|--------|--------|-----------|------|\n"
    for i, item in enumerate(sorted_by_amount, 1):
        change_str = (
            f"**+{item['change_pct']}%**" if item["change_pct"] >= 0 else f"*{item['change_pct']}%*"
        )
        report += (
            f"| {i} | {item['name']} | {item['code']} | {item['latest_price']} | "
            f"{change_str} | {item['daily_amount_yi']} | {item['category']} |\n"
        )

    report += f"""

## 🔥 二、国家队信号检测

> **信号判定规则**
> - 🔴 **高置信度**：{window_days}日净流入 ≥ 50亿 或 ≤ -50亿，且连续资金趋势一致
> - 🟡 **中置信度**：{window_days}日净流入 ≥ 10亿 或 ≤ -10亿
> - 🟢 **低置信度**：{window_days}日净流入 ≥ 2亿 或 ≤ -2亿（关注级别）

**检测到 {len(signals)} 条潜在信号**

"""

    groups = (
        ("高", "🔴 高置信度信号", True),
        ("中", "🟡 中置信度信号", True),
        ("低", "🟢 关注级信号", False),
    )
    if signals:
        for conf, title, with_type in groups:
            subset = [s for s in signals if s["confidence"] == conf]
            if not subset:
                continue
            report += f"\n### {title}\n"
            if with_type:
                report += "| ETF名称 | 代码 | 累计净流入(亿) | 资金趋势 | 信号 |\n"
                report += "|---------|------|-------------|---------|------|\n"
                for s in subset[:10]:
                    report += (
                        f"| {s['name']} | {s['code']} | {s['total_net_flow_yi']} | "
                        f"{s['trend']} | {s['signal_type']} |\n"
                    )
            else:
                report += "| ETF名称 | 代码 | 累计净流入(亿) | 资金趋势 |\n"
                report += "|---------|------|-------------|---------|\n"
                for s in subset[:10]:
                    report += (
                        f"| {s['name']} | {s['code']} | {s['total_net_flow_yi']} | {s['trend']} |\n"
                    )
    else:
        report += "> 📉 近期未检测到明显的国家队操作信号\n"

    total_inflow = sum(max(x["total_net_flow_yi"], 0) for x in flow_results)
    total_outflow = sum(abs(min(x["total_net_flow_yi"], 0)) for x in flow_results)
    net_flow = total_inflow - total_outflow

    report += f"""

## 💰 三、{window_days}日资金流向TOP10（国家队重点关注）

**整体资金流向汇总**
- 📥 总净流入：**{total_inflow:.2f} 亿元**
- 📤 总净流出：**{total_outflow:.2f} 亿元**
- 📊 净资金流向：**{"净流入" if net_flow >= 0 else "净流出"} {abs(net_flow):.2f} 亿元**

| 排名 | ETF名称 | 代码 | 类别 | 累计净流入(亿) | 日均净流入(亿) | 资金趋势 |
|------|---------|------|------|-------------|---------------|---------|
"""
    for i, item in enumerate(flow_results[:10], 1):
        report += (
            f"| {i} | {item['name']} | {item['code']} | {item['category']} | "
            f"{item['total_net_flow_yi']} | {item['avg_net_flow_yi']} | {item['trend']} |\n"
        )

    report += f"""

## 📊 四、重点标的资金流趋势图（近{window_days}日）

**图例**：`█` 净流入 | `░` 净流出

"""
    top5 = flow_results[:5]
    bottom3 = sorted(
        (x for x in flow_results if x["total_net_flow_yi"] < 0),
        key=lambda x: x["total_net_flow_yi"],
    )[:3]
    for item in top5 + bottom3:
        report += (
            f"\n### {item['name']} ({item['code']}) - {window_days}日净流入: "
            f"**{item['total_net_flow_yi']}亿**\n"
        )
        report += "```\n"
        report += visualize_flow_bars(item["daily_flows"])
        report += "\n```\n"
        report += (
            f"资金趋势：**{item['trend']}**"
            f"（最长连续流入 {item['longest_inflow_days']} 日 / "
            f"连续流出 {item['longest_outflow_days']} 日）\n"
        )

    report += f"""

## 🏆 五、ETF规模/成交额TOP{top_n}（国家队重点持仓参考）

> 注：以成交额排名间接反映资金关注度和ETF活跃度

"""
    scale_items = (scale_ranking or {}).get("top_etf_by_scale", [])[:top_n]
    if scale_items:
        report += "| 排名 | ETF名称 | 代码 | 类别 | 最新价 | 涨跌幅% | 成交额(亿) |\n"
        report += "|------|---------|------|------|--------|---------|-----------|\n"
        for i, etf in enumerate(scale_items, 1):
            report += (
                f"| {i} | {etf.get('名称', '-')} | {etf.get('代码', '-')} | {etf.get('类别', '-')} | "
                f"{etf.get('最新价', '-')} | {etf.get('涨跌幅%', '-')} | {etf.get('成交额(亿)', '-')} |\n"
            )
    else:
        report += "> 暂无可用数据\n"

    report += """

## ⚠️ 六、风险提示

1. **资金流为估算值**：本系统通过K线成交额与涨跌幅估算资金流向，与ETF实际申购赎回数据存在差异
2. **国家队动作的推断性**：大额资金流可能是国家队操作，也可能是机构、外资等其他主体
3. **滞后性**：本系统为T+1监测，不包含实时交易信号
4. **仅供参考**：本报告不构成投资建议，投资需谨慎

---

## 📋 七、全量监测标的明细

"""
    report += (
        "| 代码 | ETF名称 | 类别 | 最新价 | 涨跌幅% | 成交额(亿) | 累计净流入(亿) | "
        "正流天数 | 连续流入 | 资金趋势 |\n"
    )
    report += (
        "|------|---------|------|--------|---------|-----------|-------------|"
        "---------|---------|---------|\n"
    )
    for item in flow_results:
        report += (
            f"| {item['code']} | {item['name']} | {item['category']} | {item['latest_price']} | "
            f"{item['change_pct']}% | {item['daily_amount_yi']} | {item['total_net_flow_yi']} | "
            f"{item['positive_days']} | {item['longest_inflow_days']}日 | {item['trend']} |\n"
        )

    if FETCH_WARNINGS:
        report += """

---

## 🩺 八、采集失败留痕

| 时间 | 标的 | 阶段 | 数据源 | 原因 |
|------|------|------|--------|------|
"""
        for w in FETCH_WARNINGS[-20:]:
            report += (
                f"| {w['time']} | {w['code']} | {w['stage']} | {w['source']} | {w['error']} |\n"
            )

    total_fetched = health.get("total") or 1
    source_counter = data_sources
    mock_share = health.get("mock_ratio", 0)

    report += (
        """

---

## 🩺 八、数据源健康度

| 数据源 | 覆盖标的数 | 占比 |
|--------|-----------|------|
"""
        + "\n".join(
            f"| {k} | {v} | {v / total_fetched:.0%} |" for k, v in sorted(source_counter.items())
        )
        + "\n"
    )

    if mock_share >= 0.5:
        report += (
            f"\n> ⚠️ **模拟数据占比 {mock_share:.0%}**，本次结果不具备参考价值，"
            "请检查 `WIND_API_KEY` 或 akshare 网络连通性。\n"
        )

    if health.get("failed"):
        report += f"\n> 采集失败标的：{', '.join(health['failed'])}\n"

    if FETCH_WARNINGS:
        report += f"\n**降级链告警（最近 {len(FETCH_WARNINGS)} 条）**\n\n"
        report += "| 标的 | 数据源 | 原因 |\n|------|--------|------|\n"
        for w in FETCH_WARNINGS[:20]:
            report += f"| {w['code']} | {w['source']} | {w['error']} |\n"

    report += f"""

---

*本报告由 ETF 国家队监测系统自动生成*
*数据来源于 Wind MCP Skill / akshare，资金流为估算值，仅供参考*
*生成时间：{report_time}*
"""
    return report


def select_etfs(codes: str | None) -> list:
    """按 --codes 过滤标的；未知代码直接报错退出，避免静默漏采"""
    if not codes:
        return list(CONFIG["etf_list"])
    wanted = [c.strip() for c in codes.split(",") if c.strip()]
    index = {e["code"]: e for e in CONFIG["etf_list"]}
    unknown = [c for c in wanted if c not in index]
    if unknown:
        raise SystemExit(f"未知标的代码: {', '.join(unknown)}（请检查 CONFIG['etf_list']）")
    return [index[c] for c in wanted]


def _print_console_summary(
    window_days: int,
    flow_results: list,
    signals: list,
    report_file: str,
    json_file: str | None,
    health: dict,
) -> None:
    """终端摘要：沿用 master 的 ui_* 终端风格"""
    total_inflow = sum(max(x["total_net_flow_yi"], 0) for x in flow_results)
    total_outflow = sum(abs(min(x["total_net_flow_yi"], 0)) for x in flow_results)
    net_flow = total_inflow - total_outflow

    conf_tone = {"高": C.RED, "中": C.YELLOW, "低": C.GREEN}
    conf_mark = {"高": "🔴", "中": "🟡", "低": "🟢"}

    print()
    print(ui_section("🔥 国家队信号摘要"))
    if signals:
        for s in signals[:5]:
            tone = conf_tone.get(s["confidence"], C.RESET)
            mark = conf_mark.get(s["confidence"], "•")
            flow_text = f"净流入 {s['total_net_flow_yi']} 亿"
            print(
                f"  {mark} {tone}{s['confidence']}置信度{C.RESET}  {s['signal_type']}  "
                f"{C.BOLD}{s['name']}{C.RESET} {C.GREY}({s['code']}){C.RESET}"
            )
            print(
                f"     └─ {window_days} 日 {flow_tone(s['total_net_flow_yi'])}"
                f"{flow_text}{C.RESET}  ·  趋势 {s['trend']}"
            )
    else:
        print(f"  {C.GREEN}📉 未检测到明显的国家队操作信号{C.RESET}")

    print()
    print(ui_section("💰 资金总览"))
    print(ui_kv("📥  总净流入", f"+{total_inflow:.2f} 亿", C.RED))
    print(ui_kv("📤  总净流出", f"-{total_outflow:.2f} 亿", C.GREEN))
    print(
        ui_kv(
            "📊  净流向  ",
            f"{'净流入 +' if net_flow >= 0 else '净流出 -'}{abs(net_flow):.2f} 亿",
            flow_tone(net_flow) + C.BOLD,
        )
    )

    print()
    print(ui_section("📈 净流入 TOP5"))
    for rank, item in enumerate(flow_results[:5], 1):
        value = item["total_net_flow_yi"]
        print(
            f"  {C.DIM}{rank}.{C.RESET} {_pad(item['name'], 22)} {C.GREY}{item['code']}{C.RESET}  "
            f"{flow_tone(value)}{'+' if value >= 0 else ''}{value} 亿{C.RESET}  {C.DIM}{item['trend']}{C.RESET}"
        )

    outflow_top3 = sorted(
        (x for x in flow_results if x["total_net_flow_yi"] < 0),
        key=lambda x: x["total_net_flow_yi"],
    )[:3]
    if outflow_top3:
        print()
        print(ui_section("📉 净流出 TOP3"))
        for rank, item in enumerate(outflow_top3, 1):
            value = item["total_net_flow_yi"]
            print(
                f"  {C.DIM}{rank}.{C.RESET} {_pad(item['name'], 22)} {C.GREY}{item['code']}{C.RESET}  "
                f"{flow_tone(value)}{value} 亿{C.RESET}  {C.DIM}{item['trend']}{C.RESET}"
            )

    if health.get("alarm"):
        print()
        print(
            f"  {C.RED}⛔ 数据源告警: 模拟数据 {health['mock_count']}/{health['total']} 只"
            f"（占比 {health['mock_ratio']:.0%}），本报告不可用于决策{C.RESET}"
        )

    print()
    print(ui_section("📄 输出"))
    print(ui_kv("报告文件", report_file, C.CYAN))
    if json_file:
        print(ui_kv("JSON 产物", json_file, C.CYAN))
    print(ui_kv("降级链告警", f"{len(FETCH_WARNINGS)} 条", C.YELLOW))
    print()
    print(f"  {C.GREEN}{C.BOLD}✅ 报告生成完成{C.RESET}")
    print(f"  {C.GREY}© {APP_AUTHOR} · {APP_LICENSE} · 不准商业 · 必须署名{C.RESET}")
    print()


def generate_report(
    window_days: int = 5,
    top_n: int = 15,
    etfs: list | None = None,
    workers: int = DEFAULT_WORKERS,
    output: str | None = None,
    write_latest: bool = True,
    write_json: bool = True,
    quiet: bool = False,
) -> dict:
    """生成追踪报告

    返回 dict: {report_file, content, json_file, json_data, flow_results, signals, health}
    """
    global QUIET_MODE
    QUIET_MODE = quiet
    ensure_dirs()
    etfs = etfs if etfs is not None else CONFIG["etf_list"]
    report_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    report_date = datetime.now().strftime("%Y%m%d")
    report_file = output or os.path.join(REPORT_DIR, f"report_{report_date}.md")
    out_dir = os.path.dirname(os.path.abspath(report_file))
    os.makedirs(out_dir, exist_ok=True)

    if not quiet:
        _console_banner(window_days, top_n, len(etfs), report_time)

    # ============ 数据采集（单次请求 + 并发） ============
    t0 = time.perf_counter()
    collected = collect_batch(etfs, days=window_days, workers=workers)
    elapsed = time.perf_counter() - t0
    health = summarize_source_health(collected)
    etf_info = {code: item.get("info", {}) for code, item in collected.items()}
    logger.info(
        "采集耗时 %.2fs | 成功 %d/%d",
        elapsed,
        health["total"] - len(health["failed"]),
        health["total"],
    )

    # ============ 分析（纯计算，无网络） ============
    flow_results = summarize_collected(etfs, collected)
    signals = detect_state_fund_signals(flow_results)
    scale_ranking = get_etf_scale_ranking(etf_info)

    # ============ 渲染（纯函数） ============
    report = render_report_markdown(
        window_days, top_n, etfs, flow_results, signals, scale_ranking, health, report_time
    )
    json_data = build_report_json(
        window_days, top_n, etfs, flow_results, signals, scale_ranking, health, report_time
    )

    # ============ 落盘 ============
    with open(report_file, "w", encoding="utf-8") as f:
        f.write(report)
    logger.info("Markdown 报告已写入 %s", report_file)

    if write_latest:
        latest_file = os.path.join(os.path.dirname(os.path.abspath(report_file)), "latest.md")
        with open(latest_file, "w", encoding="utf-8") as f:
            f.write(report)

    json_file = None
    if write_json:
        json_file = os.path.splitext(report_file)[0] + ".json"
        with open(json_file, "w", encoding="utf-8") as f:
            json.dump(json_data, f, ensure_ascii=False, indent=2)
        logger.info("JSON 产物已写入 %s", json_file)

    if quiet:
        # 定时任务场景：stdout 只输出路径，便于管道消费
        print(report_file)
    else:
        _print_console_summary(window_days, flow_results, signals, report_file, json_file, health)

    return {
        "report_file": report_file,
        "content": report,
        "json_file": json_file,
        "json_data": json_data,
        "flow_results": flow_results,
        "signals": signals,
        "health": health,
        "elapsed": round(elapsed, 2),
    }


def archive_to_daily_reports(
    report_content: str, archive_root: str | None = None, quiet: bool = False
) -> str:
    """将报告归档至每日报告归档目录"""
    today = datetime.now().strftime("%Y-%m-%d")
    if archive_root is None:
        archive_root = os.environ.get(ARCHIVE_ENV_VAR, os.path.join(REPORT_DIR, "archive"))
    archive_dir = os.path.join(archive_root, today)
    os.makedirs(archive_dir, exist_ok=True)
    report_date = datetime.now().strftime("%Y%m%d")
    archive_file = os.path.join(archive_dir, f"ETF资金监测_{report_date}.md")
    with open(archive_file, "w", encoding="utf-8") as f:
        f.write(report_content)
    logger.info("报告已归档至 %s", archive_file)
    if not QUIET_MODE:
        print(f"  {C.DIM}│{C.RESET} 📁 已归档至  {C.CYAN}{archive_file}{C.RESET}")
    return archive_file


def run_tracker(args) -> dict:
    """运行追踪器：采集 → 分析 → 渲染 → 落盘 → 归档"""
    reset_warnings()
    etfs = select_etfs(args.codes)
    result = generate_report(
        window_days=args.days,
        top_n=args.top,
        etfs=etfs,
        workers=args.workers,
        output=args.output,
        write_latest=not args.no_latest,
        write_json=not args.no_json,
        quiet=args.quiet,
    )
    if not args.no_archive:
        result["archive_file"] = archive_to_daily_reports(
            result["content"], archive_root=args.archive_dir, quiet=args.quiet
        )
    return result


def main(argv=None):
    global SOURCE_MODE
    args = parse_args(argv)
    SOURCE_MODE = args.source
    setup_logging(args.log_level, quiet=args.quiet)
    result = run_tracker(args)
    # 全部标的都采集失败时返回非 0，便于定时任务感知
    return 1 if result["health"]["failed"] and not result["flow_results"] else 0


if __name__ == "__main__":
    sys.exit(main())
