import json
import math
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import requests

DATA_FILE = Path(__file__).parent / "stock_data.json"
BEIJING_TZ = timezone(timedelta(hours=8))

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Referer": "https://gu.qq.com/",
}


def sample_std(values: List[float]) -> float:
    """样本标准差 (ddof=1)，贴近国内看盘软件 BOLL(20, 2) 算法。"""
    n = len(values)
    if n < 2:
        return 0.0
    mean = sum(values) / n
    variance = sum((x - mean) ** 2 for x in values) / (n - 1)
    return math.sqrt(variance)


def calc_boll(closes: List[float], window: int = 20, k: float = 2.0) -> Optional[Dict[str, float]]:
    if len(closes) < window:
        return None
    recent = closes[-window:]
    mid = sum(recent) / window
    std = sample_std(recent)
    return {
        "up_price": mid + k * std,
        "mid_price": mid,
        "low_price": mid - k * std,
    }


def fetch_tencent_kline(symbol: str, period: str, count: int) -> List[Tuple[str, float]]:
    """
    通过腾讯财经接口拉取前复权 K 线。
    period: 'day' | 'week' | 'month'
    返回: [(date_str, close_price), ...]
    """
    url = f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={symbol},{period},,,{count},qfq"
    resp = requests.get(url, headers=HEADERS, timeout=15)
    resp.raise_for_status()
    payload = resp.json()
    node = payload.get("data", {}).get(symbol, {})
    if not isinstance(node, dict):
        return []

    # 个股前复权键名通常为 qfqday/qfqweek/qfqmonth，指数或无除权 ETF 为 day/week/month
    rows = node.get(f"qfq{period}") or node.get(period) or []
    result: List[Tuple[str, float]] = []
    for row in rows:
        if isinstance(row, list) and len(row) >= 3:
            try:
                result.append((str(row[0]), float(row[2])))
            except (ValueError, TypeError):
                continue
    return result


def resample_from_daily(daily_bars: List[Tuple[str, float]]) -> Tuple[List[float], List[float]]:
    """从日线 (date_str, close) 聚合出周线与月线收盘价序列。"""
    weekly_map: Dict[Tuple[int, int], float] = {}
    monthly_map: Dict[str, float] = {}

    for date_str, close in daily_bars:
        clean_date = date_str[:10]
        dt = datetime.strptime(clean_date, "%Y-%m-%d")
        iso = dt.isocalendar()
        weekly_map[(iso[0], iso[1])] = close
        monthly_map[clean_date[:7]] = close

    weekly_closes = [weekly_map[k] for k in sorted(weekly_map.keys())]
    monthly_closes = [monthly_map[k] for k in sorted(monthly_map.keys())]
    return weekly_closes, monthly_closes


def fetch_via_tencent(symbol: str) -> Optional[Dict]:
    day_bars = fetch_tencent_kline(symbol, "day", 320)
    week_bars = fetch_tencent_kline(symbol, "week", 60)
    month_bars = fetch_tencent_kline(symbol, "month", 40)

    if not day_bars:
        return None

    day_closes = [c for _, c in day_bars]
    week_closes = [c for _, c in week_bars]
    month_closes = [c for _, c in month_bars]

    return {
        "source": "tencent",
        "price": day_closes[-1],
        "day_closes": day_closes,
        "week_closes": week_closes,
        "month_closes": month_closes,
    }


def fetch_via_akshare(symbol: str, asset_type: str) -> Optional[Dict]:
    """兜底数据源：仅在腾讯接口异常时延迟导入 AKShare。"""
    try:
        import akshare as ak
    except ImportError:
        return None

    code6 = symbol[-6:]
    end_dt = datetime.now(BEIJING_TZ)
    start_dt = end_dt - timedelta(days=1100)  # 约 3 年数据，足够算 250 日线与 20 月线
    start_str = start_dt.strftime("%Y%m%d")
    end_str = end_dt.strftime("%Y%m%d")

    df = None
    if asset_type == "stock":
        df = ak.stock_zh_a_hist(
            symbol=code6, period="daily", start_date=start_str, end_date=end_str, adjust="qfq"
        )
    elif asset_type == "etf":
        df = ak.fund_etf_hist_em(
            symbol=code6, period="daily", start_date=start_str, end_date=end_str, adjust="qfq"
        )
    elif asset_type == "index":
        df = ak.index_zh_a_hist(
            symbol=code6, period="daily", start_date=start_str, end_date=end_str
        )

    if df is None or df.empty:
        return None

    date_col = "日期"
    close_col = "收盘"
    daily_bars = [
        (str(row[date_col]), float(row[close_col]))
        for _, row in df[[date_col, close_col]].dropna().iterrows()
    ]
    if not daily_bars:
        return None

    day_closes = [c for _, c in daily_bars]
    week_closes, month_closes = resample_from_daily(daily_bars)

    return {
        "source": "akshare",
        "price": day_closes[-1],
        "day_closes": day_closes,
        "week_closes": week_closes,
        "month_closes": month_closes,
    }


def fetch_market_data(symbol: str, asset_type: str) -> Optional[Dict]:
    for attempt in range(2):
        try:
            res = fetch_via_tencent(symbol)
            if res and len(res["day_closes"]) >= 20:
                return res
        except Exception as exc:
            print(f"[Tencent retry {attempt + 1}] {symbol} failed: {exc}")
        time.sleep(0.8)

    try:
        res = fetch_via_akshare(symbol, asset_type)
        if res and len(res["day_closes"]) >= 20:
            return res
    except Exception as exc:
        print(f"[AKShare fallback] {symbol} failed: {exc}")

    return None


def main() -> None:
    if not DATA_FILE.exists():
        raise FileNotFoundError(f"找不到数据文件: {DATA_FILE}")

    with DATA_FILE.open("r", encoding="utf-8") as f:
        data = json.load(f)

    stocks = data.get("stocks", [])
    updated_count = 0
    failed_names: List[str] = []
    used_sources = set()

    for stock in stocks:
        symbol = stock.get("symbol")
        asset_type = stock.get("asset_type", "stock")
        name = stock.get("name", symbol or "unknown")
        dec = int(stock.get("price_decimals", 2))

        if not symbol:
            print(f"[SKIP] {name} 缺少 symbol 字段")
            continue

        market = fetch_market_data(symbol, asset_type)
        if not market:
            failed_names.append(f"{name}({symbol})")
            print(f"[FAIL] {name}({symbol}) 全部数据源抓取失败，保留旧数据")
            continue

        used_sources.add(market["source"])
        new_price = round(market["price"], dec)
        stock["price"] = new_price
        stock["base_price"] = new_price

        day_closes = market["day_closes"]
        if len(day_closes) >= 250:
            stock["ma250"] = round(sum(day_closes[-250:]) / 250, dec)

        week_boll = calc_boll(market["week_closes"], window=20, k=2.0)
        if week_boll:
            stock["boll"] = {
                "up_price": round(week_boll["up_price"], dec),
                "mid_price": round(week_boll["mid_price"], dec),
                "low_price": round(week_boll["low_price"], dec),
            }

        month_closes = market["month_closes"]
        if len(month_closes) >= 20:
            stock["boll_month_mid"] = round(sum(month_closes[-20:]) / 20, dec)

        qty = stock.get("hold_qty", 0) or 0
        stock["market_val"] = round(qty * new_price, 2) if qty > 0 else 0

        updated_count += 1
        print(
            f"[OK] {name}({symbol}) 现价={new_price} MA250={stock.get('ma250')} "
            f"周中轨={stock.get('boll', {}).get('mid_price')} ({market['source']})"
        )
        time.sleep(0.35)

    if updated_count == 0:
        raise RuntimeError("所有标的均更新失败，终止写回以保护原数据。")

    # 现金驱动重算总资产：仅当存在 cash_balance 字段时自动联动
    total_mv = sum(
        (s.get("hold_qty", 0) or 0) * (s.get("base_price") or s.get("price") or 0)
        for s in stocks
    )
    if data.get("cash_balance") is not None:
        data["total_asset"] = round(float(data["cash_balance"]) + total_mv, 2)

    data["updated_at"] = datetime.now(BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S")
    data["data_source"] = "+".join(sorted(used_sources))

    with DATA_FILE.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

    print(f"\n完成：成功更新 {updated_count}/{len(stocks)} 只标的。")
    if failed_names:
        print("以下标的保留旧值：", ", ".join(failed_names))


if __name__ == "__main__":
    main()