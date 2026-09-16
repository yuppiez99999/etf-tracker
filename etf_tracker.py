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

v1.2 优化要点:
1. K线一次拉取, 行情与资金流共用 (消除 2x 网络请求)
2. 多标的并发采集 (ThreadPoolExecutor), 整体耗时线性下降
3. 数据源标注按实际来源统计, 降级链失败不再静默
4. --codes / --output / --quiet / --workers / --batch-size 等 CLI 能力
5. 资金流方向改为 涨跌幅×成交额 量价估算, 并输出连续流入/流出天数
"""

import argparse
import os
import random
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    import io

    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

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

# 采集期数据源降级链的失败原因留痕: [{"code":..., "source":..., "error":...}]
FETCH_WARNINGS: list[dict] = []


def _remember_failure(code: str, source: str, err: Exception | str) -> None:
    """记录降级链中的失败, 避免静默吞异常 (最多留 100 条)"""
    if len(FETCH_WARNINGS) < 100:
        FETCH_WARNINGS.append({"code": code, "source": source, "error": str(err)[:200]})


def _rows_to_kline(rows: list[dict], days: int) -> list[dict]:
    """原始K线行 → 带涨跌幅与资金流估算的标准结构

    资金流估算: 净流入 ≈ 成交额 × sign(涨跌幅)
    —— 上涨日成交额视为主动买入, 下跌日视为主动卖出, 与旧逻辑一致但归口到单一实现。
    """
    kline = []
    for i, row in enumerate(rows):
        close = row["close"]
        prev_close = rows[i - 1]["close"] if i > 0 else close
        change_pct = (close / prev_close - 1) * 100 if prev_close else 0.0
        amount = row["amount"]
        kline.append(
            {
                "date": row["date"],
                "close": close,
                "change_pct": round(change_pct, 2),
                "volume": row["volume"],
                "amount": amount,
                "net_flow": amount * (1 if change_pct >= 0 else -1),
            }
        )
    return kline[-days:] if len(kline) > days else kline


def get_etf_kline(code: str, market: str, days: int = 5) -> dict:
    """获取ETF K线数据 (Wind MCP → akshare → 模拟数据)

    返回 kline 长度 = days, 首日涨跌幅因缺前收而记 0。
    上层统一用本函数取数, 行情/资金流共用同一次请求。
    """
    # 多取一天用于计算窗口首日涨跌幅
    fetch_days = days + 1

    if _source_enabled("wind") and WIND_MCP_AVAILABLE:
        try:
            wind_code = f"{code}.{market.upper()}"
            rows = _fetch_wind_fund_kline(wind_code, days=fetch_days)
            if rows:
                return {"code": code, "kline": _rows_to_kline(rows, days), "source": SRC_WIND}
            _remember_failure(code, SRC_WIND, "无返回数据")
        except Exception as e:
            print(f"  {C.YELLOW}Wind MCP 获取 {code} K线失败:{C.RESET} {e}")
            _remember_failure(code, SRC_WIND, e)

    if _source_enabled("akshare") and AK_AVAILABLE:
        try:
            import akshare as ak

            df = ak.fund_etf_hist_sina(symbol=f"{market}{code}")
            if df is not None and len(df) >= 2:
                recent = df.tail(fetch_days).reset_index(drop=True)
                rows = [
                    {
                        "date": str(r.get("date", "")),
                        "close": float(r.get("close", 0)),
                        "volume": float(r.get("volume", 0)),
                        "amount": float(r.get("amount", r.get("volume", 0))),
                    }
                    for _, r in recent.iterrows()
                ]
                return {"code": code, "kline": _rows_to_kline(rows, days), "source": SRC_AK}
            _remember_failure(code, SRC_AK, "返回数据不足")
        except Exception as e:
            print(f"  {C.YELLOW}akshare 获取 {code} K线失败:{C.RESET} {e}")
            _remember_failure(code, SRC_AK, e)

    if _source_enabled("mock"):
        return {"code": code, "kline": generate_mock_kline(code, days=days), "source": SRC_MOCK}

    return {"code": code, "error": "所有数据源不可用", "kline": [], "source": "-"}


def get_etf_basic_info(code: str, market: str, kline: list[dict] | None = None) -> dict:
    """由K线末两行推导实时行情; 传入 kline 时复用, 不再二次请求"""
    name = next((e["name"] for e in CONFIG["etf_list"] if e["code"] == code), code)
    rows = kline
    if rows is None:
        result = get_etf_kline(code, market, days=2)
        rows = result.get("kline") or []
        source = result.get("source", "-")
    else:
        source = None

    if not rows:
        return {"code": code, "name": name, "error": "所有数据源不可用", "source": "-"}

    latest = rows[-1]
    prev_close = rows[-2]["close"] if len(rows) >= 2 else latest["close"]
    close = latest["close"]
    # 复用K线时涨跌幅已在K线中算好; 单取行情时按前收现算
    change_pct = (
        latest["change_pct"]
        if kline is not None
        else round((close / prev_close - 1) * 100 if prev_close else 0.0, 2)
    )
    return {
        "code": code,
        "name": name,
        "latest_price": close,
        "change_pct": round(change_pct, 2),
        "volume": int(latest["volume"]) if latest.get("volume") else None,
        "amount": latest["amount"],
        "source": source or "K线复用",
    }


def get_etf_scale_ranking(etf_info: dict) -> dict:
    """构建ETF成交额排名, 复用已采集的行情数据（etf_info），避免重复请求"""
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

    # 按成交额降序排列
    scale_list.sort(key=lambda x: x.get("成交额(亿)", 0), reverse=True)

    return {
        "top_etf_by_scale": scale_list,
        "update_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "source": "行情快照",
    }


# ==================== 分析层 ====================


def fetch_kline_batch(
    etf_list: list,
    days: int = 5,
    workers: int = 8,
    show_progress: bool = True,
) -> dict:
    """并发拉取多只ETF的K线, 返回 {code: {"code","kline","source"} 或 error}

    并发度受 workers 控制; 单标的失败降级由 get_etf_kline 内部完成。
    """
    codes = [e["code"] for e in etf_list]
    if not codes:
        return {}

    def _one(etf: dict) -> tuple[str, dict]:
        return etf["code"], get_etf_kline(etf["code"], etf["market"], days=days)

    total = len(codes)
    results: dict = {}
    if workers <= 1 or total == 1:
        for i, etf in enumerate(etf_list, 1):
            code, res = _one(etf)
            results[code] = res
            if show_progress:
                print(f"  [{i}/{total}] {code} ← {res.get('source', res.get('error', '-'))}")
        return results

    with ThreadPoolExecutor(max_workers=min(workers, total)) as pool:
        for i, (code, res) in enumerate(pool.map(_one, etf_list), 1):
            results[code] = res
            if show_progress:
                print(f"  [{i}/{total}] {code} ← {res.get('source', res.get('error', '-'))}")
    return results


def summarize_fund_flow(etf_list: list, kline_map: dict) -> list:
    """K线映射 → 每只ETF的窗口资金流汇总 (纯计算, 无网络)"""
    results = []
    for etf in etf_list:
        code = etf["code"]
        kline_result = kline_map.get(code) or {}
        kline = kline_result.get("kline") or []
        if not kline:
            continue

        total_net_flow = sum(k["net_flow"] for k in kline)
        latest = kline[-1]
        positive_days = sum(1 for k in kline if k["net_flow"] > 0)
        negative_days = len(kline) - positive_days

        # 最长连续流入/流出天数
        max_in = max_out = cur_in = cur_out = 0
        for k in kline:
            if k["net_flow"] > 0:
                cur_in, cur_out = cur_in + 1, 0
                max_in = max(max_in, cur_in)
            elif k["net_flow"] < 0:
                cur_out, cur_in = cur_out + 1, 0
                max_out = max(max_out, cur_out)
            else:
                cur_in = cur_out = 0

        # 趋势判定: 连续 > 主导 > 中性
        if max_in == len(kline):
            trend = "连续流入"
        elif max_out == len(kline):
            trend = "连续流出"
        elif positive_days == len(kline) - 1:
            trend = "以流入为主"
        elif negative_days == len(kline) - 1:
            trend = "以流出为主"
        else:
            trend = "中性"

        results.append(
            {
                "code": code,
                "name": etf["name"],
                "category": etf.get("category", ""),
                "latest_price": round(latest["close"], 4),
                "change_pct": round(latest["change_pct"], 2),
                "daily_amount_yi": round(latest["amount"] / 1e8, 2),
                "total_net_flow_yi": round(total_net_flow / 1e8, 2),
                "avg_net_flow_yi": round(total_net_flow / len(kline) / 1e8, 2),
                "positive_days": f"{positive_days}/{len(kline)}",
                "streak_in": max_in,
                "streak_out": max_out,
                "trend": trend,
                "source": kline_result.get("source", "-"),
                "daily_flows": [
                    {"date": k["date"], "flow_yi": round(k["net_flow"] / 1e8, 2)} for k in kline
                ],
            }
        )

    results.sort(key=lambda x: x["total_net_flow_yi"], reverse=True)
    return results


def calculate_fund_flow_summary(etf_list: list, days: int = 5) -> list:
    """计算每只ETF的N日资金流汇总 (单次全量采集, 兼容旧调用方式)"""
    kline_map = fetch_kline_batch(etf_list, days=days, show_progress=False)
    return summarize_fund_flow(etf_list, kline_map)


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
        help="仅监测指定ETF代码，逗号分隔（如 510300,588000），默认全部",
    )
    parser.add_argument("--workers", type=int, default=8, help="并发采集线程数（默认8，1为串行）")
    parser.add_argument(
        "--output",
        default=None,
        help=f"显式指定报告输出路径（默认 {REPORT_DIR}/report_YYYYMMDD.md）",
    )
    parser.add_argument("--no-latest", action="store_true", help="不写入 latest.md")
    parser.add_argument("--quiet", action="store_true", help="静默模式，仅输出报告路径")
    parser.add_argument("--no-archive", action="store_true", help="不归档到每日报告目录")
    parser.add_argument(
        "--archive-dir",
        default=None,
        help=f"归档根目录（默认读取环境变量 {ARCHIVE_ENV_VAR}，再退回 reports/archive）",
    )
    return parser.parse_args(argv)


def select_etf_list(codes_arg: str | None) -> list:
    """按 --codes 过滤监测标的；未指定或全部未命中时回退全量并告警"""
    if not codes_arg:
        return list(CONFIG["etf_list"])
    wanted = [c.strip() for c in codes_arg.split(",") if c.strip()]
    selected = [e for e in CONFIG["etf_list"] if e["code"] in wanted]
    missing = [c for c in wanted if c not in {e["code"] for e in CONFIG["etf_list"]}]
    if missing:
        print(f"  ⚠️ 以下代码未在配置中，已忽略: {', '.join(missing)}")
    if not selected:
        print("  ⚠️ --codes 未命中任何配置标的，回退全量监测")
        return list(CONFIG["etf_list"])
    return selected


# ==================== 报告生成 ====================


def generate_report(
    window_days: int = 5,
    top_n: int = 15,
    etf_list: list | None = None,
    workers: int = 8,
    output: str | None = None,
    no_latest: bool = False,
    quiet: bool = False,
) -> tuple:
    """生成追踪报告，返回 (report_file, report_content)"""
    ensure_dirs()
    etf_list = etf_list if etf_list else list(CONFIG["etf_list"])

    report_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    report_date = datetime.now().strftime("%Y%m%d")
    report_file = output or os.path.join(REPORT_DIR, f"report_{report_date}.md")

    if not quiet:
        print()
        print(
            ui_banner(
                f"📊  {APP_NAME}",
                footer=(
                    f"{C.DIM}{C.MAGENTA}监测标的{C.RESET}  {len(etf_list)} 只    "
                    f"{C.MAGENTA}监测窗口{C.RESET}  {window_days} 日    "
                    f"{C.MAGENTA}数据源{C.RESET}  {SOURCE_MODE}\n"
                    f"{C.GREY}⏱  报告时间{C.RESET}  {report_time}\n"
                    f"{C.GREY}🛰️  Wind MCP{C.RESET}  "
                    f"{C.GREEN if WIND_MCP_AVAILABLE else C.YELLOW}"
                    f"{'可用' if WIND_MCP_AVAILABLE else '不可用'}{C.RESET}    "
                    f"{C.GREY}akshare{C.RESET}  "
                    f"{C.GREEN if AK_AVAILABLE else C.YELLOW}"
                    f"{'可用' if AK_AVAILABLE else '不可用'}{C.RESET}"
                ),
            )
        )

        # ============ 数据采集（单次K线拉取, 行情与资金流共用） ============
        total_steps = 4
        print(ui_step(1, total_steps, "📊 获取实时行情", "…"))

    kline_map = fetch_kline_batch(
        etf_list, days=window_days, workers=workers, show_progress=not quiet
    )

    # 由同一次K线结果推导行情, 消除重复网络请求
    etf_info = {
        etf["code"]: get_etf_basic_info(
            etf["code"], etf["market"], kline=(kline_map.get(etf["code"], {}).get("kline"))
        )
        for etf in etf_list
    }

    if not quiet:
        ok_count = sum(1 for v in etf_info.values() if "error" not in v)
        print(
            "\033[1A\r\033[2K"
            + ui_step(1, total_steps, "📊 获取实时行情", f"完成 {ok_count}/{len(etf_info)}")
        )

        print(ui_step(2, total_steps, f"💰 计算 {window_days} 日资金流向", "…"))

    flow_results = summarize_fund_flow(etf_list, kline_map)

    if not quiet:
        print(
            "\033[1A\r\033[2K"
            + ui_step(2, total_steps, f"💰 计算 {window_days} 日资金流向", "完成")
        )

        print(ui_step(3, total_steps, "🔥 检测国家队信号", "…"))

    # 采集耗尽且无可用行情时才真正回退到自带降级链取数
    if all("error" in v for v in etf_info.values()):
        etf_info = {etf["code"]: get_etf_basic_info(etf["code"], etf["market"]) for etf in etf_list}

    signals = detect_state_fund_signals(flow_results)
    scale_ranking = get_etf_scale_ranking(etf_info)

    if not quiet:
        print(
            "\033[1A\r\033[2K"
            + ui_step(
                3,
                total_steps,
                "🔥 检测国家队信号",
                f"{C.RED if signals else C.GREEN}{len(signals)} 条{C.RESET}",
            )
        )
        print(ui_step(4, total_steps, "🏆 构建规模排名", "…"))
        print("\033[1A\r\033[2K" + ui_step(4, total_steps, "🏆 构建规模排名", "完成"))
        print()

    # 数据源统计: 按来源计数, 模拟数据占比过高时在报告内显著告警
    source_counter: dict = {}
    for f in flow_results:
        source_counter[f["source"]] = source_counter.get(f["source"], 0) + 1
    total_fetched = sum(source_counter.values()) or 1
    mock_share = source_counter.get(SRC_MOCK, 0) / total_fetched
    source_summary = " | ".join(f"{k} {v}只" for k, v in sorted(source_counter.items()))
    if mock_share >= 0.5:
        source_summary += f" ⚠️ 模拟数据占比 {mock_share:.0%}，结果仅供自检/演示"

    if FETCH_WARNINGS and not quiet:
        print(f"  ⚠️ 降级链告警 {len(FETCH_WARNINGS)} 条（详见报告末尾）")

    # ============ 生成 Markdown 报告 ============
    report = f"""# 📊 ETF 国家队资金监测报告

> © 2026 安然（yuppiez328）· ETF Tracker · [项目地址](https://cnb.cool/yuppiez328/etf-tracker)
> 许可：ETFTracker Non-Commercial License v1.0（不准商业 · 必须署名）

**生成时间**：{report_time}
**数据来源**：{source_summary if source_summary else "Wind MCP / akshare"}
**监测标的**：{len(etf_list)} 只主流宽基ETF | **监测窗口**：{window_days} 日

---

## 📈 一、今日行情速览（按成交额排序）

"""

    # 今日行情表（按成交额排序）
    sorted_by_amount = sorted(
        [v for v in flow_results if "error" not in (etf_info.get(v["code"], {}))],
        key=lambda x: x["daily_amount_yi"],
        reverse=True,
    )[:top_n]

    report += "| 排名 | ETF名称 | 代码 | 最新价 | 涨跌幅 | 成交额(亿) | 类别 |\n"
    report += "|------|---------|------|--------|--------|-----------|------|\n"
    for i, item in enumerate(sorted_by_amount, 1):
        change_str = (
            f"**+{item['change_pct']}%**" if item["change_pct"] >= 0 else f"*{item['change_pct']}%*"
        )
        report += f"| {i} | {item['name']} | {item['code']} | {item['latest_price']} | {change_str} | {item['daily_amount_yi']} | {item['category']} |\n"

    report += f"""

## 🔥 二、国家队信号检测

> **信号判定规则**
> - 🔴 **高置信度**：{window_days}日净流入 ≥ 50亿 或 ≤ -50亿，且连续资金趋势一致
> - 🟡 **中置信度**：{window_days}日净流入 ≥ 10亿 或 ≤ -10亿
> - 🟢 **低置信度**：{window_days}日净流入 ≥ 2亿 或 ≤ -2亿（关注级别）

**检测到 {len(signals)} 条潜在信号**

"""

    if signals:
        # 按置信度分组
        high_conf = [s for s in signals if s["confidence"] == "高"]
        medium_conf = [s for s in signals if s["confidence"] == "中"]
        low_conf = [s for s in signals if s["confidence"] == "低"]

        if high_conf:
            report += "\n### 🔴 高置信度信号\n"
            report += "| ETF名称 | 代码 | 累计净流入(亿) | 资金趋势 | 信号 |\n"
            report += "|---------|------|-------------|---------|------|\n"
            for s in high_conf[:10]:
                report += f"| {s['name']} | {s['code']} | **{s['total_net_flow_yi']}** | {s['trend']} | {s['signal_type']} |\n"

        if medium_conf:
            report += "\n### 🟡 中置信度信号\n"
            report += "| ETF名称 | 代码 | 累计净流入(亿) | 资金趋势 | 信号 |\n"
            report += "|---------|------|-------------|---------|------|\n"
            for s in medium_conf[:10]:
                report += f"| {s['name']} | {s['code']} | {s['total_net_flow_yi']} | {s['trend']} | {s['signal_type']} |\n"

        if low_conf:
            report += "\n### 🟢 关注级信号\n"
            report += "| ETF名称 | 代码 | 累计净流入(亿) | 资金趋势 |\n"
            report += "|---------|------|-------------|---------|\n"
            for s in low_conf[:10]:
                report += (
                    f"| {s['name']} | {s['code']} | {s['total_net_flow_yi']} | {s['trend']} |\n"
                )
    else:
        report += "> 📉 近期未检测到明显的国家队操作信号\n"

    # ============ 资金流TOP10 ============
    report += f"""

## 💰 三、{window_days}日资金流向TOP10（国家队重点关注）

"""

    # 取净流入前10
    top10_inflow = flow_results[:10]

    # 整体流入流出统计
    total_inflow = sum(max(x["total_net_flow_yi"], 0) for x in flow_results)
    total_outflow = sum(abs(min(x["total_net_flow_yi"], 0)) for x in flow_results)
    net_flow = total_inflow - total_outflow

    report += f"""
**整体资金流向汇总**
- 📥 总净流入：**{total_inflow:.2f} 亿元**
- 📤 总净流出：**{total_outflow:.2f} 亿元**
- 📊 净资金流向：**{"净流入" if net_flow >= 0 else "净流出"} {abs(net_flow):.2f} 亿元**

"""

    report += "| 排名 | ETF名称 | 代码 | 类别 | 累计净流入(亿) | 日均净流入(亿) | 资金趋势 |\n"
    report += "|------|---------|------|------|-------------|---------------|---------|\n"
    for i, item in enumerate(top10_inflow, 1):
        report += f"| {i} | {item['name']} | {item['code']} | {item['category']} | {item['total_net_flow_yi']} | {item['avg_net_flow_yi']} | {item['trend']} |\n"

    # ============ 重点标的可视化 ============
    report += f"""

## 📊 四、重点标的资金流趋势图（近{window_days}日）

**图例**：`█` 净流入 | `░` 净流出

"""

    # 显示TOP5净流入和TOP3净流出的可视化（净流出按流出最大在前）
    top5 = flow_results[:5]
    bottom3 = sorted(
        (x for x in flow_results if x["total_net_flow_yi"] < 0),
        key=lambda x: x["total_net_flow_yi"],
    )[:3]
    to_visualize = top5 + bottom3

    for item in to_visualize:
        report += f"\n### {item['name']} ({item['code']}) - {window_days}日净流入: **{item['total_net_flow_yi']}亿**\n"
        report += "```\n"
        report += visualize_flow_bars(item["daily_flows"])
        report += "\n```\n"
        report += f"资金趋势：**{item['trend']}**\n"

    # ============ 规模排名TOP15 ============
    report += f"""

## 🏆 五、ETF规模/成交额TOP{top_n}（国家队重点持仓参考）

> 注：以成交额排名间接反映资金关注度和ETF活跃度

"""

    if scale_ranking and "top_etf_by_scale" in scale_ranking:
        report += "| 排名 | ETF名称 | 代码 | 类别 | 最新价 | 涨跌幅% | 成交额(亿) |\n"
        report += "|------|---------|------|------|--------|---------|-----------|\n"
        for i, etf in enumerate(scale_ranking["top_etf_by_scale"][:top_n], 1):
            report += f"| {i} | {etf.get('名称', '-')} | {etf.get('代码', '-')} | {etf.get('类别', '-')} | {etf.get('最新价', '-')} | {etf.get('涨跌幅%', '-')} | {etf.get('成交额(亿)', '-')} |\n"
    else:
        report += "> 暂无可用数据\n"

    # ============ 风险提示 ============
    report += """

## ⚠️ 六、风险提示

1. **资金流为估算值**：本系统通过K线成交额与涨跌幅估算资金流向，与ETF实际申购赎回数据存在差异
2. **国家队动作的推断性**：大额资金流可能是国家队操作，也可能是机构、外资等其他主体
3. **滞后性**：本系统为T+1监测，不包含实时交易信号
4. **仅供参考**：本报告不构成投资建议，投资需谨慎

---

## 📋 七、全量监测标的明细

"""

    report += "| 代码 | ETF名称 | 类别 | 最新价 | 涨跌幅% | 成交额(亿) | 累计净流入(亿) | 正流天数 | 资金趋势 |\n"
    report += "|------|---------|------|--------|---------|-----------|-------------|---------|---------|\n"
    for item in flow_results:
        report += f"| {item['code']} | {item['name']} | {item['category']} | {item['latest_price']} | {item['change_pct']}% | {item['daily_amount_yi']} | {item['total_net_flow_yi']} | {item['positive_days']} | {item['trend']} |\n"

    # ============ 数据源健康度 ============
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

    if FETCH_WARNINGS:
        report += f"\n**降级链告警（最近 {len(FETCH_WARNINGS)} 条）**\n\n"
        report += "| 标的 | 数据源 | 原因 |\n|------|--------|------|\n"
        for w in FETCH_WARNINGS[:20]:
            report += f"| {w['code']} | {w['source']} | {w['error']} |\n"

    report += f"""
---

> **© 2026 安然（yuppiez328）· ETF Tracker**
> 项目地址：https://cnb.cool/yuppiez328/etf-tracker
> 许可协议：ETFTracker Non-Commercial License v1.0 — **不准商业使用 · 必须保留署名**
>
> *本报告由 ETF 国家队监测系统自动生成*
> *数据来源于 Wind MCP Skill / akshare，资金流为估算值，仅供参考，不构成投资建议*
> *生成时间：{report_time}*
"""

    os.makedirs(os.path.dirname(os.path.abspath(report_file)), exist_ok=True)
    with open(report_file, "w", encoding="utf-8") as f:
        f.write(report)

    if not no_latest and report_file.startswith(REPORT_DIR):
        with open(os.path.join(REPORT_DIR, "latest.md"), "w", encoding="utf-8") as f:
            f.write(report)

    # ============ 控制台摘要输出 ============
    if quiet:
        # 静默模式: stdout 仅输出报告路径, 适配 CI / 定时任务
        print(report_file)
        return report_file, report

    conf_tone = {"高": C.RED, "中": C.YELLOW, "低": C.GREEN}
    conf_mark = {"高": "🔴", "中": "🟡", "低": "🟢"}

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

    print()
    print(ui_section("📄 输出"))
    print(ui_kv("报告文件", report_file, C.CYAN))
    print()
    print(f"  {C.GREEN}{C.BOLD}✅ 报告生成完成{C.RESET}")
    print(f"  {C.GREY}© {APP_AUTHOR} · {APP_LICENSE} · 不准商业 · 必须署名{C.RESET}")
    print()

    return report_file, report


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
    if not quiet:
        print(f"  {C.DIM}│{C.RESET} 📁 已归档至  {C.CYAN}{archive_file}{C.RESET}")
    return archive_file


def run_tracker(args) -> tuple:
    """运行追踪器"""
    FETCH_WARNINGS.clear()
    etf_list = select_etf_list(getattr(args, "codes", None))
    report_file, report_content = generate_report(
        window_days=args.days,
        top_n=args.top,
        etf_list=etf_list,
        workers=getattr(args, "workers", 8),
        output=getattr(args, "output", None),
        no_latest=getattr(args, "no_latest", False),
        quiet=getattr(args, "quiet", False),
    )
    if not args.no_archive:
        archive_to_daily_reports(
            report_content,
            archive_root=args.archive_dir,
            quiet=getattr(args, "quiet", False),
        )
    return report_file, report_content


def main(argv=None):
    global SOURCE_MODE
    args = parse_args(argv)
    SOURCE_MODE = args.source
    run_tracker(args)


if __name__ == "__main__":
    main()
