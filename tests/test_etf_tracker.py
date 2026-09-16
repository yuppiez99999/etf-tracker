"""etf_tracker 单元测试 — 核心分析逻辑，不依赖网络"""

import json
import os
import sys
import threading
import time
from datetime import datetime

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import etf_tracker

# ==================== 测试数据构造 ====================


def make_kline(flows):
    """flows: [(change_pct, amount), ...] → mock kline rows"""
    rows = []
    base_price = 2.0
    for i, (change_pct, amount) in enumerate(flows):
        base_price = base_price * (1 + change_pct / 100)
        rows.append(
            {
                "date": f"2026-09-0{i + 1}",
                "close": round(base_price, 4),
                "change_pct": change_pct,
                "volume": int(amount / base_price),
                "amount": amount,
                "net_flow": amount * (1 if change_pct >= 0 else -1),
            }
        )
    return rows


@pytest.fixture
def patch_collect(monkeypatch):
    """替换 collect_etf_data，返回 {code: kline_rows} 映射驱动的假数据源"""

    def _patch(code_kline_map, source="测试源"):
        def fake_collect(code, market, days=5):
            rows = code_kline_map.get(code)
            if rows is None:
                return {"code": code, "error": "所有数据源不可用"}
            kline = rows[:days]
            return {
                "code": code,
                "kline": kline,
                "source": source,
                "info": etf_tracker._snapshot_from_kline(code, kline, source),
            }

        monkeypatch.setattr(etf_tracker, "collect_etf_data", fake_collect)
        return fake_collect

    return _patch


@pytest.fixture(autouse=True)
def clean_warnings():
    etf_tracker.reset_warnings()
    yield
    etf_tracker.reset_warnings()


# ==================== generate_mock_kline ====================


def test_generate_mock_kline_structure():
    kline = etf_tracker.generate_mock_kline("510300", days=5)
    assert len(kline) == 5
    for row in kline:
        assert set(row) == {"date", "close", "change_pct", "volume", "amount", "net_flow"}
        assert row["amount"] > 0
        assert row["net_flow"] == row["amount"] * (1 if row["change_pct"] >= 0 else -1)


# ==================== calculate_fund_flow_summary ====================


def test_flow_summary_sorting_and_math(patch_collect):
    inflow = make_kline([(1.0, 1e9)] * 5)  # 5日全流入 → 累计 +5亿
    outflow = make_kline([(-1.0, 1e9)] * 5)  # 5日全流出 → 累计 -5亿
    patch_collect({"510300": inflow, "510500": outflow})

    results = etf_tracker.calculate_fund_flow_summary(
        [
            {"code": "510300", "name": "沪深300", "market": "sh", "category": "宽基核心"},
            {"code": "510500", "name": "中证500", "market": "sh", "category": "宽基核心"},
        ],
        days=5,
    )

    assert len(results) == 2
    # 降序：流入在前
    assert results[0]["code"] == "510300"
    assert results[0]["total_net_flow_yi"] == pytest.approx(50.0)
    assert results[0]["trend"] == "连续流入"
    assert results[0]["positive_days"] == "5/5"
    # 流出方向恢复真实负值（回归：修复前恒为正）
    assert results[1]["total_net_flow_yi"] == pytest.approx(-50.0)
    assert results[1]["trend"] == "连续流出"


def test_flow_summary_trend_mixed(patch_collect):
    # 4正1负 → 以流入为主；4负1正 → 以流出为主；3正2负 → 中性
    mostly_in = make_kline([(1.0, 1e8)] * 4 + [(-1.0, 1e8)])
    mostly_out = make_kline([(-1.0, 1e8)] * 4 + [(1.0, 1e8)])
    neutral = make_kline([(1.0, 1e8)] * 3 + [(-1.0, 1e8)] * 2)
    patch_collect({"A": mostly_in, "B": mostly_out, "C": neutral})

    etfs = [{"code": c, "name": c, "market": "sh", "category": "t"} for c in "ABC"]
    results = {r["code"]: r["trend"] for r in etf_tracker.calculate_fund_flow_summary(etfs, days=5)}

    assert results["A"] == "以流入为主"
    assert results["B"] == "以流出为主"
    assert results["C"] == "中性"


def test_flow_summary_skips_error_codes(patch_collect):
    patch_collect({"510300": make_kline([(1.0, 1e9)] * 5)})
    results = etf_tracker.calculate_fund_flow_summary(
        [
            {"code": "510300", "name": "ok", "market": "sh", "category": "c"},
            {"code": "000000", "name": "bad", "market": "sh", "category": "c"},
        ],
        days=5,
    )
    assert [r["code"] for r in results] == ["510300"]


# ==================== detect_state_fund_signals ====================


@pytest.mark.parametrize(
    "flow_yi,trend,expected_type,expected_conf",
    [
        (64.0, "连续流入", "强加仓信号", "高"),
        (55.0, "中性", "大额加仓信号", "高"),
        (12.0, "以流入为主", "加仓信号", "中"),
        (3.0, "连续流入", "关注信号", "低"),
        (-64.0, "连续流出", "强减仓信号", "高"),
        (-12.0, "中性", "减仓信号", "中"),
        (-3.0, "连续流出", "关注信号(流出)", "低"),
    ],
)
def test_signal_thresholds(flow_yi, trend, expected_type, expected_conf):
    item = {
        "code": "X",
        "name": "X",
        "category": "c",
        "latest_price": 1.0,
        "change_pct": 0.0,
        "daily_amount_yi": 1.0,
        "total_net_flow_yi": flow_yi,
        "avg_net_flow_yi": flow_yi / 5,
        "positive_days": "5/5",
        "trend": trend,
        "source": "s",
        "daily_flows": [],
    }
    signals = etf_tracker.detect_state_fund_signals([item])
    assert len(signals) == 1
    assert signals[0]["signal_type"] == expected_type
    assert signals[0]["confidence"] == expected_conf


def test_signal_below_threshold_filtered():
    item = {
        "code": "X",
        "name": "X",
        "category": "c",
        "latest_price": 1.0,
        "change_pct": 0.0,
        "daily_amount_yi": 1.0,
        "total_net_flow_yi": 1.5,
        "avg_net_flow_yi": 0.3,
        "positive_days": "3/5",
        "trend": "中性",
        "source": "s",
        "daily_flows": [],
    }
    assert etf_tracker.detect_state_fund_signals([item]) == []


# ==================== visualize_flow_bars ====================


def test_visualize_flow_bars_positive_and_negative():
    data = [{"date": "2026-09-01", "flow_yi": 10.0}, {"date": "2026-09-02", "flow_yi": -5.0}]
    out = etf_tracker.visualize_flow_bars(data)
    assert "█" in out and "░" in out
    assert "[+10.00亿]" in out and "[-5.00亿]" in out


def test_visualize_flow_bars_empty():
    assert etf_tracker.visualize_flow_bars([]) == "无数据"


# ==================== archive_to_daily_reports ====================


def test_archive_to_daily_reports(tmp_path):
    archive_root = tmp_path / "archive"
    out = etf_tracker.archive_to_daily_reports("# 测试报告", archive_root=str(archive_root))
    today = datetime.now().strftime("%Y-%m-%d")
    expected = archive_root / today / f"ETF资金监测_{datetime.now().strftime('%Y%m%d')}.md"
    assert os.path.abspath(out) == os.path.abspath(str(expected))
    assert expected.read_text(encoding="utf-8") == "# 测试报告"


# ==================== parse_args ====================


def test_parse_args_defaults():
    args = etf_tracker.parse_args([])
    assert args.days == 5
    assert args.source == "auto"
    assert args.top == 15
    assert args.no_archive is False
    assert args.archive_dir is None


def test_parse_args_custom():
    args = etf_tracker.parse_args(
        ["--days", "10", "--source", "mock", "--top", "20", "--no-archive", "--archive-dir", "./x"]
    )
    assert args.days == 10
    assert args.source == "mock"
    assert args.top == 20
    assert args.no_archive is True
    assert args.archive_dir == "./x"


def test_parse_args_rejects_bad_source():
    with pytest.raises(SystemExit):
        etf_tracker.parse_args(["--source", "windx"])


# ==================== 数据源探测 ====================


def test_detect_wind_available_no_key(monkeypatch):
    monkeypatch.setattr(etf_tracker, "_get_wind_api_key", lambda: None)
    assert etf_tracker._detect_wind_available() is False


def test_detect_wind_available_with_key(monkeypatch):
    monkeypatch.setattr(etf_tracker, "_get_wind_api_key", lambda: "fake-key")
    assert etf_tracker._detect_wind_available() is True


def test_source_enabled_logic():
    etf_tracker.SOURCE_MODE = "auto"
    assert etf_tracker._source_enabled("mock") is True
    etf_tracker.SOURCE_MODE = "mock"
    assert etf_tracker._source_enabled("mock") is True
    assert etf_tracker._source_enabled("akshare") is False


# ==================== 结构化日志 / 失败留痕 ====================


def test_record_failure_and_cap():
    etf_tracker.reset_warnings()
    for i in range(etf_tracker.MAX_FETCH_WARNINGS + 10):
        etf_tracker.record_failure(f"code{i}", "采集", "Wind MCP", "boom")
    assert len(etf_tracker.FETCH_WARNINGS) == etf_tracker.MAX_FETCH_WARNINGS
    assert etf_tracker.FETCH_WARNINGS[-1]["code"].startswith("code")
    etf_tracker.reset_warnings()
    assert etf_tracker.FETCH_WARNINGS == []


def test_setup_logging_quiet_writes_file(tmp_path, monkeypatch):
    monkeypatch.setattr(etf_tracker, "REPORT_DIR", str(tmp_path))
    etf_tracker.setup_logging("DEBUG", quiet=True)
    etf_tracker.logger.info("日志落盘测试")
    for h in etf_tracker.logger.handlers:
        h.flush()
    log_file = tmp_path / "etf_tracker.log"
    assert log_file.exists()
    assert "日志落盘测试" in log_file.read_text(encoding="utf-8")
    # 恢复默认 handler，避免污染后续用例
    etf_tracker.setup_logging("INFO", quiet=False)
    etf_tracker.logger.handlers = [
        h
        for h in etf_tracker.logger.handlers
        if not isinstance(h, __import__("logging").FileHandler)
    ]


# ==================== 数据源降级链 / 采集层 ====================


def test_kline_to_rows_computes_change_and_netflow():
    raw = [
        {"date": "2026-09-01", "close": 10.0, "volume": 100, "amount": 1e9},
        {"date": "2026-09-02", "close": 11.0, "volume": 100, "amount": 1e9},
        {"date": "2026-09-03", "close": 10.45, "volume": 100, "amount": 1e9},
    ]
    rows = etf_tracker._kline_to_rows(raw, days=3)
    assert rows[0]["change_pct"] == 0.0
    assert rows[0]["net_flow"] == 1e9  # 首日无前收盘，按持平处理 → 视为流入
    assert rows[1]["change_pct"] == pytest.approx(10.0)
    assert rows[1]["net_flow"] == 1e9
    assert rows[2]["net_flow"] == -1e9  # 下跌 → 净流出
    assert etf_tracker._kline_to_rows(raw, days=2)[-1]["date"] == "2026-09-03"


def test_kline_to_rows_truncates_to_window():
    raw = [
        {"date": f"2026-09-0{i}", "close": 1.0 + i, "volume": 1, "amount": 1e8}
        for i in range(1, 10)
    ]
    assert len(etf_tracker._kline_to_rows(raw, days=5)) == 5


def test_collect_etf_data_falls_back_on_source_error(monkeypatch):
    calls = []

    def boom(code, market, days):
        calls.append("wind")
        raise RuntimeError("网络超时")

    def ok(code, market, days):
        calls.append("akshare")
        return etf_tracker.generate_mock_kline(code, days=days)

    monkeypatch.setattr(
        etf_tracker, "SOURCE_CHAIN", (("Wind MCP", "wind", boom), ("akshare", "akshare", ok))
    )
    monkeypatch.setattr(etf_tracker, "SOURCE_MODE", "auto")
    monkeypatch.setattr(etf_tracker, "AK_AVAILABLE", True)

    result = etf_tracker.collect_etf_data("510300", "sh", days=5)
    assert calls == ["wind", "akshare"]  # 降级顺序正确
    assert result["source"] == "akshare"
    assert len(result["kline"]) == 5
    assert result["info"]["latest_price"] == result["kline"][-1]["close"]
    # 失败已留痕，不再静默
    assert any(w["source"] == "Wind MCP" for w in etf_tracker.FETCH_WARNINGS)


def test_collect_etf_data_uses_mock_when_all_sources_down(monkeypatch):
    def none_source(code, market, days):
        return None

    monkeypatch.setattr(etf_tracker, "SOURCE_CHAIN", (("Wind MCP", "wind", none_source),))
    monkeypatch.setattr(etf_tracker, "SOURCE_MODE", "auto")
    result = etf_tracker.collect_etf_data("510300", "sh", days=5)
    assert result["source"] == etf_tracker.MOCK_SOURCE
    assert len(result["kline"]) == 5


def test_collect_etf_data_single_request_per_symbol(monkeypatch):
    """回归：同一标的只允许发起 1 次 K 线请求（修复前行情+K线各拉一次）"""
    counter = {"n": 0}

    def counting(code, market, days):
        counter["n"] += 1
        return etf_tracker.generate_mock_kline(code, days=days)

    monkeypatch.setattr(etf_tracker, "SOURCE_CHAIN", (("Wind MCP", "wind", counting),))
    monkeypatch.setattr(etf_tracker, "SOURCE_MODE", "auto")
    result = etf_tracker.collect_etf_data("510300", "sh", days=5)
    assert counter["n"] == 1
    # 行情快照与 K 线一致，无需二次请求
    assert result["info"]["amount"] == result["kline"][-1]["amount"]


# ==================== 并发采集 ====================


def test_collect_batch_concurrent_is_faster(monkeypatch):
    lock = threading.Lock()
    counter = {"n": 0}

    def slow(code, market, days):
        with lock:
            counter["n"] += 1
        time.sleep(0.05)
        return etf_tracker.generate_mock_kline(code, days=days)

    monkeypatch.setattr(etf_tracker, "SOURCE_CHAIN", (("Wind MCP", "wind", slow),))
    monkeypatch.setattr(etf_tracker, "SOURCE_MODE", "auto")
    etfs = [
        {"code": str(510300 + i), "name": f"e{i}", "market": "sh", "category": "t"}
        for i in range(8)
    ]

    t0 = time.perf_counter()
    serial = etf_tracker.collect_batch(etfs, days=5, workers=1)
    serial_time = time.perf_counter() - t0

    t0 = time.perf_counter()
    concurrent = etf_tracker.collect_batch(etfs, days=5, workers=8)
    concurrent_time = time.perf_counter() - t0

    assert set(serial) == set(concurrent) == {e["code"] for e in etfs}
    assert counter["n"] == 16  # 每只标的仅 1 次请求
    assert concurrent_time < serial_time


def test_collect_batch_survives_worker_exception(monkeypatch):
    def half_broken(code, market, days):
        if code == "B":
            raise RuntimeError("坏标的")
        return etf_tracker.generate_mock_kline(code, days=days)

    monkeypatch.setattr(etf_tracker, "SOURCE_CHAIN", (("Wind MCP", "wind", half_broken),))
    monkeypatch.setattr(etf_tracker, "SOURCE_MODE", "wind")
    etfs = [{"code": c, "name": c, "market": "sh", "category": "t"} for c in "ABC"]
    result = etf_tracker.collect_batch(etfs, days=5, workers=3)
    assert "error" in result["B"]
    assert "kline" in result["A"] and "kline" in result["C"]


# ==================== 数据源健康度 ====================


def test_source_health_counts_real_sources():
    collected = {
        "A": {"code": "A", "source": "Wind MCP", "kline": []},
        "B": {"code": "B", "source": "akshare", "kline": []},
        "C": {"code": "C", "source": "akshare", "kline": []},
        "D": {"code": "D", "error": "全部数据源不可用"},
    }
    health = etf_tracker.summarize_source_health(collected)
    assert health["by_source"] == {"Wind MCP": 1, "akshare": 2}
    assert health["total"] == 4
    assert health["failed"] == ["D"]
    assert health["mock_count"] == 0
    assert health["alarm"] is False
    assert health["degraded"] is True


def test_source_health_alarm_on_majority_mock():
    collected = {
        "A": {"code": "A", "source": etf_tracker.MOCK_SOURCE, "kline": []},
        "B": {"code": "B", "source": etf_tracker.MOCK_SOURCE, "kline": []},
        "C": {"code": "C", "source": "akshare", "kline": []},
    }
    health = etf_tracker.summarize_source_health(collected)
    assert health["mock_ratio"] == pytest.approx(0.667, abs=0.01)
    assert health["alarm"] is True


# ==================== 纯计算层：连续性 / 趋势分类 ====================


@pytest.mark.parametrize(
    "flows,expected_in,expected_out",
    [
        ([1, 1, 1, 1], 4, 0),
        ([-1, -1, -1], 0, 3),
        ([1, 1, -1, -1, -1], 2, 3),
        ([], 0, 0),
    ],
)
def test_consecutive_days(flows, expected_in, expected_out):
    kline = [{"net_flow": f} for f in flows]
    assert etf_tracker._consecutive_days(kline) == (expected_in, expected_out)


def test_summarize_fund_flow_pure_function():
    kline = make_kline([(1.0, 1e9)] * 3 + [(-1.0, 1e9)] * 2)
    etf = {"code": "510300", "name": "沪深300", "market": "sh", "category": "宽基核心"}
    result = etf_tracker.summarize_fund_flow(etf, kline, "测试源")
    assert result["total_net_flow_yi"] == pytest.approx(10.0)  # +30 -20 亿
    assert result["avg_net_flow_yi"] == pytest.approx(2.0)
    assert result["positive_days"] == "3/5"
    assert result["longest_inflow_days"] == 3
    assert result["longest_outflow_days"] == 2
    assert result["trend"] == "中性"  # 3 正 2 负，未达到「以流入为主」门槛
    assert result["daily_flows"][0]["flow_yi"] == pytest.approx(10.0)


def test_summarize_collected_skips_errors_and_sorts():
    etfs = [
        {"code": "A", "name": "A", "market": "sh", "category": "t"},
        {"code": "B", "name": "B", "market": "sh", "category": "t"},
        {"code": "C", "name": "C", "market": "sh", "category": "t"},
    ]
    collected = {
        "A": {"code": "A", "source": "s", "kline": make_kline([(1.0, 1e8)] * 5)},
        "B": {"code": "B", "error": "down"},
        "C": {"code": "C", "source": "s", "kline": make_kline([(1.0, 1e9)] * 5)},
    }
    results = etf_tracker.summarize_collected(etfs, collected)
    assert [r["code"] for r in results] == ["C", "A"]  # 降序且跳过失败标的


# ==================== CLI：批量与自动化 ====================


def test_parse_args_batch_options():
    args = etf_tracker.parse_args(
        [
            "--codes",
            "510300,159915",
            "--workers",
            "4",
            "--output",
            "/tmp/o.md",
            "--no-latest",
            "--no-json",
            "--quiet",
            "--log-level",
            "DEBUG",
        ]
    )
    assert args.codes == "510300,159915"
    assert args.workers == 4
    assert args.output == "/tmp/o.md"
    assert args.no_latest is True
    assert args.no_json is True
    assert args.quiet is True
    assert args.log_level == "DEBUG"


def test_parse_args_defaults_extended():
    args = etf_tracker.parse_args([])
    assert args.codes is None
    assert args.workers == etf_tracker.DEFAULT_WORKERS
    assert args.output is None
    assert args.no_latest is False
    assert args.no_json is False
    assert args.quiet is False
    assert args.log_level == "INFO"


def test_select_etfs_full_and_subset():
    assert len(etf_tracker.select_etfs(None)) == len(etf_tracker.CONFIG["etf_list"])
    subset = etf_tracker.select_etfs("510300, 159915")
    assert [e["code"] for e in subset] == ["510300", "159915"]


def test_select_etfs_rejects_unknown_code():
    with pytest.raises(SystemExit):
        etf_tracker.select_etfs("510300,999999")


def test_parse_args_rejects_bad_log_level():
    with pytest.raises(SystemExit):
        etf_tracker.parse_args(["--log-level", "TRACE"])


# ==================== 报告渲染 / JSON 产物 ====================


def _build_fixture_report(tmp_path, monkeypatch, days=5, mock=False):
    """构造离线报告：mock=True 时全部走模拟数据以触发告警"""
    monkeypatch.setattr(etf_tracker, "REPORT_DIR", str(tmp_path))
    monkeypatch.setattr(etf_tracker, "DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(etf_tracker, "AK_AVAILABLE", False)
    monkeypatch.setattr(etf_tracker, "WIND_MCP_AVAILABLE", True)
    monkeypatch.setattr(etf_tracker, "SOURCE_MODE", "wind" if not mock else "auto")

    # 注意：抓取函数契约是「返回原始 K 线行」，解析/行情快照由 collect_etf_data 完成
    if mock:

        def all_mock(code, market, days_=5):
            return etf_tracker.generate_mock_kline(code, days=days_)[:days_]

        monkeypatch.setattr(etf_tracker, "SOURCE_MODE", "auto")
        # 用 mock 来源名模拟「所有真实数据源不可用 → 降级为模拟数据」
        monkeypatch.setattr(
            etf_tracker,
            "SOURCE_CHAIN",
            ((etf_tracker.MOCK_SOURCE, "wind", all_mock),),
        )
    else:

        def ok(code, market, days_=5):
            return make_kline([(1.0, 1e9)] * days_)

        monkeypatch.setattr(etf_tracker, "SOURCE_CHAIN", (("Wind MCP", "wind", ok),))

    etfs = etf_tracker.CONFIG["etf_list"][:3]
    return etf_tracker.generate_report(
        window_days=days, top_n=10, etfs=etfs, workers=3, quiet=True, output=str(tmp_path / "r.md")
    )


def test_generate_report_writes_md_and_json(tmp_path, monkeypatch):
    result = _build_fixture_report(tmp_path, monkeypatch)
    assert os.path.isfile(result["report_file"])
    assert result["json_file"] and os.path.isfile(result["json_file"])
    assert "ETF 国家队资金监测报告" in result["content"]
    # latest.md 默认生成
    assert (tmp_path / "latest.md").is_file()


def test_report_json_schema_and_values(tmp_path, monkeypatch):
    _build_fixture_report(tmp_path, monkeypatch)
    data = json.loads((tmp_path / "r.json").read_text(encoding="utf-8"))
    assert data["schema_version"] == "1.0"
    assert data["etf_count"] == 3
    assert data["window_days"] == 5
    assert data["source_mode"] == "wind"
    assert data["data_source_health"]["by_source"] == {"Wind MCP": 3}
    assert set(data["summary"]) >= {"total_inflow_yi", "net_flow_yi", "signal_count"}
    assert len(data["fund_flow"]) == 3
    assert data["fund_flow"][0]["rank"] == 1
    assert "disclaimer" in data


def test_report_source_annotation_uses_real_sources(tmp_path, monkeypatch):
    """回归：数据来源按真实来源统计，不再笼统标注多个来源"""
    result = _build_fixture_report(tmp_path, monkeypatch)
    assert "Wind MCP 3只" in result["content"]
    assert "模拟数据" not in result["content"]


def test_report_warns_when_mock_dominant(tmp_path, monkeypatch):
    result = _build_fixture_report(tmp_path, monkeypatch, mock=True)
    assert "数据源健康度告警" in result["content"]
    assert result["health"]["alarm"] is True
    assert "模拟数据" in result["content"]


def test_report_includes_consecutive_days(tmp_path, monkeypatch):
    result = _build_fixture_report(tmp_path, monkeypatch)
    assert "最长连续流入" in result["content"]


def test_report_lists_fetch_warnings(tmp_path, monkeypatch):
    def boom(code, market, days_=5):
        if code == "510300":
            raise RuntimeError("模拟网络抖动")
        return make_kline([(1.0, 1e9)] * days_)

    monkeypatch.setattr(etf_tracker, "SOURCE_CHAIN", (("Wind MCP", "wind", boom),))
    monkeypatch.setattr(etf_tracker, "AK_AVAILABLE", False)
    monkeypatch.setattr(etf_tracker, "SOURCE_MODE", "wind")
    monkeypatch.setattr(etf_tracker, "REPORT_DIR", str(tmp_path))
    monkeypatch.setattr(etf_tracker, "DATA_DIR", str(tmp_path / "data"))
    result = etf_tracker.generate_report(
        window_days=5,
        top_n=10,
        etfs=etf_tracker.CONFIG["etf_list"][:2],
        quiet=True,
        output=str(tmp_path / "w.md"),
    )
    assert "采集失败留痕" in result["content"]
    assert "模拟网络抖动" in result["content"]


def test_generate_report_no_json_and_no_latest(tmp_path, monkeypatch):
    monkeypatch.setattr(etf_tracker, "REPORT_DIR", str(tmp_path))
    monkeypatch.setattr(etf_tracker, "DATA_DIR", str(tmp_path / "data"))

    def ok(code, market, days_=5):
        return make_kline([(1.0, 1e9)] * days_)

    monkeypatch.setattr(etf_tracker, "SOURCE_CHAIN", (("Wind MCP", "wind", ok),))
    result = etf_tracker.generate_report(
        window_days=5,
        top_n=5,
        etfs=etf_tracker.CONFIG["etf_list"][:2],
        quiet=True,
        write_json=False,
        write_latest=False,
        output=str(tmp_path / "n.md"),
    )
    assert result["json_file"] is None
    assert not (tmp_path / "latest.md").exists()


def test_run_tracker_end_to_end(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(etf_tracker, "REPORT_DIR", str(tmp_path))
    monkeypatch.setattr(etf_tracker, "DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(etf_tracker, "SOURCE_MODE", "mock")
    archive_root = tmp_path / "archive"

    args = etf_tracker.parse_args(
        [
            "--source",
            "mock",
            "--codes",
            "510300,510500",
            "--workers",
            "2",
            "--quiet",
            "--output",
            str(tmp_path / "e.md"),
            "--archive-dir",
            str(archive_root),
        ]
    )
    result = etf_tracker.run_tracker(args)
    # quiet 模式 stdout 仅输出报告路径（归档提示走日志），便于定时任务消费
    assert capsys.readouterr().out.strip().splitlines() == [result["report_file"]]
    assert os.path.isfile(result["archive_file"])
    assert result["health"]["by_source"] == {etf_tracker.MOCK_SOURCE: 2}


def test_main_returns_nonzero_when_all_fail(tmp_path, monkeypatch):
    monkeypatch.setattr(etf_tracker, "REPORT_DIR", str(tmp_path))
    monkeypatch.setattr(etf_tracker, "DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(etf_tracker, "SOURCE_CHAIN", ())
    monkeypatch.setattr(etf_tracker, "SOURCE_MODE", "wind")
    code = etf_tracker.main(
        ["--source", "wind", "--codes", "510300", "--quiet", "--output", str(tmp_path / "f.md")]
    )
    assert code == 1


def test_main_returns_zero_on_success(tmp_path, monkeypatch):
    monkeypatch.setattr(etf_tracker, "REPORT_DIR", str(tmp_path))
    monkeypatch.setattr(etf_tracker, "DATA_DIR", str(tmp_path / "data"))
    code = etf_tracker.main(
        [
            "--source",
            "mock",
            "--codes",
            "510300",
            "--quiet",
            "--no-archive",
            "--output",
            str(tmp_path / "s.md"),
        ]
    )
    assert code == 0
