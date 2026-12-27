"""StockAI 台股雲端版（Streamlit 畫面）。計算與資料下載在 stockai_core.py。"""
import re

import pandas as pd
import plotly.graph_objects as go
import streamlit as st
from plotly.subplots import make_subplots

import stockai_core as core

st.set_page_config(page_title="StockAI 台股雲端版", page_icon="📈", layout="wide")

UP, DOWN = "#e0454f", "#16a37b"  # 台股慣例：紅漲綠跌
MA_COLORS = {"ma5": "#f0a020", "ma20": "#2f8fe0", "ma60": "#9a5fe0", "ma240": "#e0609a"}
MARKETS = {"全部": "全部", "上市": "TW", "上櫃": "TWO"}
PAGES = ["市場總覽", "個股分析", "條件選股", "09:30 強勢股", "三大法人", "類股輪動", "盤後定價", "買盤評分回測", "美股大盤", "VIX 燈號", "資料與說明"]
DEFAULT_CODES = "2330, 2317, 2454, 3037, 3189, 0050, 6488.TWO"


# 不可用 cache_resource 包住：雲端更新程式後 core 會重新載入，必須再啟動一次。start() 本身會避免重複執行。
if not core.status["ready"]:
    with st.spinner("第一次啟動，正在載入歷史資料（約 1 分鐘）…"):
        core.start()
rev = core.status["revision"]


# 以資料版本為快取鍵：背景更新寫入新資料後會自動重算。
@st.cache_data(max_entries=1, show_spinner="計算全市場日線與週 KD…")
def snapshot(rev):
    return core.local20()


@st.cache_data(max_entries=1, show_spinner="計算法人與類股…")
def chips(rev):
    return core.after23()


@st.cache_data(max_entries=8, show_spinner="計算買盤評分…")
def buy(rev, n, market, lots, ratio):
    return core.buy28(n, market, lots, ratio)


@st.cache_data(max_entries=3, show_spinner="計算美股指標…")
def us(rev, period):
    return core.data30(period)


@st.cache_data(max_entries=1, show_spinner="計算 VIX 燈號…")
def vix(rev):
    return core.vix_report()


@st.cache_data(max_entries=8, show_spinner="回測中…")
def linkage(rev, code, signal, n, score):
    return core.test30(code, signal, n, score)


@st.cache_data(max_entries=40, ttl=1800, show_spinner="讀取個股…")
def stock(rev, code, period):
    return core.stock_bars(code, period)


@st.cache_data(max_entries=20, ttl=120, show_spinner="查詢開盤分線…")
def early(codes):
    return core.early_all(codes)


@st.cache_data(max_entries=1, show_spinner="壓縮中…")
def seed_zip(rev):
    return core.export_seed()


def ask_update(days=20):
    if core.request_update(days):
        st.toast("已開始在背景更新，完成後按左側「重新整理」。")
    else:
        st.toast("正在更新或 15 分鐘內已更新過，請稍後再試。")


@st.cache_data(max_entries=1)
def names(rev):
    return core.names()


def pct(x):
    return "—" if x is None else f"{x:+.2f}%"


def num(x, d=2):
    return "—" if x is None else f"{x:,.{d}f}"


def table(rows, signed=(), key=None, height=520, **config):
    """顯示表格並附 CSV 下載；signed 欄位以紅漲綠跌上色。"""
    df = pd.DataFrame(rows)
    if df.empty:
        st.info("目前沒有符合的資料。")
        return
    df = df.dropna(axis=1, how="all")  # 整欄沒資料就不顯示，例如尚無次日行情
    signed = [c for c in signed if c in df]
    for c in df.columns:
        if df[c].dtype == object and c in signed:
            df[c] = pd.to_numeric(df[c])
    digits = {c: st.column_config.NumberColumn(format="%.2f") for c in df.select_dtypes("float").columns}
    shown = df
    # Styler 對大表格很慢，只在前 500 列上色。
    if len(df) > 500:
        st.caption(f"共 {len(df):,} 筆，畫面顯示前 500 筆，下載檔含全部。")
        shown = df.head(500)
    view = shown.style.map(lambda v: "" if pd.isna(v) or v == 0 else f"color:{UP if v > 0 else DOWN}", subset=signed) if signed else shown
    st.dataframe(view, hide_index=True, width="stretch", height=min(height, 38 + 35 * len(shown)), column_config={**digits, **config})
    st.download_button("下載 CSV", df.to_csv(index=False).encode("utf-8-sig"), f"StockAI_{key}.csv", "text/csv", key=f"csv_{key}")


def chart(bars, tech, title):
    """K 線＋均線＋副圖。橫軸用類別，休市日不留空白。"""
    x = [b["d"] for b in bars]

    def col(k):
        return [b.get(k) for b in bars]
    has_volume = any(b.get("v") for b in bars)
    n = 3 if has_volume else 2
    fig = make_subplots(rows=n, cols=1, shared_xaxes=True, vertical_spacing=.03, row_heights=[.6, .15, .25] if n == 3 else [.7, .3])
    fig.add_trace(go.Candlestick(x=x, open=col("o"), high=col("h"), low=col("l"), close=col("c"), name="K 線", showlegend=False,
                                 increasing=dict(line_color=UP, fillcolor=UP), decreasing=dict(line_color=DOWN, fillcolor=DOWN)), 1, 1)
    for k, color in MA_COLORS.items():
        if any(v is not None for v in col(k)):
            fig.add_trace(go.Scatter(x=x, y=col(k), name=k.upper(), line=dict(width=1.4, color=color)), 1, 1)
    if has_volume:
        fig.add_trace(go.Bar(x=x, y=[(b.get("v") or 0) / 1000 for b in bars], name="成交量（張）", showlegend=False,
                             marker_color=[UP if b["c"] >= b["o"] else DOWN for b in bars]), 2, 1)
    series = {"KD": [("k", "K"), ("slow", "D")], "MACD": [("dif", "DIF"), ("dea", "DEA")], "RSI": [("rsi", "RSI 14")]}[tech]
    if tech == "MACD":
        fig.add_trace(go.Bar(x=x, y=col("hist"), name="柱狀體", showlegend=False,
                             marker_color=[UP if (v or 0) > 0 else DOWN for v in col("hist")]), n, 1)
    else:
        for y in (20, 80):
            fig.add_hline(y=y, line=dict(width=1, dash="dot", color="gray"), row=n, col=1)
    for (k, label), color in zip(series, ("#f0a020", "#2f8fe0")):
        fig.add_trace(go.Scatter(x=x, y=col(k), name=label, line=dict(width=1.4, color=color)), n, 1)
    fig.update_xaxes(type="category", nticks=8, rangeslider_visible=False)
    fig.update_layout(height=620, margin=dict(l=8, r=8, t=70, b=8), hovermode="x unified", title=dict(text=title, y=.98),
                      legend=dict(orientation="h", y=1.02, yanchor="bottom", x=0))
    st.plotly_chart(fig, key="chart_" + title)


def indicator_cards(a):
    for c, (label, value) in zip(st.columns(5), [
            ("趨勢", a["trend"]), ("KD · K / D", f"{num(a.get('k'))} / {num(a.get('slow'))}"),
            ("MACD · DIF / DEA", f"{num(a.get('dif'))} / {num(a.get('dea'))}"), ("RSI 14", num(a.get("rsi"))),
            ("箱底 / 箱頂", f"{num(a.get('bottom'))} / {num(a.get('top'))}")]):
        c.markdown(f"<small>{label}</small><br><b style='font-size:1.1rem'>{value}</b>", unsafe_allow_html=True)
    if a.get("square"):
        st.caption(f"下一平方價 N²：{num(a['square'], 0)}" + ("，已雙突破" if a.get("br") else "，已破箱頂" if a["c"] > a["top"] else ""))


def rate_cards(rows, keys):
    cols = st.columns(len(keys) + 1)
    cols[0].metric("有效筆數", len(rows))
    for c, (k, label) in zip(cols[1:], keys.items()):
        v = [r[k] for r in rows if r[k] is not None]
        c.metric(label, f"{100 * sum(x > 0 for x in v) / len(v):.1f}%" if v else "—", f"{sum(v) / len(v):+.2f}% 平均" if v else None,
                 delta_color="off")
    if 0 < len(rows) < 30:
        st.warning("樣本少於 30 筆，數字僅供參考。")


# ───────────── 各頁 ─────────────
def page_home():
    data = us(rev, "D")
    cols = st.columns(len(core.US30))
    for c, (code, name) in zip(cols, core.US30.items()):
        bars = data[code]
        if bars:
            a = bars[-1]
            c.metric(name, num(a["c"]), pct(a["pct"]), delta_color="inverse")
            if code == "^VIX" and vix(rev)["rows"]:
                v = vix(rev)["rows"][-1]
                c.caption(f"{v['d'][5:]} · {v['icon']} {v['label']} {v['score']} 分")
            else:
                c.caption(f"{a['d'][5:]} · {a['trend']}")
        else:
            c.metric(name, "—")
    rows = [r for r in snapshot(rev)["rows"] if r["pct"] is not None]
    st.subheader(f"台股收盤 · {core.latest_day() or '尚無資料'}")
    a, b, c, d = st.columns(4)
    a.metric("上漲", sum(r["pct"] > 0 for r in rows))
    b.metric("下跌", sum(r["pct"] < 0 for r in rows))
    c.metric("平盤", sum(r["pct"] == 0 for r in rows))
    d.metric("漲幅 9.5% 以上", sum(r["pct"] >= 9.5 for r in rows))

    def show(items):
        return [{"代號": r["code"], "名稱": r["name"], "收盤": r["last"], "漲跌%": r["pct"], "成交張": r["vol"] / 1000} for r in items]
    ranked = sorted(rows, key=lambda r: (-r["pct"], -r["vol"], r["code"]))
    t1, t2, t3, t4 = st.tabs(["盤後精選", "漲幅排行", "跌幅排行", "成交量排行"])
    with t1:
        st.caption("成交量 1,000 張以上且漲幅 2% 以上，取漲幅前 10 名（原版盤後篩選規則）。")
        table(show([r for r in ranked if r["vol"] >= 1_000_000 and r["pct"] >= 2][:10]), ["漲跌%"], "picks")
    with t2:
        table(show(ranked[:50]), ["漲跌%"], "gainers")
    with t3:
        table(show(ranked[::-1][:50]), ["漲跌%"], "losers")
    with t4:
        table(show(sorted(rows, key=lambda r: -r["vol"])[:50]), ["漲跌%"], "volume")


def page_stock():
    all_names = names(rev)
    a, b, c, d = st.columns([3, 1, 1, 1])
    options = list(all_names)
    code = a.selectbox("股票（可輸入代號或名稱搜尋）", options, index=options.index("2330.TW") if "2330.TW" in options else 0,
                       format_func=lambda k: f"{k.split('.')[0]} {all_names[k]}")
    period = {"日線": "D", "週線": "W", "月線": "M"}[b.selectbox("週期", ["日線", "週線", "月線"])]
    count = c.selectbox("顯示根數", [60, 120, 240], index=1)
    tech = d.selectbox("副圖", ["KD", "MACD", "RSI"])
    other = st.text_input("清單沒有的代號（例如 ETF：0050；上櫃請加 .TWO）").strip().upper()
    if other:
        code = other if "." in other else other + ".TW"
        if not re.fullmatch(r"\d{4,6}[A-Z]?\.TWO?", code):
            st.error("代號格式不正確，例如 0050 或 6488.TWO。")
            return
    try:
        bars = stock(rev, code, period) if code else []
    except Exception:
        bars = []
    if not bars:
        st.warning("查不到這檔股票的日線，可能是代號有誤，或 Yahoo 暫時限流，請稍後再試。")
        return
    x = bars[-1]
    title = f"{code.split('.')[0]} {all_names.get(code, '')}"
    p, q, r = st.columns(3)
    p.metric(f"{title} · {x['d']}", num(x["c"]), pct(x["pct"]), delta_color="inverse")
    q.metric("最高 / 最低", f"{num(x['h'])} / {num(x['l'])}")
    r.metric("成交張數", num(x["v"] / 1000, 0) if x.get("v") else "—")
    indicator_cards(x)
    chart(bars[-count:], tech, title)
    flows = core.stock_flows(code)
    if flows:
        st.subheader("三大法人買賣超（張）")
        table(flows, ["外資", "投信", "自營商", "合計"], "flows")


def page_screen():
    data = snapshot(rev)
    if not data["rows"]:
        st.info("尚無日線資料，請稍候背景更新。")
        return
    defaults = dict(s_market="全部", s_min=None, s_max=None, s_low=None, s_high=None, s_vol=None, s_slope="不限", s_ma=None, s_rsi=14,
                    s_floor=None, s_exclusive=False, s_ceil=None, s_stock="不限", s_sox="不限")
    for k, v in defaults.items():
        st.session_state.setdefault(k, v)

    def preset(four):
        st.session_state.update(defaults)
        if four:
            st.session_state.update(s_slope="兩項都成立", s_floor=50.0, s_exclusive=True, s_stock="本週黃金交叉", s_sox="本週黃金交叉")

    a, b, _ = st.columns([2, 1, 4])
    a.button("一鍵套用四條件", type="primary", on_click=preset, args=(True,), help="MA20 與扣抵雙升、RSI 14 大於 50、個股與費半週 KD 黃金交叉")
    b.button("清除條件", on_click=preset, args=(False,))
    kd = ["不限", "本週黃金交叉", "近 3 週黃金交叉", "K > D"]
    c = st.columns(6)
    c[0].selectbox("市場", list(MARKETS), key="s_market")
    c[1].number_input("最低價", min_value=0.0, key="s_min", placeholder="不限")
    c[2].number_input("最高價", min_value=0.0, key="s_max", placeholder="不限")
    c[3].number_input("最低漲跌%", key="s_low", placeholder="不限")
    c[4].number_input("最高漲跌%", key="s_high", placeholder="不限")
    c[5].number_input("最低成交張", min_value=0.0, key="s_vol", placeholder="不限")
    c = st.columns(4)
    c[0].selectbox("20 日均線與扣抵", ["不限", "只站上均線", "均線上彎", "扣抵價上升", "兩項都成立"], key="s_slope")
    c[1].selectbox("站上其他均線", [None] + [i for i in range(2, 31) if i != 20], key="s_ma", format_func=lambda i: "不限" if i is None else f"MA{i}")
    c[2].selectbox("個股週 KD", kd, key="s_stock")
    c[3].selectbox("費半週 KD", kd, key="s_sox")
    c = st.columns(4)
    c[0].number_input("RSI 週期", 2, 29, key="s_rsi")
    c[1].number_input("RSI 下限", 0.0, 100.0, key="s_floor", placeholder="不限")
    c[2].number_input("RSI 上限（含）", 0.0, 100.0, key="s_ceil", placeholder="不限")
    c[3].checkbox("下限採嚴格大於", key="s_exclusive")
    s = st.session_state
    p = dict(market=MARKETS[s.s_market], min=s.s_min, max=s.s_max, low=s.s_low, high=s.s_high, vol=s.s_vol, slope=s.s_slope, ma=s.s_ma,
             rsi=s.s_rsi, floor=s.s_floor, exclusive=s.s_exclusive, ceil=s.s_ceil, stock_kd=s.s_stock, sox_kd=s.s_sox)
    rows, steps = core.screen(data, p)
    sox = data["sox"]
    st.subheader(f"符合 {len(rows)} 檔 · {data['rows'][0]['date']}")
    if sox:
        st.caption(f"費半週 KD（{sox['date']}）：K {num(sox['k'])} / D {num(sox['d'])}，" +
                   ("本週黃金交叉" if sox["cross"] else "近 3 週曾黃金交叉" if sox["recent"] else "近 3 週無黃金交叉") + "。此條件全市場共用，未通過時結果為 0 檔。")
    table([{"代號": r["code"], "名稱": r["name"], "收盤": r["last"], "漲跌%": r["pct"], "成交張": r["vol"] / 1000, "MA20": r.get("ma20"),
            "RSI": r.get("rsi"), "週K": r["kd"] and r["kd"]["k"], "週D": r["kd"] and r["kd"]["d"]} for r in rows], ["漲跌%"], "screen")
    with st.expander("每一步的篩選結果"):
        st.dataframe(pd.DataFrame(steps), hide_index=True, width="stretch")
    st.caption("週 KD（9,3,3）按週五收盤結算。均線上彎：今日收盤高於 20 個交易日前。扣抵價上升：20 個交易日前收盤高於 21 個交易日前。")


def page_early():
    st.caption("Yahoo 最近交易日開盤六根 5 分 K，以 09:00 開盤到 09:30 的漲幅與累計成交量篩選。行情可能延遲，請核對日期。")
    with st.form("early"):
        text = st.text_input("掃描清單（最多 20 檔，上櫃請加 .TWO）", DEFAULT_CODES)
        a, b, c = st.columns(3)
        low = a.number_input("最低漲幅%", value=1.0)
        vol = b.number_input("最低成交張", min_value=0.0, value=0.0)
        above = c.checkbox("須高於 30 分鐘均價")
        go_ = st.form_submit_button("查詢", type="primary")
    if not go_:
        return
    codes = tuple(dict.fromkeys(c if "." in c else c + ".TW" for c in re.split(r"[，,\s]+", text.upper()) if c))
    if not 1 <= len(codes) <= 20 or not all(re.fullmatch(r"\d{4,6}[A-Z]?\.TWO?", c) for c in codes):
        st.error("請輸入 1 至 20 檔台股代號，上櫃請加 .TWO。")
        return
    rows = early(codes)
    good = [r for r in rows if "error" not in r and r["pct"] >= low and r["vol"] / 1000 >= vol and (not above or r["last"] > r["vw"])]
    bad = [r["code"] for r in rows if "error" in r]
    st.subheader(f"查詢 {len(codes)} 檔，符合 {len(good)} 檔")
    table([{"代號": r["code"], "名稱": names(rev).get(r["code"], ""), "日期": r["date"], "09:30 價": r["last"], "漲幅%": r["pct"],
            "成交張": r["vol"] / 1000, "均價": r["vw"]} for r in sorted(good, key=lambda r: -r["pct"])], ["漲幅%"], "early")
    if bad:
        st.caption("沒有完整開盤分線：" + "、".join(bad))


def page_flows():
    data = chips(rev)
    if not data["rows"]:
        st.info("尚無資料，請稍候背景更新。")
        return
    a, b, c, d = st.columns(4)
    market = MARKETS[a.selectbox("市場", list(MARKETS))]
    rows = [r for r in data["rows"] if market == "全部" or r["code"].endswith("." + market)]
    sector = b.selectbox("類股", ["全部"] + sorted({r["industry"] for r in rows if r["industry"]}))
    order = {"法人買超": "net", "法人賣超": "-net", "淨買占成交量": "pressure", "外資買超": "foreign", "投信買超": "trust", "自營商買超": "dealer",
             "近五日法人買超": "net5", "量比": "ratio", "收盤位置": "loc", "今日漲幅": "pct", "五日漲幅": "change5", "二十日漲幅": "change20"}
    key = order[c.selectbox("排序", list(order))]
    word = d.text_input("搜尋代號或名稱").strip().upper()
    have = [r for r in rows if r["net"] is not None]
    for col, (label, v) in zip(st.columns(4), [
            ("法人資料", f"{len(have)} / {len(rows)}"), ("淨買超", sum(r["net"] > 0 for r in have)), ("淨賣超", sum(r["net"] < 0 for r in have)),
            ("三方同買", sum(min(r["foreign"], r["trust"], r["dealer"]) > 0 for r in have))]):
        col.metric(label, v)
    if not have:
        st.info(f"{data['days'][0]} 的法人資料尚未公布或尚未取得，通常在傍晚後更新。")
    rows = [r for r in rows if sector in ("全部", r["industry"]) and word in (r["name"] + r["code"]).upper()]
    field, sign = key.lstrip("-"), 1 if key.startswith("-") else -1
    rows.sort(key=lambda r: (r[field] is None, sign * (r[field] or 0)))

    def lots(x):
        return None if x is None else x / 1000
    st.subheader(f"三大法人買賣超 · {data['days'][0]}")
    table([{"代號": r["code"], "名稱": r["name"], "類股": r["industry"], "收盤": r["c"], "漲跌%": r["pct"], "淨買占量%": r["pressure"],
            "法人淨張": lots(r["net"]), "外資": lots(r["foreign"]), "投信": lots(r["trust"]), "自營商": lots(r["dealer"]), "五日淨張": lots(r["net5"]),
            "量比": r["ratio"], "收盤位置%": r["loc"], "5日%": r["change5"], "20日%": r["change20"]} for r in rows],
          ["漲跌%", "淨買占量%", "法人淨張", "外資", "投信", "自營商", "五日淨張", "5日%", "20日%"], "chips")
    st.caption("單位為張。淨買占量＝法人淨買股數 ÷ 當日成交股數。缺資料顯示空白。")


def page_sectors():
    data = chips(rev)
    if not data["rows"]:
        st.info("尚無資料，請稍候背景更新。")
        return
    a, b, c = st.columns(3)
    t = a.radio("期間", [1, 5, 20], index=1, horizontal=True, format_func=lambda i: f"{i} 日")
    market = MARKETS[b.selectbox("市場", list(MARKETS))]
    order = c.selectbox("排序", ["比重增加最多", "比重減少最多", "報酬率最高", "當日法人買超最多"])
    rows = core.sectors([r for r in data["rows"] if market == "全部" or r["code"].endswith("." + market)], t)
    key, sign = {"比重增加最多": ("變化（百分點）", -1), "比重減少最多": ("變化（百分點）", 1), "報酬率最高": ("等權漲跌%", -1),
                 "當日法人買超最多": ("當日法人淨張", -1)}[order]
    rows.sort(key=lambda r: (r[key] is None, sign * (r[key] or 0)))
    for col, s in zip(st.columns(4), ["價漲增溫", "價跌增溫", "價漲降溫", "價跌降溫"]):
        col.metric(s, sum(r["價量狀態"] == s for r in rows))
    st.subheader(f"類股輪動 · {data['days'][0]}")
    table(rows, ["等權漲跌%", "變化（百分點）", "當日法人淨張"], "sectors")
    st.caption(f"近 {t} 日對比前 {t} 日。報酬採等權平均、未還原除權息。成交比重以收盤價 × 成交股數估算，增溫表示比重上升，不等於資金淨流入。")


def page_fixed():
    days = core.fixed_days()
    if not days:
        st.info("尚無盤後定價資料，請稍候背景更新。")
        return
    a, b, c = st.columns(3)
    day = a.selectbox("交易日", days)
    market = b.selectbox("市場", list(MARKETS))
    order = c.selectbox("排序", ["淨買餘占比%", "淨買餘張", "成交張"])
    rows = [r for r in core.fixed_rows(day) if market in ("全部", r["市場"])]
    rows.sort(key=lambda r: (r[order] is None, -(r[order] or 0)))
    st.subheader(f"盤後定價交易 · {day}")
    table(rows, ["淨買餘張", "淨買餘占比%"], "fixed")
    st.caption("14:00–14:30 盤後定價交易，以收盤價撮合。淨買餘＝未成交買張 − 未成交賣張，占比以當日總成交張數為分母。")


def page_buy():
    a, b, c, d = st.columns(4)
    n = a.selectbox("近期交易日", [5, 20, 60, 120], index=1)
    market = {"兩市": "all", "上市": "TW", "上櫃": "TWO"}[b.selectbox("市場", ["兩市", "上市", "上櫃"])]
    lots = c.number_input("最低買餘（張）", min_value=0.0, value=100.0)
    ratio = d.number_input("最低占比（%）", min_value=0.0, value=5.0)
    data = buy(rev, n, market, lots, ratio)
    rows, cov = data["rows"], data["coverage"]
    lacking = sorted({x["day"] for x in cov if not x["matched"]})
    if lacking:
        st.warning(f"所選期間有 {len(lacking)} 個交易日缺少盤後定價報表，統計只涵蓋已取得的日期。")
        if st.button("補抓所選期間", disabled=core.status["busy"]):
            ask_update(n + 2)
    settled = [r for r in rows if r["ret"] is not None]
    rate_cards(settled, {"ret": "隔日收盤上漲率", "gap": "隔日開高率", "intraday": "隔日開到收上漲率"})
    st.subheader("訊號明細")
    a, b = st.columns(2)
    mode = a.radio("範圍", ["最新訊號", "全部訊號", "已結算"], horizontal=True)
    least = b.selectbox("最低實得分", [0, 50, 60, 70, 80, 90])
    show = [r for r in rows if r["score"] >= least and (mode == "全部訊號" or (r["day"] == data["days"][0] if mode == "最新訊號" else r["ret"] is not None))]
    table([{"日期": r["day"], "市場": "上市" if r["m"] == "TW" else "上櫃", "代號": r["code"], "名稱": r["name"], "得分": r["score"], "可評滿分": r["cap"],
            "買餘張": r["buy"], "賣餘張": r["sell"], "淨買餘占比%": r["power"], "量倍數": r["multiple"], "收盤": r["close"], "下一交易日": r["next"],
            "跳空%": r["gap"], "隔日漲跌%": r["ret"], "隔日開收%": r["intraday"], "狀態": r["state"],
            **dict(zip(["占比分", "買餘分", "量能分", "突破分", "均價分", "連續分"], r["parts"]))} for r in show],
          ["跳空%", "隔日漲跌%", "隔日開收%"], "buy28")
    groups = {}
    for r in rows:
        groups.setdefault((r["cap"], r["band"]), []).append(r)
    lines = []
    for (cap, band), g in sorted(groups.items(), key=lambda x: (-x[0][0], -max(r["score"] for r in x[1]))):
        v = [r["ret"] for r in g if r["ret"] is not None]
        lines.append({"可評滿分": cap, "實得分組": band, "訊號": len(g), "已結算": len(v), "上漲率%": 100 * sum(x > 0 for x in v) / len(v) if v else None,
                      "平均漲跌%": sum(v) / len(v) if v else None, "提示": "樣本少" if len(v) < 30 else ""})
    with st.expander("強度分組統計"):
        table(lines, ["平均漲跌%"], "groups")
    with st.expander("六項配分說明"):
        st.markdown("""
1. 淨買餘占比達 5、10、20、30、50%，各加 5 分（滿分 25）
2. 買餘達 100、500、1,000 張，各加 5 分（15）
3. 當日量達前五日均量 1.2、1.5、2 倍，各加 5 分（15）
4. 收盤突破前 20 個交易日最高價（20）
5. 收盤高於當日均價（10）
6. 含當日連續三個交易日都符合條件（15）

缺資料的項目不列入「可評滿分」。每筆等權，未扣交易成本與滑價，也未模擬漲停買不到的情況。分數不是機率。""")
    with st.expander("每日資料覆蓋"):
        table([{"交易日": x["day"], "市場": x["m"], "日線檔數": x["total"], "盤後對上": x["matched"], "可計算": x["eligible"], "訊號": x["signals"]} for x in cov], key="cov")


def page_us():
    a, b, c, d = st.columns(4)
    code = a.selectbox("指數", list(core.US30), format_func=core.US30.get)
    period = {"日線": "D", "週線": "W", "月線": "M"}[b.selectbox("週期", ["日線", "週線", "月線"])]
    count = c.selectbox("顯示根數", [30, 60, 120, 240], index=1)
    tech = d.selectbox("副圖", ["KD", "MACD", "RSI"])
    bars = us(rev, period)[code]
    if not bars:
        st.info("尚無行情，請稍候背景更新。")
        return
    x = bars[-1]
    st.metric(f"{core.US30[code]} · {x['d']}", num(x["c"]), pct(x["pct"]), delta_color="inverse")
    indicator_cards(x)
    chart(bars[-count:], tech, core.US30[code])
    st.subheader("美股收盤 → 下一個台股交易日")
    signals = {"美股指數上漲": "up", "美股指數下跌": "down", "日線多頭": "bull", "日線空頭": "bear", "日線 N² 雙突破": "box", "不限漲跌": "all"}
    a, b, c, d = st.columns(4)
    target = a.selectbox("回測對象", ["盤後評分入選股", "台灣加權指數"])
    signal = signals[b.selectbox("美股日線條件", list(signals))]
    n = c.selectbox("台股近幾日", [20, 60, 120])
    score = d.selectbox("最低實得分", [0, 50, 60, 70, 80, 90], index=3, disabled=target == "台灣加權指數")
    r = linkage(rev, code, signal, n, score)
    stocks = target == "盤後評分入選股"
    rows = r["stocks"] if stocks else r["index"]
    if stocks:
        st.caption(f"符合美股條件 {r['matched']} 日，其中有盤後定價報表 {r['covered']} 日。")
    rate_cards(rows, {"gap": "開高率", "ret": "收盤上漲率", "oc": "開到收上漲率"})
    table([{"美股日": x["us"], "指數漲跌%": x["pct"], "台股前日": x["prior"], "台股日": x["day"],
            **({"股票": x["stock"], "得分/可評": x["points"]} if stocks else {}), "開高低%": x["gap"], "收盤漲跌%": x["ret"], "開到收%": x["oc"]} for x in rows],
          ["指數漲跌%", "開高低%", "收盤漲跌%", "開到收%"], "linkage")


def page_vix():
    data = vix(rev)
    if not data["rows"]:
        st.info("VIX 歷史資料不足一年，請稍候背景更新。")
        return
    x = data["rows"][-1]
    a, b, c, d = st.columns(4)
    a.metric(f"燈號 · {x['d']}", f"{x['icon']} {x['label']}")
    b.metric("恐慌分數（0–100）", x["score"], f"{x['score'] - data['rows'][-2]['score']:+d} 分", delta_color="inverse")
    c.metric("VIX 收盤", num(x["c"]))
    d.metric("五日變化", pct(x["change"]))
    st.progress(min(x["score"], 100) / 100)
    st.caption("🟢 平靜 0–24　🟡 留意 25–44　🟠 警戒 45–64　🔴 恐慌 65–100")
    st.dataframe(pd.DataFrame([
        {"項目": "VIX 水準", "目前": num(x["c"]), "得分": round(x["level"], 1), "滿分": 60},
        {"項目": "近一年位階", "目前": f"{x['rank']:.0f}%", "得分": round(x["rank_pts"], 1), "滿分": 20},
        {"項目": "五日急升", "目前": pct(x["change"]), "得分": round(x["surge"], 1), "滿分": 20}]), hide_index=True, width="stretch")
    n = {"半年": 126, "一年": 252, "三年": 756, "全部": len(data["rows"])}[st.radio("走勢期間", ["半年", "一年", "三年", "全部"], index=1, horizontal=True)]
    rows = data["rows"][-n:]
    days = [r["d"] for r in rows]
    fig = make_subplots(rows=2, cols=1, shared_xaxes=True, vertical_spacing=.08, subplot_titles=["VIX 收盤", "恐慌分數"])
    fig.add_trace(go.Scatter(x=days, y=[r["c"] for r in rows], name="VIX", line=dict(width=1.5, color="#2f8fe0")), 1, 1)
    fig.add_trace(go.Scatter(x=days, y=[r["score"] for r in rows], name="分數", line=dict(width=1.5, color="#555c66")), 2, 1)
    for low, high, color in ((0, 25, "#16a37b"), (25, 45, "#e8c020"), (45, 65, "#f08020"), (65, 100, "#e0454f")):
        fig.add_hrect(y0=low, y1=high, fillcolor=color, opacity=.18, line_width=0, row=2, col=1)
    fig.update_yaxes(range=[0, 100], row=2, col=1)
    fig.update_layout(height=520, showlegend=False, hovermode="x unified", margin=dict(l=8, r=8, t=40, b=8))
    st.plotly_chart(fig, key="chart_vix")
    st.subheader("各燈號之後，加權指數的表現")
    table(data["stats"], ["隔日平均%", "20日平均%", "20日最差%"], "vix")
    st.caption(f"自 {data['since']} 起。隔日：VIX 收盤後第一個台股交易日的漲跌。20 日：從前一個台股收盤起算 20 個交易日，期間互相重疊，"
               "有效樣本比日數少很多。")
    with st.expander("評分方式"):
        st.markdown("""
- **VIX 水準（60 分）**：12 以下 0 分、15 為 15 分、20 為 30 分、30 為 50 分、40 以上 60 分，中間按比例計算
- **近一年位階（20 分）**：目前數值高於或等於過去 252 個交易日中多少比例的日子
- **五日急升（20 分）**：五個交易日上漲 50% 以上得滿分，下跌為 0 分

門檻是自訂的經驗值，不是官方標準。燈號反映美股的恐慌程度，不是買賣訊號。""")


def page_about():
    st.subheader("資料狀態")
    s = core.status
    st.write(f"台股日線截至 **{core.latest_day() or '—'}**。{s['note']}，最近檢查 {s['checked'] or '—'}。")
    if s["errors"]:
        with st.expander(f"有 {len(s['errors'])} 項未更新"):
            st.write(s["errors"])
    if st.button("立即檢查更新", disabled=s["busy"]):
        ask_update()
    st.markdown("""
**自動更新**：網站醒著時每 15 分鐘檢查一次，自動補上缺少的交易日。當日日線約 15:00 後、法人資料約傍晚後取得。

**資料包**：免費主機重新啟動後，網站會從 `stockai_seed.zip` 的日期開始補到最新。建議每一兩個月下載新的資料包，放到 GitHub 取代舊檔，啟動會比較快。""")
    if st.button("產生最新資料包", disabled=s["busy"]):
        st.session_state.seed = True
    if st.session_state.get("seed") and not s["busy"]:
        st.download_button("下載 stockai_seed.zip", seed_zip(rev), "stockai_seed.zip", "application/zip")
    st.markdown("""
**資料來源**：臺灣證券交易所、證券櫃檯買賣中心、Yahoo Finance、FinMind（備援）。價格未還原除權息。

本網站為個人研究工具，內容不是投資建議，回測結果不代表未來績效。""")


with st.sidebar:
    st.title("📈 StockAI 台股")
    page = st.radio("功能", PAGES, label_visibility="collapsed")
    st.divider()
    st.caption(f"日線截至 {core.latest_day() or '—'}")
    st.caption(("⏳ " if core.status["busy"] else "") + core.status["note"])
    st.button("重新整理", width="stretch")
    st.caption("研究用途，非投資建議")

st.header(page)
dict(zip(PAGES, [page_home, page_stock, page_screen, page_early, page_flows, page_sectors, page_fixed, page_buy, page_us, page_vix, page_about]))[page]()
