"""
scan.py
=======
每日扫描器：
  1. 读取 universe.txt 股票池
  2. yfinance 拉取日线数据
  3. 用 s1_signals.compute_signals 计算 B / S 买卖点 + IB/E 复盘标签（忠实复刻 S1 指标，会重绘）
  4. 与上一次运行的快照对比，检测「近期消失的 B/S 买卖点」及其消失节点
  5. 生成 dashboard.html（B / S 名单 + IB·E 痕迹区 / Warning 消失区，代码可点击弹 K 线图）

状态文件 state.json 会自动创建并逐日累积——Warning 区需要有历史快照才会有内容，
所以第一天运行不会有「消失」记录，之后每天逐步显现。
"""

from __future__ import annotations
import json
import os
import sys
import io
import datetime as dt

import yfinance as yf

from s1_signals import compute_signals

BASE = os.path.dirname(os.path.abspath(__file__))
UNIVERSE_FILE = os.path.join(BASE, "universe.txt")
STATE_FILE = os.path.join(BASE, "state.json")
OUTPUT_HTML = os.path.join(BASE, "dashboard.html")
EMAIL_HTML = os.path.join(BASE, "email_body.html")     # CI 发信用的精简正文
EMAIL_SUBJECT = os.path.join(BASE, "email_subject.txt")  # CI 读取作为邮件主题
VENDOR_DIR = os.path.join(BASE, "vendor")
VENDOR_JS = os.path.join(VENDOR_DIR, "lightweight-charts.js")
LWC_CDN = "https://unpkg.com/lightweight-charts@5.0.4/dist/lightweight-charts.standalone.production.js"
LIVE_URL = "https://marshallzsy-dev.github.io/buy-sell-scanner/"  # 线上 dashboard 地址

# 重绘率统计：按「信号距最新K线的天数」分桶
REPAINT_BUCKET_ORDER = ["0-1", "2-3", "4-5", "6-10", "11-20", ">20"]
BUCKET_LABELS = {
    "0-1": "0–1天(最新边缘)", "2-3": "2–3天", "4-5": "4–5天",
    "6-10": "6–10天", "11-20": "11–20天", ">20": ">20天(老信号)",
}

RECENT_DAYS = 3          # 「近三日」窗口（交易日）
DISAPPEAR_LOOKBACK = 15  # 只对最近 N 个交易日内的信号消失发 Warning
WARN_KEEP_DAYS = 7       # Warning 在页面上保留的天数（按检测日历日）
HISTORY_PERIOD = "2y"    # 拉取历史长度
CHART_BARS = 250         # 弹层图表保留的最近 K 线根数（约 1 年）

# 每只上榜股票的 B 信号历史画像（前向收益 / 回撤 / 消失率）
STATS_HOLD = 5           # 前向持有交易日数（“B 后 5 日”）
STATS_HOLD10 = 10        # 第二档前向持有天数（“B 后 10 日”均收益）
STATS_MIN_BARS = 60      # walk-forward 评估起点（与 analyze.py 口径一致）
STATS_WIN = 504          # 滚动重算窗口（约 2 年，与 HISTORY_PERIOD 一致）
STATS_MAX_TICKERS = 150  # 单次最多「新算」多少只画像（防 CI 超时）；已缓存的不占额度
PROFILE_TTL_DAYS = 10    # 画像缓存有效期（天）：超过则择机重算，画像是长期统计变化慢
PROFILE_VER = 3          # 画像结构版本：变更字段口径时+1，旧缓存自动失效重算


# ---------------------------------------------------------------------------
# lightweight-charts 库：首次运行下载到 vendor/，之后读取内联（离线自包含）
# ---------------------------------------------------------------------------
def load_lwc_lib():
    """返回 lightweight-charts standalone JS 源码字符串，供内联进 HTML。"""
    if not os.path.exists(VENDOR_JS):
        try:
            import urllib.request
            os.makedirs(VENDOR_DIR, exist_ok=True)
            print(f"首次运行，下载 lightweight-charts 库 ...", flush=True)
            urllib.request.urlretrieve(LWC_CDN, VENDOR_JS)
        except Exception as e:
            print(f"⚠ 下载图表库失败：{e}，图表将回退到 CDN 加载。", flush=True)
            return None
    try:
        with open(VENDOR_JS, "r", encoding="utf-8") as f:
            return f.read()
    except Exception:
        return None


# ---------------------------------------------------------------------------
# 时间：美东时区
# ---------------------------------------------------------------------------
def now_et():
    try:
        from zoneinfo import ZoneInfo
        return dt.datetime.now(ZoneInfo("America/New_York"))
    except Exception:
        # 退化：用 UTC-4（美东夏令时）近似，仅用于显示
        return dt.datetime.utcnow() - dt.timedelta(hours=4)


def _ci_output(key, value):
    """写 GitHub Actions 的 step output（本地没有 GITHUB_OUTPUT 环境变量，自动跳过）。"""
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"{key}={value}\n")


# ---------------------------------------------------------------------------
# 股票池
# ---------------------------------------------------------------------------
def load_universe():
    tickers = []
    with open(UNIVERSE_FILE, "r", encoding="utf-8") as f:
        for line in f:
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            tickers.append(s.upper())
    # 去重保序
    seen = set()
    out = []
    for t in tickers:
        if t not in seen:
            seen.add(t)
            out.append(t)
    return out


# ---------------------------------------------------------------------------
# 数据抓取
# ---------------------------------------------------------------------------
def _extract(data, t, single):
    try:
        sub = data if single else data[t]
        # yfinance 有时返回 MultiIndex 列（尤其单只回退时），展平成单级，
        # 否则 sub["Open"] 会是 DataFrame 而非 Series，下游 .tolist() 报错。
        if hasattr(sub.columns, "nlevels") and sub.columns.nlevels > 1:
            lvl0 = set(sub.columns.get_level_values(0))
            # 取含 OHLCV 的那一级作为列名
            if {"Open", "High", "Low", "Close"} <= lvl0:
                sub.columns = sub.columns.get_level_values(0)
            else:
                sub.columns = sub.columns.get_level_values(-1)
        sub = sub[["Open", "High", "Low", "Close", "Volume"]].dropna()
        if len(sub) >= 60:
            return sub
    except Exception:
        pass
    return None


def fetch_all(tickers):
    """返回 {ticker: DataFrame(OHLCV)}。批量抓取 + 失败重试 + 单只回退，抗限流。"""
    import time
    print(f"下载 {len(tickers)} 只股票日线数据 ...", flush=True)
    result = {}
    pending = list(tickers)

    # 批量尝试（含重试，应对偶发限流导致的整体空返回）
    for attempt in range(3):
        if not pending:
            break
        try:
            data = yf.download(pending, period=HISTORY_PERIOD, interval="1d",
                               auto_adjust=False, group_by="ticker",
                               threads=True, progress=False)
            single = len(pending) == 1
            got = 0
            for t in list(pending):
                sub = _extract(data, t, single)
                if sub is not None:
                    result[t] = sub
                    pending.remove(t)
                    got += 1
            print(f"  批量第 {attempt+1} 次：新增 {got}，剩余 {len(pending)}", flush=True)
            if got > 0 and not pending:
                break
        except Exception as e:
            print(f"  批量第 {attempt+1} 次异常：{e}", flush=True)
        if pending:
            time.sleep(8 * (attempt + 1))

    # 单只回退：对仍缺失的逐个重试
    for t in list(pending):
        for _ in range(2):
            try:
                d = yf.download(t, period=HISTORY_PERIOD, interval="1d",
                                auto_adjust=False, progress=False)
                sub = _extract(d, t, True)
                if sub is not None:
                    result[t] = sub
                    pending.remove(t)
                    break
            except Exception:
                pass
            time.sleep(2)

    return result


# ---------------------------------------------------------------------------
# 状态持久化
# ---------------------------------------------------------------------------
def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"last_run": None, "tickers": {}, "warnings": []}


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)


# ---------------------------------------------------------------------------
# 消失检测
# ---------------------------------------------------------------------------
def detect_disappearances(ticker, prev, cur, today_str):
    """比较上次(prev)与本次(cur)的 b/s 日期，返回新发现的消失记录列表。"""
    warnings = []
    if not prev:
        return warnings
    cur_dates = cur["dates"]
    if not cur_dates:
        return warnings
    cur_date_set = set(cur_dates)
    # 最近 DISAPPEAR_LOOKBACK 个交易日范围（只关注近期消失）
    recent_window = set(cur_dates[-DISAPPEAR_LOOKBACK:])

    for side, key in (("B", "b_dates"), ("S", "s_dates")):
        prev_dates = set(prev.get(key, []))
        cur_side = set(cur.get(key, []))
        for d in prev_dates:
            # 该 K 线仍在当前窗口内（没被数据窗口滚出去），但信号不见了
            if d in cur_date_set and d not in cur_side and d in recent_window:
                warnings.append({
                    "ticker": ticker,
                    "side": side,
                    "bar_date": d,          # 消失的买卖点所在 K 线日期（消失节点）
                    "detected_on": today_str,
                })
    return warnings


def repaint_age_bucket(age_days):
    if age_days <= 1: return "0-1"
    if age_days <= 3: return "2-3"
    if age_days <= 5: return "4-5"
    if age_days <= 10: return "6-10"
    if age_days <= 20: return "11-20"
    return ">20"


def _pdate(s):
    try:
        return dt.date.fromisoformat(s)
    except Exception:
        return None


def tally_repaint(prev_tickers, cur_tickers):
    """比较相邻两日快照：prev 里已出现的 B/S 点，在 cur 里是否还在（消失=重绘）。
    按信号距 prev 那天最新K线的天数分桶，返回 {bucket: [样本数, 消失数]}。
    只统计两天都成功抓到数据的股票，避免把"当天抓取失败"误判为消失。"""
    out = {}
    for t, pv in prev_tickers.items():
        cv = cur_tickers.get(t)
        if not cv:
            continue
        pdl = _pdate(pv.get("data_last"))
        cdl = _pdate(cv.get("data_last"))
        if not pdl:
            continue
        for side, key in (("B", "b_dates"), ("S", "s_dates")):
            cur_set = set(cv.get(key, []))
            for bd in pv.get(key, []):
                d = _pdate(bd)
                if not d:
                    continue
                age = (pdl - d).days
                if age < 0:
                    continue
                if cdl and d > cdl:   # 该K线已滚出当前数据窗口，不计
                    continue
                slot = out.setdefault(repaint_age_bucket(age), [0, 0])
                slot[0] += 1
                if bd not in cur_set:
                    slot[1] += 1
    return out


def merge_warnings(existing, new_ones, today):
    """合并去重，丢弃超过 WARN_KEEP_DAYS 天的旧告警。"""
    def key(w):
        return (w["ticker"], w["side"], w["bar_date"])

    kept = {}
    for w in existing + new_ones:
        try:
            det = dt.date.fromisoformat(w["detected_on"])
        except Exception:
            continue
        if (today - det).days > WARN_KEEP_DAYS:
            continue
        k = key(w)
        # 保留最早检测到的那条
        if k not in kept or w["detected_on"] < kept[k]["detected_on"]:
            kept[k] = w
    return list(kept.values())


# ---------------------------------------------------------------------------
# HTML 渲染
# ---------------------------------------------------------------------------
def tv_url(ticker):
    return f"https://www.tradingview.com/chart/?symbol={ticker}"


def days_ago_label(bar_date, ref_dates):
    """bar_date 在 ref_dates（交易日列表）中距最新的第几个交易日。"""
    try:
        idx = ref_dates.index(bar_date)
        n = len(ref_dates) - 1 - idx
        return "今日" if n == 0 else f"{n}日前"
    except ValueError:
        return bar_date


def build_chart_data(df, cur):
    """把一只股票的信号结果压成弹层图表所需的数据：
       最近 CHART_BARS 根 K 线 OHLC + 落在该窗口内的 B/S/IB/E 标记。
       IB/E 键用 .get 防御式读取——三个调用点里只有主循环保证传了
       include_ibe=True 的结果。
       返回 {'bars': [...], 'markers': [...]}。"""
    dates = cur["dates"]
    n = len(dates)
    start = max(0, n - CHART_BARS)

    opens = [float(x) for x in df["Open"].tolist()]
    highs = [float(x) for x in df["High"].tolist()]
    lows = [float(x) for x in df["Low"].tolist()]
    closes = cur["closes"]

    bars = []
    for i in range(start, n):
        bars.append({
            "time": dates[i],
            "open": round(opens[i], 2),
            "high": round(highs[i], 2),
            "low": round(lows[i], 2),
            "close": round(closes[i], 2),
        })

    window = set(dates[start:])
    markers = []
    for d in cur["b_dates"]:
        if d in window:
            markers.append({"time": d, "side": "B"})
    for d in cur["s_dates"]:
        if d in window:
            markers.append({"time": d, "side": "S"})
    for d in cur.get("ib_dates", []):
        if d in window:
            markers.append({"time": d, "side": "IB"})
    for d in cur.get("e_dates", []):
        if d in window:
            markers.append({"time": d, "side": "E"})
    markers.sort(key=lambda m: m["time"])
    return {"bars": bars, "markers": markers}


def b_symbol_stats(df, final_b_dates, hold=STATS_HOLD, hold10=STATS_HOLD10,
                   min_bars=STATS_MIN_BARS, win=STATS_WIN):
    """单只股票的 B 信号历史画像，walk-forward 逐根重算 realtime B 信号后计算：
      - fwd_avg  : realtime B「次日开盘入场→持有 hold 交易日→末日收盘平仓」的平均收益率(%)
      - fwd10_avg: 同上但持有 hold10(=10) 交易日的平均收益率(%)
      - dd_avg   : 上述持有期内「每日相对入场价回撤(仅计跌破入场价部分)」的平均值(%，≤0)
      - dis_rate : realtime 原生出现的 B 信号里，最终在定型(重绘后)信号中消失的比例(%)
    收益/回撤仅统计「熬过至少一天」的 B（bar i 出现、次日 i+1 重算仍在图上）；
    一日闪现(次日即消失)的 B 实盘抓不住，从收益/回撤剔除（但仍计入 dis_rate 消失率）。
    realtime 判定 / 入场出场口径与 analyze.py 的 forward_all 完全一致（剥掉重绘 lookahead）。
    只对上榜股票调用（成本 O(bars) 每根重算 × 有信号的股票），返回 dict 或 None（历史不足）。"""
    opens = [float(x) for x in df["Open"].tolist()]
    lows = [float(x) for x in df["Low"].tolist()]
    closes = [float(x) for x in df["Close"].tolist()]
    dates = [d.strftime("%Y-%m-%d") for d in df.index]
    n = len(closes)
    if n < min_bars + 2:
        return None

    final_set = set(final_b_dates)
    native = []          # [(bar_index, date_str)] realtime B 首次以最新K线当场出现的点
    seen = set()
    step_b = [None] * n  # 每根K线为最新时的 realtime B 集合，用于「次日是否仍在」的存活判定
    for i in range(min_bars - 1, n):
        lo = max(0, i + 1 - win)
        try:
            cur = compute_signals(df.iloc[lo:i + 1])
        except Exception:
            continue
        if not cur["dates"]:
            continue
        step_b[i] = set(cur["b_dates"])
        if cur["dates"][-1] in step_b[i]:             # 最新那根当场就是 B → 实时可见
            d = dates[i]
            if d not in seen:
                seen.add(d)
                native.append((i, d))
    if not native:
        return None

    # 收益/回撤只统计「熬过至少一天」的 B：bar i 出现、bar i+1 重算仍在图上。
    # 一日闪现（次日即消失）的 B 实盘根本抓不住，剔除以免拉低画像。
    fwd, fwd10, dd, flash = [], [], [], 0
    for i, d in native:
        if not (i + 1 < n and step_b[i + 1] is not None and d in step_b[i + 1]):
            flash += 1
            continue                                  # 一日闪现，剔除出收益/回撤
        eo = opens[i + 1] if i + 1 < n else 0.0
        if not eo:
            continue
        if i + hold < n:
            fwd.append((closes[i + hold] - eo) / eo * 100)
            # 持有 hold 日内「每日相对入场价的回撤」（仅计跌破入场价部分，≤0），再取均值——
            # 反映典型回撤水平，而非最坏单点。
            daily_dd = [min(0.0, (lw - eo) / eo) for lw in lows[i + 1:i + hold + 1]]
            dd.append(sum(daily_dd) / len(daily_dd) * 100)
        if i + hold10 < n:
            fwd10.append((closes[i + hold10] - eo) / eo * 100)   # 持有 10 交易日收益
    total = len(native)
    gone = sum(1 for _, d in native if d not in final_set)
    # 幽灵：原生出现过但最终(重绘后)已不在图上的 B 日期——供缩略图标灰
    ghosts = [d for _, d in native if d not in final_set]
    return {
        "fwd_avg": (sum(fwd) / len(fwd)) if fwd else None,
        "fwd_n": len(fwd),
        "ghosts": ghosts,
        # 剔除一日闪现后，B 持有 hold 日末收为正的比例（%）
        "win_rate": (sum(1 for x in fwd if x > 0) / len(fwd) * 100) if fwd else None,
        "fwd10_avg": (sum(fwd10) / len(fwd10)) if fwd10 else None,
        "fwd10_n": len(fwd10),
        "dd_avg": (sum(dd) / len(dd)) if dd else None,
        "dis_rate": (gone / total * 100) if total else None,
        "dis_gone": gone,
        "dis_total": total,
        "flash": flash,          # 一日闪现、已从收益/回撤剔除的 B 数
    }


def s_symbol_stats(df, final_s_dates, hold=STATS_HOLD,
                   min_bars=STATS_MIN_BARS, win=STATS_WIN):
    """单只股票的 S 卖点历史画像（把 S 当作见顶/回落信号），walk-forward 逐根重算：
      - dd_avg   : S 出现后「次日开盘为基准，持有 hold 交易日内每日相对基准的回撤
                   (仅计跌破基准部分，≤0)」的平均值(%)——S 后股价平均能回撤多深。
      - down_rate: S 出现后持有 hold 交易日、末日收盘 < 次日开盘的比例(%)——即「下跌概率/反向胜率」。
      - dis_rate : realtime 原生出现的 S 信号里，最终在定型(重绘后)信号中消失的比例(%)。
    回撤/下跌概率仅统计「熬过至少一天」的 S（bar i 出现、次日 i+1 重算仍在图上）；
    一日闪现(次日即消失)的 S 实盘抓不住，剔除（但仍计入 dis_rate 消失率）。口径与 B 画像镜像一致。"""
    opens = [float(x) for x in df["Open"].tolist()]
    lows = [float(x) for x in df["Low"].tolist()]
    closes = [float(x) for x in df["Close"].tolist()]
    dates = [d.strftime("%Y-%m-%d") for d in df.index]
    n = len(closes)
    if n < min_bars + 2:
        return None

    final_set = set(final_s_dates)
    native = []          # [(bar_index, date_str)] realtime S 首次以最新K线当场出现的点
    seen = set()
    step_s = [None] * n  # 每根K线为最新时的 realtime S 集合，用于「次日是否仍在」的存活判定
    for i in range(min_bars - 1, n):
        lo = max(0, i + 1 - win)
        try:
            cur = compute_signals(df.iloc[lo:i + 1])
        except Exception:
            continue
        if not cur["dates"]:
            continue
        step_s[i] = set(cur["s_dates"])
        if cur["dates"][-1] in step_s[i]:             # 最新那根当场就是 S → 实时可见
            d = dates[i]
            if d not in seen:
                seen.add(d)
                native.append((i, d))
    if not native:
        return None

    dd, down, flash = [], [], 0
    for i, d in native:
        if not (i + 1 < n and step_s[i + 1] is not None and d in step_s[i + 1]):
            flash += 1
            continue                                  # 一日闪现，剔除出回撤/下跌概率
        eo = opens[i + 1] if i + 1 < n else 0.0
        if i + hold < n and eo:
            # 持有 hold 日内「每日相对次日开盘的回撤」（仅计跌破部分，≤0）取均值——S 后典型回撤深度。
            daily_dd = [min(0.0, (lw - eo) / eo) for lw in lows[i + 1:i + hold + 1]]
            dd.append(sum(daily_dd) / len(daily_dd) * 100)
            down.append(1 if closes[i + hold] < eo else 0)   # 末日收盘 < 基准 → 下跌
    total = len(native)
    gone = sum(1 for _, d in native if d not in final_set)
    ghosts = [d for _, d in native if d not in final_set]   # 消失的 S 日期，供缩图标灰
    return {
        "dd_avg": (sum(dd) / len(dd)) if dd else None,
        "down_rate": (sum(down) / len(down) * 100) if down else None,
        "n": len(dd),
        "ghosts": ghosts,
        "dis_rate": (gone / total * 100) if total else None,
        "dis_gone": gone,
        "dis_total": total,
        "flash": flash,
    }


def render_html(b_list, s_list, ibe_list, warnings, meta, chart_data, bstats, sstats, usum=None):
    et = meta["run_et"]
    stamp = et.strftime("%Y-%m-%d %H:%M")

    def _mt(label):     # 手机卡片模式下每个数值格的行标签
        return f' data-label="{label}"'

    def _fwd_cell(st):
        if not st or st.get("fwd_avg") is None:
            return f'<td class="num"{_mt("B后5日均收益")} style="color:var(--muted)">—</td>'
        v = st["fwd_avg"]
        color = "#5fd98a" if v > 0 else ("#f07fce" if v < 0 else "var(--muted)")
        return (f'<td class="num"{_mt("B后5日均收益")} style="color:{color}" '
                f'title="{st["fwd_n"]} 个存活B样本（已剔除 {st.get("flash", 0)} 个一日闪现）">{v:+.1f}%</td>')

    def _fwd10_cell(st):
        if not st or st.get("fwd10_avg") is None:
            return f'<td class="num"{_mt("B后10日均收益")} style="color:var(--muted)">—</td>'
        v = st["fwd10_avg"]
        color = "#5fd98a" if v > 0 else ("#f07fce" if v < 0 else "var(--muted)")
        return (f'<td class="num"{_mt("B后10日均收益")} style="color:{color}" '
                f'title="剔除一日闪现B后，{st.get("fwd10_n", 0)} 个存活B：次日开盘入场、持有10交易日、末日收盘的平均收益">{v:+.1f}%</td>')

    def _win_cell(st):
        if not st or st.get("win_rate") is None:
            return f'<td class="num"{_mt("B后5日胜率")} style="color:var(--muted)">—</td>'
        r = st["win_rate"]
        color = "#5fd98a" if r >= 55 else ("#f0a020" if r >= 45 else "#f07fce")
        return (f'<td class="num"{_mt("B后5日胜率")} style="color:{color}" '
                f'title="剔除一日闪现B后，{st["fwd_n"]} 个存活B里持有5日末收为正的比例">'
                f'{r:.0f}%</td>')

    def _dd_cell(st):
        if not st or st.get("dd_avg") is None:
            return f'<td class="num"{_mt("B后5日均回撤")} style="color:var(--muted)">—</td>'
        return (f'<td class="num"{_mt("B后5日均回撤")} style="color:var(--amber)" '
                f'title="持有5日内每日相对入场价回撤的平均值（仅计跌破入场价的部分）">'
                f'{st["dd_avg"]:.1f}%</td>')

    def _dis_cell(st, side="B"):
        lbl = f"{side}消失率"
        if not st or st.get("dis_rate") is None:
            return f'<td class="num"{_mt(lbl)} style="color:var(--muted)">—</td>'
        r = st["dis_rate"]
        color = "#5fd98a" if r < 20 else ("#f0a020" if r < 50 else "#f07fce")
        return (f'<td class="num"{_mt(lbl)} style="color:{color}" '
                f'title="{st["dis_gone"]}/{st["dis_total"]} 个原生{side}最终被重绘抹掉">{r:.0f}%</td>')

    # —— S 卖点画像单元格（S 当见顶/回落信号看：回撤越深、下跌概率越高越有效）——
    def _sdd_cell(st):
        if not st or st.get("dd_avg") is None:
            return f'<td class="num"{_mt("S后5日均回撤")} style="color:var(--muted)">—</td>'
        return (f'<td class="num"{_mt("S后5日均回撤")} style="color:var(--amber)" '
                f'title="剔除一日闪现S后，{st["n"]} 个存活S：次日开盘为基准、持有5日内每日回撤（仅计跌破部分）的平均值">'
                f'{st["dd_avg"]:.1f}%</td>')

    def _sdown_cell(st):
        if not st or st.get("down_rate") is None:
            return f'<td class="num"{_mt("S后5日下跌概率")} style="color:var(--muted)">—</td>'
        r = st["down_rate"]
        color = "#5fd98a" if r >= 55 else ("#f0a020" if r >= 45 else "#f07fce")
        return (f'<td class="num"{_mt("S后5日下跌概率")} style="color:{color}" '
                f'title="剔除一日闪现S后，{st["n"]} 个存活S里持有5日末收低于次日开盘的比例（反向胜率）">'
                f'{r:.0f}%</td>')

    def _reliability(st, side):
        """可信度红绿灯（仅历史，不预示未来；**不看消失率**，只看剔除一日闪现后的表现）：
          B：5 日胜率 + 5 日平均收益率。胜率≥55%且均收益>0→绿；胜率<45%或均收益≤0→红；其余黄。
          S（见顶信号）：5 日下跌概率 + 5 日平均回撤幅度。概率≥55%且回撤≤-1.5%→绿；
             概率<45%或回撤≥-0.5%→红；其余黄。"""
        if not st:
            return ("u", "该股暂无足够历史信号，无法评估可信度")
        if side == "B":
            wr, ret = st.get("win_rate"), st.get("fwd_avg")
            if wr is None or ret is None:
                return ("u", "样本不足，无法评估可信度")
            if wr >= 55 and ret > 0:
                return ("g", f"可信度高：剔除一日闪现后 5日胜率 {wr:.0f}%、均收益 {ret:+.1f}%（不看消失率）")
            if wr < 45 or ret <= 0:
                return ("r", f"可信度低：5日胜率 {wr:.0f}% 或均收益 {ret:+.1f}% 偏弱（不看消失率）")
            return ("a", f"可信度中：5日胜率 {wr:.0f}%、均收益 {ret:+.1f}%（不看消失率）")
        else:
            dr, dd = st.get("down_rate"), st.get("dd_avg")
            if dr is None or dd is None:
                return ("u", "样本不足，无法评估可信度")
            if dr >= 55 and dd <= -1.5:
                return ("g", f"可信度高：剔除一日闪现后 5日下跌概率 {dr:.0f}%、均回撤 {dd:.1f}%（不看消失率）")
            if dr < 45 or dd >= -0.5:
                return ("r", f"可信度低：5日下跌概率 {dr:.0f}% 或均回撤 {dd:.1f}% 偏弱（不看消失率）")
            return ("a", f"可信度中：5日下跌概率 {dr:.0f}%、均回撤 {dd:.1f}%（不看消失率）")

    def _code_cell(code, st, side):
        cls, tip = _reliability(st, side)
        dot = f'<span class="dot {cls} reldot" title="{tip}"></span>'
        link = (f'<a class="chart-link" data-sym="{code}">{code}</a>' if code in chart_data
                else f'<a href="{tv_url(code)}" target="_blank" rel="noopener">{code}</a>')
        star = f'<span class="star" data-sym="{code}" title="加入/移出自选">☆</span>'
        return f'<td class="code">{dot}{link}{star}</td>'

    def row_bs(item):
        code = item["ticker"]
        st = bstats.get(code)
        return (
            f'<tr data-tbl="b" data-sym="{code}">'
            f'{_code_cell(code, st, "B")}'
            f'<td data-label="最近B日期">{item["last_date"]}</td>'
            f'<td data-label="时点"><span class="pill {item["recency_cls"]}">{item["recency"]}</span></td>'
            f'<td class="num" data-label="现价">{item["price"]:.2f}</td>'
            f'{_fwd_cell(st)}{_fwd10_cell(st)}{_win_cell(st)}{_dd_cell(st)}{_dis_cell(st, "B")}'
            f'</tr>'
        )

    def row_s(item):
        code = item["ticker"]
        st = sstats.get(code)
        return (
            f'<tr data-tbl="s" data-sym="{code}">'
            f'{_code_cell(code, st, "S")}'
            f'<td data-label="最近S日期">{item["last_date"]}</td>'
            f'<td data-label="时点"><span class="pill {item["recency_cls"]}">{item["recency"]}</span></td>'
            f'<td class="num" data-label="现价">{item["price"]:.2f}</td>'
            f'{_sdd_cell(st)}{_sdown_cell(st)}{_dis_cell(st, "S")}'
            f'</tr>'
        )

    def row_ibe(item):
        # IB/E 是复盘标签、无历史画像 → 不放可信度灯，代码格只有链接 + 收藏星
        code = item["ticker"]
        link = (f'<a class="chart-link" data-sym="{code}">{code}</a>' if code in chart_data
                else f'<a href="{tv_url(code)}" target="_blank" rel="noopener">{code}</a>')
        star = f'<span class="star" data-sym="{code}" title="加入/移出自选">☆</span>'
        tags = ('<span class="tag ib">IB</span>' if "IB" in item["type"] else "") \
             + (' <span class="tag e">E</span>' if "E" in item["type"] else "")
        return (
            f'<tr data-tbl="ibe" data-sym="{code}">'
            f'<td class="code">{link}{star}</td>'
            f'<td data-label="类型">{tags}</td>'
            f'<td data-label="日期">{item["last_date"]}</td>'
            f'<td data-label="时点"><span class="pill {item["recency_cls"]}">{item["recency"]}</span></td>'
            f'<td class="num" data-label="现价">{item["price"]:.2f}</td>'
            f'</tr>'
        )

    def row_warn(w):
        code = w["ticker"]
        badge = "B" if w["side"] == "B" else "S"
        bcls = "b" if w["side"] == "B" else "s"
        has = code in chart_data
        cell = (f'<a class="chart-link" data-sym="{code}">{code}</a>' if has
                else f'<a href="{tv_url(code)}" target="_blank" rel="noopener">{code}</a>')
        return (
            f'<tr>'
            f'<td class="code">{cell}</td>'
            f'<td><span class="tag {bcls}">{badge} 消失</span></td>'
            f'<td class="node">{w["bar_date"]}</td>'
            f'<td>{w["detected_on"]}</td>'
            f'</tr>'
        )

    b_rows = "\n".join(row_bs(x) for x in b_list) or '<tr><td colspan="9" class="empty">近三日无 B 买点</td></tr>'
    s_rows = "\n".join(row_s(x) for x in s_list) or '<tr><td colspan="7" class="empty">近三日无 S 卖点</td></tr>'
    # 空态行不带 data-tbl，避免被「只看自选/查看更多」的选择器误伤
    ibe_rows = "\n".join(row_ibe(x) for x in ibe_list) or '<tr><td colspan="5" class="empty">近三日无 IB / E 痕迹</td></tr>'
    warn_rows = "\n".join(row_warn(w) for w in warnings) or \
        '<tr><td colspan="4" class="empty">暂无消失记录（需累积历史快照，运行几天后逐步显现）</td></tr>'

    # 重绘率表（信号可靠性）
    rs = meta.get("repaint_stats") or {}
    rbk = rs.get("buckets") or {}
    if rbk and rs.get("transitions"):
        rr = []
        tin = tg = 0
        for k in REPAINT_BUCKET_ORDER:
            if k in rbk:
                n, g = rbk[k]
                tin += n; tg += g
                rate = g / n * 100 if n else 0
                color = "#5fd98a" if rate < 2 else ("#f0a020" if rate < 12 else "#f07fce")
                rr.append(f'<tr><td>{BUCKET_LABELS[k]}</td><td class="num">{n}</td>'
                          f'<td class="num">{g}</td>'
                          f'<td class="num" style="color:{color}">{rate:.1f}%</td></tr>')
        trate = tg / tin * 100 if tin else 0
        rr.append(f'<tr><td style="font-weight:600">合计</td>'
                  f'<td class="num" style="font-weight:600">{tin}</td>'
                  f'<td class="num" style="font-weight:600">{tg}</td>'
                  f'<td class="num" style="font-weight:600">{trate:.1f}%</td></tr>')
        rp_rows = "\n".join(rr)
        rp_note = f"{rs.get('transitions')} 个交易日累积 · {rs.get('since')}~{rs.get('updated')}"
    else:
        rp_rows = '<tr><td colspan="4" class="empty">重绘统计累积中（需多日快照，运行几天后逐步显现）</td></tr>'
        rp_note = "累积中"

    skipped = meta["skipped"]
    skipped_txt = "、".join(skipped) if skipped else "无"

    # 图表数据内联（紧凑 JSON）
    chart_json = json.dumps(chart_data, ensure_ascii=False, separators=(",", ":"))

    # 全池摘要（自选股用）：附上可信度灯 class（有画像才有）与「是否内嵌K线图」
    uni = []
    for t, d in sorted((usum or {}).items()):
        e = dict(d)
        if t in bstats:
            e["rb"] = _reliability(bstats[t], "B")[0]
        if t in sstats:
            e["rs"] = _reliability(sstats[t], "S")[0]
        e["c"] = 1 if t in chart_data else 0
        uni.append(e)
    uni_json = json.dumps(uni, ensure_ascii=False, separators=(",", ":"))

    # lightweight-charts 库：内联优先，失败回退 CDN
    lib = meta.get("lwc_lib")
    if lib:
        lib_script = f"<script>{lib}</script>"
    else:
        lib_script = f'<script src="{LWC_CDN}"></script>'

    return f"""<!DOCTYPE html>
<html lang="zh">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>S1 买卖点扫描 · {stamp} ET</title>
<style>
  :root {{
    --bg:#0d1117; --panel:#161b22; --line:#232a34; --muted:#8b98a9;
    --text:#e6edf3; --green:#2fb35a; --pink:#d63c9c; --amber:#f0a020;
  }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; background:var(--bg); color:var(--text);
    font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif; }}
  .wrap {{ max-width:1000px; margin:0 auto; padding:18px 14px 60px; }}
  header {{ display:flex; align-items:baseline; justify-content:space-between; flex-wrap:wrap; gap:8px; margin-bottom:6px; }}
  h1 {{ font-size:20px; margin:0; letter-spacing:.5px; }}
  .sub {{ color:var(--muted); font-size:12px; }}
  section {{ background:var(--panel); border:1px solid var(--line); border-radius:12px;
    padding:14px 14px 6px; margin-top:16px; }}
  .stitle {{ display:flex; align-items:center; gap:8px; font-size:15px; font-weight:600; margin:0 0 8px; }}
  .dot {{ width:9px; height:9px; border-radius:50%; display:inline-block; }}
  .dot.g {{ background:var(--green); }} .dot.p {{ background:var(--pink); }} .dot.a {{ background:var(--amber); }}
  .dot.r {{ background:#e5484d; }} .dot.u {{ background:#4d5866; }}
  .reldot {{ margin-right:6px; vertical-align:middle; cursor:help; }}
  .cnt {{ color:var(--muted); font-size:12px; font-weight:400; }}
  /* 自选股 */
  .star {{ cursor:pointer; color:#4d5866; margin-left:7px; font-size:14px; user-select:none; }}
  .star.on {{ color:#f0c040; }}
  .wl-head {{ display:flex; align-items:center; gap:10px; flex-wrap:wrap; margin-bottom:6px; }}
  .wl-search {{ flex:1; min-width:160px; background:#0d1117; border:1px solid var(--line);
    color:var(--text); border-radius:8px; padding:7px 10px; font-size:13px; outline:none; }}
  .wl-search:focus {{ border-color:#58a6ff; }}
  .wl-row {{ display:flex; align-items:center; gap:8px; padding:8px 0;
    border-bottom:1px solid var(--line); flex-wrap:wrap; }}
  .wl-row:last-child {{ border-bottom:none; }}
  .wl-code {{ color:var(--text); text-decoration:none; font-weight:600;
    border-bottom:1px dotted var(--muted); }}
  .wl-code:hover {{ color:#58a6ff; }}
  .wl-spacer {{ flex:1; }}
  .badge {{ font-size:11px; padding:1px 7px; border-radius:10px; white-space:nowrap; }}
  .badge.b {{ background:rgba(47,179,90,.18); color:#5fd98a; }}
  .badge.s {{ background:rgba(214,60,156,.18); color:#f07fce; }}
  .badge.n {{ background:rgba(139,152,169,.15); color:var(--muted); }}
  .filt {{ font-size:12px; color:var(--muted); cursor:pointer; user-select:none;
    display:inline-flex; align-items:center; gap:5px; font-weight:400; }}
  .filt input {{ accent-color:#58a6ff; }}
  .more-btn {{ background:#0d1117; border:1px solid var(--line); color:#58a6ff;
    border-radius:8px; padding:7px 18px; font-size:13px; cursor:pointer; }}
  .more-btn:hover {{ border-color:#58a6ff; }}
  /* 首屏定位 + 风险声明 */
  .intro {{ background:var(--panel); border:1px solid var(--line); border-left:3px solid #58a6ff;
    border-radius:12px; padding:14px 16px; margin-top:14px; font-size:13px; line-height:1.7; }}
  .intro h2 {{ font-size:14px; margin:0 0 6px; }}
  .intro .is {{ color:#5fd98a; }} .intro .isnt {{ color:#f07fce; }}
  .intro .legend {{ margin-top:8px; padding-top:8px; border-top:1px solid var(--line); color:var(--muted); }}
  .intro .legend b {{ color:var(--text); }}
  .intro .risk {{ margin-top:8px; padding:8px 10px; background:rgba(240,160,32,.10);
    border:1px solid rgba(240,160,32,.35); border-radius:8px; color:#f0c070; font-size:12px; }}
  table {{ width:100%; border-collapse:collapse; font-size:13px; }}
  th, td {{ text-align:left; padding:7px 8px; border-bottom:1px solid var(--line); }}
  th {{ color:var(--muted); font-weight:500; font-size:11px; text-transform:uppercase; letter-spacing:.4px; }}
  td.num {{ text-align:right; font-variant-numeric:tabular-nums; }}
  td.code a {{ color:var(--text); text-decoration:none; font-weight:600; border-bottom:1px dotted var(--muted); }}
  td.code a:hover {{ color:#58a6ff; }}
  .node {{ color:var(--amber); font-variant-numeric:tabular-nums; }}
  .pill {{ font-size:11px; padding:1px 7px; border-radius:10px; }}
  .pill.today {{ background:rgba(47,179,90,.18); color:#5fd98a; }}
  .pill.recent {{ background:rgba(139,152,169,.15); color:var(--muted); }}
  .tag {{ font-size:11px; padding:1px 7px; border-radius:6px; font-weight:600; }}
  .tag.b {{ background:rgba(47,179,90,.18); color:#5fd98a; }}
  .tag.s {{ background:rgba(214,60,156,.18); color:#f07fce; }}
  .tag.ib {{ background:rgba(35,110,220,.18); color:#6f9ff0; }}
  .tag.e {{ background:rgba(235,135,30,.15); color:#f0a85c; }}
  .warn-sec {{ border-color:rgba(240,160,32,.4); }}
  .empty {{ color:var(--muted); text-align:center; padding:16px; }}
  footer {{ color:var(--muted); font-size:11px; margin-top:22px; line-height:1.6; }}
  td.code a.chart-link {{ cursor:pointer; }}
  /* 图表弹层 */
  .modal {{ position:fixed; inset:0; background:rgba(0,0,0,.72); display:none;
    align-items:center; justify-content:center; z-index:50; padding:16px; }}
  .modal.open {{ display:flex; }}
  .modal-box {{ background:var(--panel); border:1px solid var(--line); border-radius:12px;
    width:min(920px,96vw); max-height:92vh; overflow:hidden; display:flex; flex-direction:column; }}
  .modal-head {{ display:flex; align-items:center; justify-content:space-between;
    padding:12px 14px; border-bottom:1px solid var(--line); }}
  .modal-title {{ font-size:16px; font-weight:600; letter-spacing:.5px; }}
  .modal-title .lg {{ margin-left:8px; font-size:11px; font-weight:400; }}
  .modal-title .lg .b {{ color:#5fd98a; }} .modal-title .lg .s {{ color:#f07fce; }}
  .modal-title .lg .ib {{ color:#6f9ff0; }} .modal-title .lg .e {{ color:#f0a85c; }}
  .modal-actions {{ display:flex; align-items:center; gap:12px; }}
  .modal-actions a {{ color:#58a6ff; font-size:12px; text-decoration:none; }}
  .modal-close {{ cursor:pointer; color:var(--muted); font-size:22px; line-height:1;
    background:none; border:none; }}
  .modal-close:hover {{ color:var(--text); }}
  #chart {{ width:100%; height:460px; }}
  /* —— 手机端（≤560px）：宽表转卡片，每行一张卡、字段标签在左值在右 —— */
  @media (max-width:560px) {{
    .wrap {{ padding:14px 10px 48px; }}
    h1 {{ font-size:18px; }}
    header {{ margin-bottom:4px; }}
    section {{ padding:12px 12px 4px; }}
    .intro {{ font-size:12.5px; padding:12px 13px; }}
    .dtable thead {{ display:none; }}
    .dtable, .dtable tbody, .dtable tr, .dtable td {{ display:block; width:100%; }}
    .dtable tr {{ border:1px solid var(--line); border-radius:10px; margin:0 0 10px;
      padding:8px 12px; background:rgba(255,255,255,.02); }}
    .dtable td {{ border:none; padding:5px 0; display:flex; justify-content:space-between;
      align-items:center; gap:14px; text-align:right; }}
    .dtable td::before {{ content:attr(data-label); color:var(--muted); font-size:11px;
      font-weight:500; text-align:left; }}
    .dtable td.code {{ justify-content:flex-start; font-size:16px; padding:2px 0 8px;
      margin-bottom:4px; border-bottom:1px solid var(--line); }}
    .dtable td.code::before {{ content:none; }}
    .dtable td.empty {{ display:block; text-align:center; }}
    .dtable td.empty::before {{ content:none; }}
    .dtable td.code a {{ font-size:16px; }}
  }}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <h1>S1 买卖点扫描</h1>
    <div class="sub">数据截至 {meta['data_last']} · 生成于 {stamp} 美东 · 股票池 {meta['universe_n']} 只（成功 {meta['ok_n']}）</div>
  </header>

  <div class="intro">
    <h2>这是什么 · 怎么用</h2>
    <span class="is">✔ 是</span>：一个「候选雷达 / 自选股过滤器」——每天把出现 S1 买卖点的股票列出来，帮你<b>缩小盯盘范围</b>，再自己看图、结合价格行为二次确认。<br>
    <span class="isnt">✘ 不是</span>：预测涨跌的买卖信号，也<b>不构成任何投资建议</b>。别看到 B 就无脑买、看到 S 就做空。
    <div class="risk">
      ⚠ 重要：本指标<b>会重绘</b>——历史 K 线上的买卖点会随新数据变动甚至消失，实测约<b>一半信号最终会被抹掉</b>；
      剥离重绘后，「当天新出的信号」次日入场基本<b>没有超越大盘的优势</b>，<b>S 做空为负期望（会亏钱）</b>。
      请把它当筛选工具，务必自行判断、控制仓位与风险。数据可能延迟或缺失，不保证准确。
    </div>
    <div style="margin-top:8px;font-size:12px;color:var(--muted);line-height:1.7;">
      <b style="color:#6f9ff0">IB 机构吸筹</b> / <b style="color:#f0a85c">E 量能事件</b>：移植自完整版指标的<b>复盘标签</b>——规则需<b>次日 K 线确认</b>，
      历史标签随新数据出现/消失属正常现象；非实时买卖信号、不参与消失告警，仅供研究参考。
    </div>
    <div class="legend">
      每行代码前的可信度灯（<b>仅看剔除一日闪现后的命中率与收益/回撤，不含消失率；仅代表历史、不预示未来</b>）：
      <span class="dot g" style="margin:0 3px 0 6px"></span><b>高</b>＝B胜率≥55%且均收益&gt;0（S下跌概率≥55%且回撤够深）&nbsp;·&nbsp;
      <span class="dot a" style="margin:0 3px"></span><b>中</b>＝一般&nbsp;·&nbsp;
      <span class="dot r" style="margin:0 3px"></span><b>低</b>＝胜率或收益偏弱，谨慎&nbsp;·&nbsp;
      <span class="dot u" style="margin:0 3px"></span>＝样本不足。悬停灯点看依据。
    </div>
  </div>

  <section id="wl-sec">
    <div class="stitle"><span class="dot" style="background:#f0c040"></span> ⭐ 我的自选 <span class="cnt" id="wl-cnt">（0）</span></div>
    <div class="wl-head">
      <input class="wl-search" id="wl-search" list="wl-list" autocomplete="off"
        placeholder="输入代码加入自选（如 NVDA），回车确认">
      <datalist id="wl-list"></datalist>
    </div>
    <div id="wl-body"></div>
    <div style="color:var(--muted);font-size:11px;padding:6px 2px 2px;line-height:1.6;">
      自选仅存在<b>本浏览器</b>（不跨设备、无需登录）。收藏的股票每天都会显示状态——即使当天没有信号。
    </div>
  </section>

  <section>
    <div class="stitle"><span class="dot g"></span> B 买点 · 当日/近三日 <span class="cnt">（{len(b_list)}）</span>
      <span class="wl-spacer"></span>
      <label class="filt"><input type="checkbox" class="wl-only" data-tbl="b"> 只看自选</label></div>
    <table class="dtable">
      <thead><tr><th>代码</th><th>最近B日期</th><th>时点</th><th>现价</th>
        <th class="num" title="历史实时B信号：次日开盘入场、持有5交易日、末日收盘平仓的平均收益">B后5日均收益</th>
        <th class="num" title="剔除一日闪现B后：次日开盘入场、持有10交易日、末日收盘的平均收益">B后10日均收益</th>
        <th class="num" title="剔除一日闪现B后，持有5交易日末收为正的比例">B后5日胜率</th>
        <th class="num" title="历史实时B信号：持有5日内每日相对入场价回撤的平均值（仅计跌破入场价的部分）">B后5日均回撤</th>
        <th class="num" title="历史实时B信号中，最终被重绘抹掉（消失）的比例">B消失率</th></tr></thead>
      <tbody>{b_rows}</tbody>
    </table>
    <div style="text-align:center;margin-top:6px;">
      <button id="b-more" class="more-btn" style="display:none">查看更多</button>
    </div>
  </section>

  <section>
    <div class="stitle"><span class="dot p"></span> S 卖点 · 当日/近三日 <span class="cnt">（{len(s_list)}）</span>
      <span class="wl-spacer"></span>
      <label class="filt"><input type="checkbox" class="wl-only" data-tbl="s"> 只看自选</label></div>
    <table class="dtable">
      <thead><tr><th>代码</th><th>最近S日期</th><th>时点</th><th>现价</th>
        <th class="num" title="剔除一日闪现S后：S次日开盘为基准、持有5日内每日回撤（仅计跌破部分）的平均值，越深说明S后越易回落">S后5日均回撤</th>
        <th class="num" title="剔除一日闪现S后：持有5日末收低于次日开盘的比例（反向胜率），越高说明S越可靠">S后5日下跌概率</th>
        <th class="num" title="该股历史实时S信号中，最终被重绘抹掉（消失）的比例">S消失率</th></tr></thead>
      <tbody>{s_rows}</tbody>
    </table>
  </section>

  <section>
    <div class="stitle"><span class="dot" style="background:#236edc"></span> IB / E 痕迹 · 当日/近三日 <span class="cnt">（{len(ibe_list)}）</span>
      <span style="color:var(--muted);font-size:11px;font-weight:400">复盘标签 · 次日确认 · 非实时信号</span>
      <span class="wl-spacer"></span>
      <label class="filt"><input type="checkbox" class="wl-only" data-tbl="ibe"> 只看自选</label></div>
    <table class="dtable">
      <thead><tr><th>代码</th><th>类型</th><th>日期</th><th>时点</th><th class="num">现价</th></tr></thead>
      <tbody>{ibe_rows}</tbody>
    </table>
    <div style="text-align:center;margin-top:6px;">
      <button id="ibe-more" class="more-btn" style="display:none">查看更多</button>
    </div>
  </section>

  <section class="warn-sec">
    <div class="stitle"><span class="dot a"></span> ⚠ Warning · 近期消失的买卖点 <span class="cnt">（{len(warnings)}）</span></div>
    <table>
      <thead><tr><th>代码</th><th>类型</th><th>消失节点(K线日期)</th><th>检测于</th></tr></thead>
      <tbody>{warn_rows}</tbody>
    </table>
  </section>

  <section>
    <div class="stitle"><span class="dot" style="background:#58a6ff"></span> 信号可靠性 · 重绘消失率 by 信号年龄 <span class="cnt">（{rp_note}）</span></div>
    <table>
      <thead><tr><th>信号年龄</th><th>样本</th><th>消失</th><th>消失率</th></tr></thead>
      <tbody>{rp_rows}</tbody>
    </table>
    <div style="color:var(--muted);font-size:11px;padding:8px 2px 2px;line-height:1.6;">
      · 统计「相邻交易日之间，已出现的 B/S 点是否重绘消失」，按信号距最新 K 线的天数分桶，云端每日累积。<br>
      · 越新的信号越易重绘：<b>0–1 天最不稳，熬过约 5 个交易日基本稳定</b>——可当作「信号可信度」参考，别追当天新点。
    </div>
  </section>

  <footer>
    · 点击代码弹出该股 K 线图，B/S 买卖点与 IB/E 痕迹已标在图上（可缩放、拖动）；无图表数据的代码则跳 TradingView。<br>
    · <b>IB（机构吸筹）= 量价形态像大资金买入痕迹的K线</b>（放量大涨/悄悄吸筹/吸收等模式），<b>E（量能事件）= 成交额/换手统计异常的K线</b>（爆量/跳空/TD衰竭高潮等）。
      两者均移植自完整版指标、<b>需次日K线确认</b>，属复盘标签：历史标签会随新数据出现/移动/消失，非实时信号，不参与消失告警。<br>
    · <b>B后5日均收益 / B后10日均收益 / B后5日胜率 / B后5日均回撤 / B消失率</b>：均为该股<b>历史</b>画像（非本次信号预测），基于 walk-forward 逐根重算的
      <b>实时(realtime)B 信号</b>（剥掉重绘 lookahead）。收益=次日开盘入场、持有 5（或 10）交易日、末日收盘平仓的平均值；
      均回撤=持有 5 日内每日相对入场价回撤（仅计跌破入场价的部分）的平均值；胜率=持有 5 日末收为正的比例；
      <b>收益/胜率/回撤均已剔除「次日即消失」的一日闪现 B</b>（实盘抓不住）；
      消失率=实时出现过的 B 里最终被重绘抹掉的比例（越低越可信，仍含一日闪现）。<br>
    · <b>S后5日均回撤 / S后5日下跌概率 / S消失率</b>：把 S 当见顶/回落信号的<b>历史</b>画像。
      均回撤=S 次日开盘为基准、持有 5 日内每日回撤（仅计跌破部分）的平均值（越深说明 S 后越易回落）；
      下跌概率=持有 5 日末收 < 次日开盘的比例（<b>反向胜率</b>，越高 S 越可靠）；两者均已剔除一日闪现 S；
      S消失率=实时出现过的 S 里最终被重绘抹掉的比例。
      单只样本量有限、未扣手续费，仅供横向参考。<br>
    · 本工具复刻 “S1 Formula v34” 指标，<b>该算法会重绘</b>：历史 K 线上的买卖点会随新数据变动/消失，Warning 区即用于追踪这一现象。<br>
    · 抓取失败/跳过的代码：{skipped_txt}
  </footer>
</div>

<div class="modal" id="modal">
  <div class="modal-box">
    <div class="modal-head">
      <div class="modal-title"><span id="m-sym"></span><span class="lg">
        <span class="b">▲ B 买点</span> · <span class="s">▼ S 卖点</span> ·
        <span class="ib">● IB 机构吸筹</span> · <span class="e">● E 量能事件</span></span></div>
      <div class="modal-actions">
        <label style="font-size:12px;color:#8b98a9;cursor:pointer;user-select:none;">
          <input type="checkbox" id="g-toggle" style="accent-color:#58a6ff;vertical-align:middle;"> 历史消失点</label>
        <a id="m-tv" href="#" target="_blank" rel="noopener">在 TradingView 打开 ↗</a>
        <button class="modal-close" id="m-close" aria-label="关闭">×</button>
      </div>
    </div>
    <div id="chart"></div>
  </div>
</div>

{lib_script}
<script>
const CHART_DATA = {chart_json};
const $ = (id) => document.getElementById(id);
let _chart = null, _ro = null, _series = null, _data = null, _mprim = null;
let _showGhosts = (localStorage.getItem('s1_show_ghosts') || '1') !== '0';

// 单个 marker → lightweight-charts 样式；ghost（历史消失点）用灰色、无字母。
// IB/E 用圆点（与 B/S 箭头区分），颜色对应 Pine 标签 rgb(35,110,220)/rgb(235,135,30)；IB/E 无 ghost。
function _mObj(m) {{
  if (m.side === 'IB') return {{ time: m.time, position: 'belowBar', color: '#236edc', shape: 'circle', text: 'IB' }};
  if (m.side === 'E') return {{ time: m.time, position: 'aboveBar', color: '#eb871e', shape: 'circle', text: 'E' }};
  const g = !!m.ghost;
  return m.side === 'B'
    ? {{ time: m.time, position: 'belowBar', color: g ? '#5b6470' : '#2fb35a', shape: 'arrowUp', text: g ? '' : 'B' }}
    : {{ time: m.time, position: 'aboveBar', color: g ? '#5b6470' : '#d63c9c', shape: 'arrowDown', text: g ? '' : 'S' }};
}}
function renderMarkers() {{
  if (!_series || !_data) return;
  const ms = _data.markers.filter(m => _showGhosts || !m.ghost).map(_mObj);
  if (_mprim) _mprim.setMarkers(ms);
  else _mprim = window.LightweightCharts.createSeriesMarkers(_series, ms);
}}

function openChart(sym) {{
  const d = CHART_DATA[sym];
  if (!d || !window.LightweightCharts) return;
  $('m-sym').textContent = sym;
  $('m-tv').href = 'https://www.tradingview.com/chart/?symbol=' + encodeURIComponent(sym);
  $('modal').classList.add('open');

  const box = $('chart');
  box.innerHTML = '';
  const LWC = window.LightweightCharts;
  _chart = LWC.createChart(box, {{
    layout: {{ background: {{ color: '#161b22' }}, textColor: '#8b98a9' }},
    grid: {{ vertLines: {{ color: '#232a34' }}, horzLines: {{ color: '#232a34' }} }},
    rightPriceScale: {{ borderColor: '#232a34' }},
    timeScale: {{ borderColor: '#232a34', timeVisible: false }},
    crosshair: {{ mode: 0 }},
    autoSize: false,
    width: box.clientWidth, height: box.clientHeight,
  }});
  const series = _chart.addSeries(LWC.CandlestickSeries, {{
    upColor: '#2fb35a', downColor: '#d63c9c', borderVisible: false,
    wickUpColor: '#2fb35a', wickDownColor: '#d63c9c',
  }});
  series.setData(d.bars);
  _series = series; _data = d; _mprim = null;   // 每次新图重建 markers
  renderMarkers();
  _chart.timeScale().fitContent();

  _ro = new ResizeObserver(() => {{
    if (_chart) _chart.applyOptions({{ width: box.clientWidth, height: box.clientHeight }});
  }});
  _ro.observe(box);
}}

function closeChart() {{
  $('modal').classList.remove('open');
  if (_ro) {{ _ro.disconnect(); _ro = null; }}
  if (_chart) {{ _chart.remove(); _chart = null; }}
  _series = null; _data = null; _mprim = null;
}}

window.openChart = openChart;
// 事件委托：服务端渲染的行 + 自选股动态渲染的行都生效
document.addEventListener('click', (e) => {{
  const a = e.target.closest && e.target.closest('a.chart-link');
  if (a) {{ e.preventDefault(); openChart(a.dataset.sym); }}
}});
$('m-close').addEventListener('click', closeChart);
$('modal').addEventListener('click', (e) => {{ if (e.target === $('modal')) closeChart(); }});
document.addEventListener('keydown', (e) => {{ if (e.key === 'Escape') closeChart(); }});
(function() {{
  const gt = $('g-toggle');
  if (!gt) return;
  gt.checked = _showGhosts;
  gt.addEventListener('change', () => {{
    _showGhosts = gt.checked;
    localStorage.setItem('s1_show_ghosts', _showGhosts ? '1' : '0');
    renderMarkers();
  }});
}})();
</script>

<script>
window.__UNIVERSE__ = {uni_json};
(function() {{
  var UNI = window.__UNIVERSE__ || [];
  var byT = {{}}; UNI.forEach(function(d) {{ byT[d.t] = d; }});
  var KEY = 's1_watchlist_v1';
  function load() {{ try {{ return JSON.parse(localStorage.getItem(KEY)) || []; }} catch (e) {{ return []; }} }}
  function save(l) {{ try {{ localStorage.setItem(KEY, JSON.stringify(l)); }} catch (e) {{}} }}
  function toggle(t) {{ var l = load(); var i = l.indexOf(t); if (i >= 0) l.splice(i, 1); else l.push(t); save(l); refresh(); }}
  function add(t) {{ t = (t || '').trim().toUpperCase(); if (!t) return; var l = load(); if (l.indexOf(t) < 0) {{ l.push(t); save(l); }} refresh(); }}

  function relDot(cls) {{ return cls ? '<span class="dot ' + cls + ' reldot"></span> ' : ''; }}
  function codeHtml(t) {{
    var d = byT[t];
    if (d && d.c) return '<a class="wl-code chart-link" data-sym="' + t + '">' + t + '</a>';
    return '<a class="wl-code" href="https://www.tradingview.com/chart/?symbol=' + encodeURIComponent(t) + '" target="_blank" rel="noopener">' + t + '</a>';
  }}
  function rowHtml(t) {{
    var d = byT[t];
    var star = '<span class="star on" data-sym="' + t + '" title="移出自选">★</span>';
    if (!d) {{
      return '<div class="wl-row">' + star + codeHtml(t) +
        '<span class="wl-spacer"></span><span class="badge n">今日未覆盖</span></div>';
    }}
    var rel = d.ab ? relDot(d.rb) : (d.as ? relDot(d.rs) : '');
    var mid = '';
    if (d.ab) mid += '<span class="badge b">B 生效 ' + d.lb + '</span> ';
    if (d.as) mid += '<span class="badge s">S 生效 ' + d.ls + '</span> ';
    if (!d.ab && !d.as) {{
      var last = (d.lb || d.ls) ? ('最近 ' + (d.lb > d.ls ? 'B ' + d.lb : 'S ' + d.ls)) : '无历史信号';
      mid = '<span class="badge n">无生效信号</span> <span style="color:var(--muted);font-size:12px">' + last + '</span>';
    }}
    var price = (d.p != null) ? ('$' + d.p) : '-';
    return '<div class="wl-row">' + star + rel + codeHtml(t) +
      '<span class="wl-spacer"></span>' + mid +
      '<span style="color:var(--muted);font-size:12px;min-width:62px;text-align:right">' + price + '</span></div>';
  }}
  function syncStars() {{
    var set = {{}}; load().forEach(function(t) {{ set[t] = 1; }});
    document.querySelectorAll('.star').forEach(function(el) {{
      var on = !!set[el.dataset.sym];
      el.textContent = on ? '★' : '☆';
      el.classList.toggle('on', on);
    }});
  }}
  function favSet() {{ var s = {{}}; load().forEach(function(t) {{ s[t] = 1; }}); return s; }}
  var bExpanded = false;
  var B_LIMIT = 50;
  var ibeExpanded = false;
  var IBE_LIMIT = 50;
  function applyFilter() {{
    // 只处理 S / IB·E 表；B 表由 applyBView 统一管（50 条上限 + 只看自选）。
    // 逐表各自读自己的勾选框，互不干扰、重复调用幂等。
    ['s', 'ibe'].forEach(function(tbl) {{
      var cb = document.querySelector('.wl-only[data-tbl="' + tbl + '"]');
      if (!cb) return;
      var set = favSet();
      document.querySelectorAll('tr[data-tbl="' + tbl + '"]').forEach(function(tr) {{
        if (tr.dataset.sym) tr.style.display = (!cb.checked || set[tr.dataset.sym]) ? '' : 'none';
      }});
    }});
  }}
  function applyBView() {{
    var cb = document.querySelector('.wl-only[data-tbl="b"]');
    var favOnly = cb && cb.checked;
    var set = favSet();
    var rows = document.querySelectorAll('tr[data-tbl="b"]');
    var shown = 0;
    rows.forEach(function(tr) {{
      var t = tr.dataset.sym; if (!t) return;
      var visible;
      if (favOnly) {{ visible = !!set[t]; }}
      else {{ visible = bExpanded || shown < B_LIMIT; shown++; }}
      tr.style.display = visible ? '' : 'none';
    }});
    var btn = document.getElementById('b-more');
    if (btn) {{
      var total = rows.length;
      if (favOnly || total <= B_LIMIT) {{ btn.style.display = 'none'; }}
      else {{
        btn.style.display = '';
        btn.textContent = bExpanded ? '收起' : ('查看更多（还有 ' + (total - B_LIMIT) + ' 只）');
      }}
    }}
  }}
  // IB·E 表与 B 表同款：50 条上限 + 只看自选（结构复制品，改动隔离）
  function applyIbeView() {{
    var cb = document.querySelector('.wl-only[data-tbl="ibe"]');
    var favOnly = cb && cb.checked;
    var set = favSet();
    var rows = document.querySelectorAll('tr[data-tbl="ibe"]');
    var shown = 0;
    rows.forEach(function(tr) {{
      var t = tr.dataset.sym; if (!t) return;
      var visible;
      if (favOnly) {{ visible = !!set[t]; }}
      else {{ visible = ibeExpanded || shown < IBE_LIMIT; shown++; }}
      tr.style.display = visible ? '' : 'none';
    }});
    var btn = document.getElementById('ibe-more');
    if (btn) {{
      var total = rows.length;
      if (favOnly || total <= IBE_LIMIT) {{ btn.style.display = 'none'; }}
      else {{
        btn.style.display = '';
        btn.textContent = ibeExpanded ? '收起' : ('查看更多（还有 ' + (total - IBE_LIMIT) + ' 只）');
      }}
    }}
  }}
  function refresh() {{
    var l = load();
    var cnt = document.getElementById('wl-cnt'); if (cnt) cnt.textContent = '（' + l.length + '）';
    var body = document.getElementById('wl-body');
    if (body) {{
      body.innerHTML = l.length
        ? l.slice().sort().map(rowHtml).join('')
        : '<div style="color:var(--muted);font-size:13px;padding:6px 0">点任意股票行的 ☆ 收藏，或上方输入代码添加。</div>';
    }}
    syncStars();
    applyFilter();
    applyBView();
    applyIbeView();
  }}

  var dl = document.getElementById('wl-list');
  if (dl) UNI.forEach(function(d) {{ var o = document.createElement('option'); o.value = d.t; dl.appendChild(o); }});
  document.addEventListener('click', function(e) {{
    var s = e.target.closest ? e.target.closest('.star') : null;
    if (s) {{ e.preventDefault(); e.stopPropagation(); toggle(s.dataset.sym); }}
  }});
  var inp = document.getElementById('wl-search');
  if (inp) inp.addEventListener('keydown', function(e) {{ if (e.key === 'Enter') {{ add(inp.value); inp.value = ''; }} }});
  document.querySelectorAll('.wl-only').forEach(function(cb) {{
    cb.addEventListener('change', function() {{ applyFilter(); applyBView(); applyIbeView(); }});
  }});
  var moreBtn = document.getElementById('b-more');
  if (moreBtn) moreBtn.addEventListener('click', function() {{ bExpanded = !bExpanded; applyBView(); }});
  var ibeBtn = document.getElementById('ibe-more');
  if (ibeBtn) ibeBtn.addEventListener('click', function() {{ ibeExpanded = !ibeExpanded; applyIbeView(); }});
  refresh();
}})();
</script>
</body>
</html>"""


# ---------------------------------------------------------------------------
# 邮件正文（精简版，邮箱客户端友好：内联样式 + 纯表格 + 浅色主题）
# ---------------------------------------------------------------------------
def render_email(b_list, s_list, warnings, meta, bstats):
    """生成每日邮件 HTML 正文。与 dashboard 不同：无脚本/无图表，
    用内联样式和简单表格，兼容 Gmail/Outlook 等客户端。"""
    stamp = meta["run_et"].strftime("%Y-%m-%d %H:%M")

    def _num_td(txt, color):
        return (f'<td style="padding:8px;border-top:1px solid #edf0f4;text-align:right;'
                f'font-variant-numeric:tabular-nums;color:{color};">{txt}</td>')

    def _stat_tds(st):
        if not st:
            m = _num_td("—", "#9aa3b2")
            return m + m + m
        fwd = st.get("fwd_avg")
        dd = st.get("dd_avg")
        dis = st.get("dis_rate")
        fwd_td = (_num_td(f"{fwd:+.1f}%", "#1a8f45" if fwd > 0 else "#b8348a")
                  if fwd is not None else _num_td("—", "#9aa3b2"))
        dd_td = (_num_td(f"{dd:.1f}%", "#d97706") if dd is not None
                 else _num_td("—", "#9aa3b2"))
        if dis is None:
            dis_td = _num_td("—", "#9aa3b2")
        else:
            dc = "#1a8f45" if dis < 20 else ("#d97706" if dis < 50 else "#b8348a")
            dis_td = _num_td(f"{dis:.0f}%", dc)
        return fwd_td + dd_td + dis_td

    def bs_rows(items, empty_txt):
        if not items:
            return (f'<tr><td colspan="7" style="padding:10px 8px;color:#8a94a6;'
                    f'text-align:center;">{empty_txt}</td></tr>')
        out = []
        for it in items:
            hot = it["recency_cls"] == "today"
            pill_bg = "#e6f7ec" if hot else "#eef1f5"
            pill_fg = "#1a8f45" if hot else "#6b7280"
            out.append(
                f'<tr>'
                f'<td style="padding:8px;border-top:1px solid #edf0f4;font-weight:600;">{it["ticker"]}</td>'
                f'<td style="padding:8px;border-top:1px solid #edf0f4;color:#4b5563;font-variant-numeric:tabular-nums;">{it["last_date"]}</td>'
                f'<td style="padding:8px;border-top:1px solid #edf0f4;">'
                f'<span style="font-size:12px;padding:2px 8px;border-radius:10px;background:{pill_bg};color:{pill_fg};">{it["recency"]}</span></td>'
                f'<td style="padding:8px;border-top:1px solid #edf0f4;text-align:right;font-variant-numeric:tabular-nums;">{it["price"]:.2f}</td>'
                f'{_stat_tds(bstats.get(it["ticker"]))}'
                f'</tr>'
            )
        return "\n".join(out)

    def warn_rows_html(ws):
        if not ws:
            return ('<tr><td colspan="4" style="padding:10px 8px;color:#8a94a6;'
                    'text-align:center;">暂无消失记录</td></tr>')
        out = []
        for w in ws:
            is_b = w["side"] == "B"
            tag_bg = "#e6f7ec" if is_b else "#fbe8f4"
            tag_fg = "#1a8f45" if is_b else "#b8348a"
            out.append(
                f'<tr>'
                f'<td style="padding:8px;border-top:1px solid #edf0f4;font-weight:600;">{w["ticker"]}</td>'
                f'<td style="padding:8px;border-top:1px solid #edf0f4;">'
                f'<span style="font-size:12px;padding:2px 8px;border-radius:6px;background:{tag_bg};color:{tag_fg};font-weight:600;">{w["side"]} 消失</span></td>'
                f'<td style="padding:8px;border-top:1px solid #edf0f4;color:#d97706;font-variant-numeric:tabular-nums;">{w["bar_date"]}</td>'
                f'<td style="padding:8px;border-top:1px solid #edf0f4;color:#4b5563;">{w["detected_on"]}</td>'
                f'</tr>'
            )
        return "\n".join(out)

    def section(title, dot, count, headers, rows_html):
        # 数值列（现价及其后的统计列，索引 >=3）右对齐，与单元格一致
        ths = "".join(
            f'<th style="text-align:{"right" if (i>=3 or i==len(headers)-1) else "left"};'
            f'padding:6px 8px;color:#8a94a6;font-size:11px;font-weight:600;'
            f'text-transform:uppercase;letter-spacing:.4px;">{h}</th>'
            for i, h in enumerate(headers)
        )
        return f"""
      <tr><td style="padding:22px 24px 0;">
        <div style="font-size:15px;font-weight:700;color:#111827;margin-bottom:8px;">
          <span style="display:inline-block;width:9px;height:9px;border-radius:50%;background:{dot};margin-right:7px;"></span>
          {title} <span style="color:#9aa3b2;font-weight:400;font-size:13px;">（{count}）</span>
        </div>
        <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="border-collapse:collapse;font-size:13px;color:#1f2937;">
          <tr>{ths}</tr>
          {rows_html}
        </table>
      </td></tr>"""

    b_sec = section("B 买点 · 当日/近三日", "#2fb35a", len(b_list),
                    ["代码", "最近B日期", "时点", "现价", "B后5日均收益", "B后5日均回撤", "B消失率"],
                    bs_rows(b_list, "近三日无 B 买点"))
    s_sec = section("S 卖点 · 当日/近三日", "#d63c9c", len(s_list),
                    ["代码", "最近S日期", "时点", "现价", "B后5日均收益", "B后5日均回撤", "B消失率"],
                    bs_rows(s_list, "近三日无 S 卖点"))
    w_sec = section("⚠ 近期消失的买卖点", "#f0a020", len(warnings),
                    ["代码", "类型", "消失节点", "检测于"],
                    warn_rows_html(warnings))

    return f"""<!DOCTYPE html>
<html lang="zh"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="margin:0;padding:0;background:#f4f6f9;">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#f4f6f9;padding:20px 0;">
    <tr><td align="center">
      <table role="presentation" width="640" cellpadding="0" cellspacing="0" style="max-width:640px;width:100%;background:#ffffff;border-radius:14px;overflow:hidden;border:1px solid #e6e9ef;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI','PingFang SC','Microsoft YaHei',sans-serif;">
        <tr><td style="padding:22px 24px 6px;">
          <div style="font-size:19px;font-weight:800;color:#0f172a;letter-spacing:.3px;">S1 买卖点扫描 · 每日速递</div>
          <div style="font-size:12px;color:#8a94a6;margin-top:4px;">数据截至 {meta['data_last']} · 生成于 {stamp} 美东 · 股票池 {meta['universe_n']} 只（成功 {meta['ok_n']}）</div>
        </td></tr>
        <tr><td style="padding:14px 24px 0;">
          <a href="{LIVE_URL}" style="display:inline-block;background:#2563eb;color:#ffffff;text-decoration:none;font-size:13px;font-weight:600;padding:9px 16px;border-radius:8px;">打开完整看板（可点开 K 线图）↗</a>
        </td></tr>
        {b_sec}
        {s_sec}
        {w_sec}
        <tr><td style="padding:20px 24px 24px;">
          <div style="border-top:1px solid #edf0f4;padding-top:12px;font-size:11px;color:#9aa3b2;line-height:1.6;">
            · 附件 dashboard.html 为离线完整版，双击打开可点代码弹出 K 线图（B/S 已标注）。<br>
            · 本工具复刻 “S1 Formula v34” 指标，<b>该算法会重绘</b>：历史买卖点会随新数据变动/消失，消失区即用于追踪。<br>
            · 抓取跳过的代码：{("、".join(meta["skipped"]) if meta["skipped"] else "无")}
          </div>
        </td></tr>
      </table>
    </td></tr>
  </table>
</body></html>"""


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def main():
    # Windows 控制台中文输出
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

    et = now_et()
    today_str = et.strftime("%Y-%m-%d")
    today = dt.date.fromisoformat(today_str)

    # 「本次扫描覆盖的美股交易日」：收盘(ET 16:00)后当晚算当天；次日凌晨(16点前)算昨天。
    # CI 每小时多枪触发时用它去重——同一个交易日的数据只真正扫一次。
    scan_day = et.date() if et.hour >= 16 else et.date() - dt.timedelta(days=1)
    scan_day_str = scan_day.isoformat()

    state = load_state()

    # CI 定时触发的两个自愈闸门（手动 dispatch / 本地跑不设 S1_SKIP_IF_DONE，不受影响）：
    #   1) 北京时间 8~21 点窗口之外不扫：GitHub cron 调度器经常延迟 7~16 小时才创建
    #      run，宁可这一天不更新，也不要凌晨给邮箱/看板来一发；
    #   2) 本交易日已成功扫过（state.scan_day 相同）→ 秒退跳过抓数据，workflow 后续
    #      的 commit / 部署 / 发邮件步骤按 skipped=true 输出整体跳过。
    if os.environ.get("S1_SKIP_IF_DONE") == "1":
        bj_hour = (dt.datetime.now(dt.timezone.utc).hour + 8) % 24
        if not (8 <= bj_hour < 21):
            print(f"⏰ 现在北京时间 {bj_hour} 点，在当日扫描窗口(8~21点)之外，本次跳过。", flush=True)
            _ci_output("skipped", "true")
            sys.exit(0)
        if state.get("scan_day") == scan_day_str:
            print(f"交易日 {scan_day_str} 已扫过（last_run={state.get('last_run')}），本次跳过。", flush=True)
            _ci_output("skipped", "true")
            sys.exit(0)

    tickers = load_universe()
    data = fetch_all(tickers)
    skipped = [t for t in tickers if t not in data]
    print(f"成功 {len(data)} / {len(tickers)}，跳过：{skipped}", flush=True)

    prev_tickers = state.get("tickers", {})

    # 抓取成功率过低（多半是限流/断网）时中止，避免用空快照覆盖历史、清掉消失记录
    if len(data) < max(1, len(tickers)) * 0.30:
        print(f"⚠ 仅抓到 {len(data)}/{len(tickers)}，疑似限流/断网。"
              f"保留上次的 state.json 与 dashboard.html，不做覆盖。", flush=True)
        sys.exit(2)

    new_tickers_state = {}
    b_list = []
    s_list = []
    ibe_list = []
    new_warnings = []
    data_last = ""
    chart_data = {}   # {ticker: {'bars':[...], 'markers':[...]}}
    computed = {}     # {ticker: cur}，缓存本次算好的信号，供 warning 补图
    usum = {}         # {ticker: 全池精简摘要}，供前端「自选股」用（有没有信号都收录）

    for t, df in data.items():
        try:
            # include_ibe=True：主循环每票只算一次，顺手把 IB/E 标签也算出来；
            # 画像 walk-forward 里那 ~440 次/票 的滚动重算保持默认（不重算 IB/E）。
            cur = compute_signals(df, include_ibe=True)
        except Exception as e:
            print(f"  {t} 计算失败: {e}", flush=True)
            continue

        dates = cur["dates"]
        if not dates:
            continue
        computed[t] = cur
        data_last = max(data_last, dates[-1])
        recent = set(dates[-RECENT_DAYS:])
        price = cur["closes"][-1]

        # 近三日 B / S 名单
        recent_b = [d for d in cur["b_dates"] if d in recent]
        recent_s = [d for d in cur["s_dates"] if d in recent]
        # 近三日 IB / E 痕迹（复盘标签，仅上榜展示，不进消失告警/快照）
        recent_ib = [d for d in cur.get("ib_dates", []) if d in recent]
        recent_e = [d for d in cur.get("e_dates", []) if d in recent]
        if recent_b:
            last_d = max(recent_b)
            b_list.append({
                "ticker": t, "last_date": last_d, "price": price,
                "recency": days_ago_label(last_d, dates),
                "recency_cls": "today" if last_d == dates[-1] else "recent",
                "sort": dates.index(last_d),
            })
        if recent_s:
            last_d = max(recent_s)
            s_list.append({
                "ticker": t, "last_date": last_d, "price": price,
                "recency": days_ago_label(last_d, dates),
                "recency_cls": "today" if last_d == dates[-1] else "recent",
                "sort": dates.index(last_d),
            })
        if recent_ib or recent_e:
            last_d = max(recent_ib + recent_e)
            ibe_list.append({
                "ticker": t, "last_date": last_d, "price": price,
                "recency": days_ago_label(last_d, dates),
                "recency_cls": "today" if last_d == dates[-1] else "recent",
                "sort": dates.index(last_d),
                "type": "IB+E" if (recent_ib and recent_e)
                        else ("IB" if recent_ib else "E"),
            })
        # 上榜股票（B / S / IB / E）额外保存画图数据
        if recent_b or recent_s or recent_ib or recent_e:
            chart_data[t] = build_chart_data(df, cur)

        # 消失检测
        tw = detect_disappearances(t, prev_tickers.get(t), cur, today_str)
        new_warnings.extend(tw)
        # 本次产生消失告警的股票也存图（方便直接看消失节点原本所在的 K 线）
        if tw and t not in chart_data:
            chart_data[t] = build_chart_data(df, cur)

        # 全池摘要（自选股用）：无论有无信号都记一条精简状态
        usum[t] = {
            "t": t,
            "p": round(float(price), 2),
            "lb": (max(cur["b_dates"]) if cur["b_dates"] else ""),
            "ls": (max(cur["s_dates"]) if cur["s_dates"] else ""),
            "ab": 1 if recent_b else 0,     # 近三日内有生效 B
            "as": 1 if recent_s else 0,     # 近三日内有生效 S
        }

        # 保存本次快照
        new_tickers_state[t] = {
            "b_dates": cur["b_dates"],
            "s_dates": cur["s_dates"],
            "run_date": today_str,
            "data_last": dates[-1],
        }

    # 新鲜度保护：若绝大多数股票没到达「最新交易日」，说明这次抓到的是旧帧
    # （yfinance 收盘后传播滞后 / 批量限流吃到缓存），跳过覆盖、保留上一份好数据，
    # 避免用半新不旧的快照污染页面（也省下后面昂贵的画像计算）。
    ld = [v["data_last"] for v in new_tickers_state.values() if v.get("data_last")]
    if ld:
        latest = max(ld)
        fresh_frac = sum(1 for d in ld if d == latest) / len(ld)
        if fresh_frac < 0.5:
            from collections import Counter
            print(f"⚠ 数据不新鲜：最新交易日 {latest} 仅 {fresh_frac*100:.1f}% 股票到达，"
                  f"多数停留在 {Counter(ld).most_common(3)}。疑似 yfinance 传播滞后/限流，"
                  f"跳过覆盖、保留上一份 state.json 与 dashboard.html。", flush=True)
            sys.exit(2)

    # 最新的排最前，其次按代码
    b_list.sort(key=lambda x: (-x["sort"], x["ticker"]))
    s_list.sort(key=lambda x: (-x["sort"], x["ticker"]))
    ibe_list.sort(key=lambda x: (-x["sort"], x["ticker"]))

    warnings = merge_warnings(state.get("warnings", []), new_warnings, today)
    # 展示排序：检测日新的在前，其次消失节点新的在前
    warnings.sort(key=lambda w: (w["detected_on"], w["bar_date"], w["ticker"]), reverse=True)

    # 为 warning 区里仍缺图的股票补图（含往日保留的旧告警，只要本次抓到了数据）
    for w in warnings:
        t = w["ticker"]
        if t not in chart_data and t in computed and t in data:
            chart_data[t] = build_chart_data(data[t], computed[t])

    # 上榜股票的历史画像（walk-forward 逐根重算，很耗时）：B榜→B画像、S榜→S画像。
    # 画像是 ~2 年历史统计、变化很慢，故缓存进 state["profiles"]，每天只增量补算
    # 「没算过的 + 已过期的」，单次「新算」上限 STATS_MAX_TICKERS 防 CI 超时；
    # 几天内 B 榜先补满、S 榜随后补齐。
    def _dedup(seq):
        s, out = set(), []
        for t in seq:
            if t not in s:
                s.add(t); out.append(t)
        return out
    b_tickers = _dedup(x["ticker"] for x in b_list)
    s_tickers = _dedup(x["ticker"] for x in s_list)

    prof = state.get("profiles", {})    # {t: {"B":stat|None, "S":stat|None, "asof":"YYYY-MM-DD"}}
    if state.get("profiles_ver") != PROFILE_VER:   # 画像口径变更→旧缓存作废，逐日重算
        print(f"画像结构版本 {state.get('profiles_ver')} → {PROFILE_VER}，清空旧缓存重算。", flush=True)
        prof = {}

    def _fresh(t):
        e = prof.get(t)
        try:
            return e and (today - dt.date.fromisoformat(e.get("asof", ""))).days < PROFILE_TTL_DAYS
        except Exception:
            return False

    want = [("B", t) for t in b_tickers] + [("S", t) for t in s_tickers]
    missing, staleq = [], []
    for side, t in want:
        e = prof.get(t)
        if not (e and side in e):
            missing.append((side, t))       # 该侧从没算过
        elif not _fresh(t):
            staleq.append((side, t))         # 算过但过期
    # 优先把 B 榜画像补满（S 靠后续每日缓存累积补齐）：B 缺失 → B 过期 → S 缺失 → S 过期。
    def _side(pairs, s):
        return [p for p in pairs if p[0] == s]
    todo = (_side(missing, "B") + _side(staleq, "B")
            + _side(missing, "S") + _side(staleq, "S"))

    budget = STATS_MAX_TICKERS
    done = 0
    print(f"上榜 B{len(b_tickers)}/S{len(s_tickers)}；画像待补 缺失{len(missing)}+过期{len(staleq)}，"
          f"本次新算上限 {budget}（其余用缓存）...", flush=True)
    for side, t in todo:
        if budget <= 0:
            break
        if t not in data or t not in computed:
            continue
        budget -= 1
        done += 1
        try:
            st = (b_symbol_stats(data[t], computed[t]["b_dates"]) if side == "B"
                  else s_symbol_stats(data[t], computed[t]["s_dates"]))
        except Exception as e:
            print(f"  {t} {side}画像计算失败: {e}", flush=True)
            st = None
        e = prof.setdefault(t, {})
        e[side] = st
        e["asof"] = today_str
    print(f"  本次实算 {done} 个画像，缓存共 {len(prof)} 只。", flush=True)

    # 渲染用画像从缓存取（本次新算 + 往日缓存），只取上榜且有值的
    bstats = {t: prof[t]["B"] for t in b_tickers if prof.get(t) and prof[t].get("B")}
    sstats = {t: prof[t]["S"] for t in s_tickers if prof.get(t) and prof[t].get("S")}

    # 缓存瘦身：丢弃「已不再上榜且很久没碰」的条目，防 state.json 无限膨胀
    onboard = set(b_tickers) | set(s_tickers)
    cutoff = PROFILE_TTL_DAYS * 3
    for t in list(prof.keys()):
        if t in onboard:
            continue
        try:
            if (today - dt.date.fromisoformat(prof[t].get("asof", ""))).days > cutoff:
                del prof[t]
        except Exception:
            del prof[t]

    # 历史消失点（幽灵）：把画像 walk 里「原生出现过但已被重绘抹掉」的 B/S 日期，
    # 落在缩略图窗口内、且当前已非真信号的，追加成灰色 marker（ghost=1）。
    for t, cd in chart_data.items():
        wtimes = {b["time"] for b in cd["bars"]}
        real = {(m["time"], m["side"]) for m in cd["markers"]}
        gh = []
        for side, stt in (("B", bstats.get(t)), ("S", sstats.get(t))):
            if not stt:
                continue
            for d in stt.get("ghosts", []):
                if d in wtimes and (d, side) not in real:
                    gh.append({"time": d, "side": side, "ghost": 1})
        if gh:
            cd["markers"] = sorted(cd["markers"] + gh, key=lambda m: m["time"])

    # B 榜排序：先按新近度（今日出现的排最前），同一最近日期内再按「剔除一日闪现后的
    # 5 日胜率」倒序；无画像/样本不足的排该日期组末尾。稳定排序保留同键的代码序。
    def _b_wr(x):
        e = bstats.get(x["ticker"])
        return e.get("win_rate") if e else None
    b_list.sort(key=lambda x: (x["sort"], _b_wr(x) is not None,
                               _b_wr(x) if _b_wr(x) is not None else 0.0),
                reverse=True)

    # 重绘率统计：把「昨日→今日」这一步的信号存活情况累积进 state（云端逐日累积，供 dashboard 展示）。
    # 用 prev_run < today 作闸：同一天重复跑（如手动 dispatch 多次）不会重复计入。
    prev_run = next((v.get("run_date") for v in prev_tickers.values() if v.get("run_date")), None)
    rstats = state.get("repaint_stats") or {"buckets": {}, "transitions": 0, "since": None, "updated": None}
    if prev_run and prev_run < today_str:
        day_t = tally_repaint(prev_tickers, new_tickers_state)
        if day_t:
            for b, (tot, gone) in day_t.items():
                cur = rstats["buckets"].get(b, [0, 0])
                rstats["buckets"][b] = [cur[0] + tot, cur[1] + gone]
            rstats["transitions"] = rstats.get("transitions", 0) + 1
            rstats["since"] = rstats.get("since") or prev_run
            rstats["updated"] = today_str

    meta = {
        "run_et": et,
        "data_last": data_last or "-",
        "universe_n": len(tickers),
        "ok_n": len(data),
        "skipped": skipped,
        "lwc_lib": load_lwc_lib(),
        "repaint_stats": rstats,
    }
    html = render_html(b_list, s_list, ibe_list, warnings, meta, chart_data, bstats, sstats, usum)
    with open(OUTPUT_HTML, "w", encoding="utf-8") as f:
        f.write(html)

    # 更新状态（scan_day：本次成功覆盖的交易日，是次日多枪触发去重闸门的依据）
    state["last_run"] = et.strftime("%Y-%m-%d %H:%M ET")
    state["scan_day"] = scan_day_str
    state["tickers"] = new_tickers_state
    state["warnings"] = warnings
    state["repaint_stats"] = rstats
    state["profiles"] = prof
    state["profiles_ver"] = PROFILE_VER
    save_state(state)

    # 邮件正文 + 主题（供 CI 发信；本地跑也会生成，无害）
    with open(EMAIL_HTML, "w", encoding="utf-8") as f:
        f.write(render_email(b_list, s_list, warnings, meta, bstats))
    # 主题用「交易日」而不是 ET 当天日期：凌晨补扫时两者差一天，交易日才和邮件内容对得上
    subject = f"S1 扫描 {scan_day_str} · B{len(b_list)} / S{len(s_list)} / 消失{len(warnings)}"
    with open(EMAIL_SUBJECT, "w", encoding="utf-8") as f:
        f.write(subject)

    print(f"完成：B {len(b_list)} 只 / S {len(s_list)} 只 / IB·E {len(ibe_list)} 只 / 消失告警 {len(warnings)} 条", flush=True)
    print(f"已生成 {OUTPUT_HTML}", flush=True)


if __name__ == "__main__":
    main()
