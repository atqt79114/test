import logging
import smtplib
import time
from datetime import datetime, timedelta
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from io import StringIO
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import gspread
import httpx
import pandas as pd
import requests
import streamlit as st
import urllib3
import yfinance as yf
from google.oauth2.service_account import Credentials

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
logging.basicConfig(level=logging.INFO)
log = logging.getLogger("tw_screener")

# -------------------------------------------------
# 可調參數（要改策略門檻，改這裡就好，掃描與回測會一起生效）
# -------------------------------------------------
TZ              = ZoneInfo("Asia/Taipei")
HISTORY_DAYS    = 365 * 3 + 30   # 抓約 3 年，24 個月回測才夠用
MIN_BARS        = 125            # 至少要有 120MA
RR_RATIO        = 2.0            # 風報比 1:2
RR_CAP          = 0.12           # 停利上限 +12%
FEE_RATE        = 0.001425       # 手續費（單邊，未折扣）
TAX_RATE        = 0.003          # 證交稅（賣出）
MIN_TRADES      = 20             # 回測少於此筆數標示「樣本不足」
PULLBACK_WINDOW = 10             # 回後買上漲：回檔觀察天數


def now_tw():
    return datetime.now(TZ)


def today_tw():
    return now_tw().date()



# -------------------------------------------------
# 頁面設定
# -------------------------------------------------
st.set_page_config(page_title="台股潛伏策略篩選器", layout="wide")

# -------------------------------------------------
# Google OAuth 登入
# -------------------------------------------------
_CLIENT_ID     = st.secrets["GOOGLE_CLIENT_ID"]
_CLIENT_SECRET = st.secrets["GOOGLE_CLIENT_SECRET"]
_REDIRECT_URI  = "https://2sv2r89tp93nexxafg9gdm.streamlit.app/"
_AUTH_URL      = "https://accounts.google.com/o/oauth2/v2/auth"
_TOKEN_URL     = "https://oauth2.googleapis.com/token"
_USERINFO_URL  = "https://www.googleapis.com/oauth2/v3/userinfo"
_SCOPE         = "openid email profile"


def build_auth_url():
    params = {
        "client_id": _CLIENT_ID,
        "redirect_uri": _REDIRECT_URI,
        "response_type": "code",
        "scope": _SCOPE,
        "access_type": "offline",
        "prompt": "select_account",
    }
    return f"{_AUTH_URL}?{urlencode(params)}"


def exchange_code_for_token(code):
    resp = httpx.post(_TOKEN_URL, data={
        "code": code,
        "client_id": _CLIENT_ID,
        "client_secret": _CLIENT_SECRET,
        "redirect_uri": _REDIRECT_URI,
        "grant_type": "authorization_code",
    }, timeout=20)
    return resp.json()


def get_user_info(access_token):
    resp = httpx.get(_USERINFO_URL, headers={"Authorization": f"Bearer {access_token}"}, timeout=20)
    return resp.json()


params = st.query_params
if "code" in params and "user_info" not in st.session_state:
    token_data = exchange_code_for_token(params["code"])
    if "access_token" in token_data:
        st.session_state["user_info"] = get_user_info(token_data["access_token"])
        st.session_state["connected"] = True
        st.query_params.clear()
        st.rerun()
    else:
        st.error(f"登入失敗：{token_data.get('error_description', token_data)}")
        st.stop()

if not st.session_state.get("connected"):
    st.title("台股潛伏/糾結策略篩選器")
    st.markdown("### 請先登入以使用完整功能（含個人庫存）")
    st.link_button("使用 Google 帳號登入（新視窗）", build_auth_url(), type="primary")
    st.info("登入完成後，請直接使用新開的視窗；這個視窗可以關閉。重新整理（F5）會需要再登入一次。")
    st.stop()

user_email = st.session_state["user_info"].get("email")
user_name  = st.session_state["user_info"].get("name", "使用者")
if not user_email:
    st.session_state.clear()
    st.error("讀不到登入帳號的 email，請重新整理後再登入一次。")
    st.stop()

# -------------------------------------------------
# Google Sheets
# -------------------------------------------------
PORTFOLIO_COLS = [
    "買入日期", "代號", "名稱", "族群", "策略",
    "買入價", "成本總額(元)", "張數", "停損價", "停利價", "備註",
]



@st.cache_resource
def get_gspread_client():
    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive"
    ]
    creds = Credentials.from_service_account_info(
        st.secrets["gcp_service_account"],
        scopes=scopes
    )
    return gspread.authorize(creds)


def get_or_create_user_sheet(gc, spreadsheet_id, email):
    sh = gc.open_by_key(spreadsheet_id)
    sheet_title = email[:50].replace("@", "_at_").replace(".", "_")
    try:
        ws = sh.worksheet(sheet_title)
    except gspread.exceptions.WorksheetNotFound:
        ws = sh.add_worksheet(title=sheet_title, rows=1000, cols=12)
        ws.append_row(PORTFOLIO_COLS)
    return ws


def read_portfolio(ws):
    """直接讀 Google Sheets，不經快取。"""
    records = ws.get_all_records()
    if not records:
        return pd.DataFrame(columns=PORTFOLIO_COLS)
    return pd.DataFrame(records)


@st.cache_data(ttl=60, show_spinner=False)
def load_portfolio(_ws, sheet_title):
    """快取 60 秒，避免每次點擊都重讀；寫入後會主動清除。"""
    return read_portfolio(_ws)


def append_to_portfolio(ws, row):
    ws.append_row([row.get(c, "") for c in PORTFOLIO_COLS])
    load_portfolio.clear()


def delete_portfolio_row(ws, row_index, expected):
    """刪除前重讀一次，確認該列仍是畫面上看到的那一筆，避免刪錯。"""
    load_portfolio.clear()
    current = read_portfolio(ws)
    if row_index >= len(current):
        return False
    actual = current.iloc[row_index]
    if any(str(actual.get(c, "")) != str(expected.get(c, "")) for c in PORTFOLIO_COLS):
        return False
    ws.delete_rows(row_index + 2)
    return True


if "portfolio_ws" not in st.session_state:
    try:
        gc = get_gspread_client()
        st.session_state["portfolio_ws"] = get_or_create_user_sheet(
            gc, st.secrets["SPREADSHEET_ID"], user_email
        )
    except Exception as e:
        log.exception("Google Sheets 連線失敗")
        st.error(f"Google Sheets 連線失敗：{e}")
        st.stop()

portfolio_ws = st.session_state["portfolio_ws"]
try:
    df_port = load_portfolio(portfolio_ws, portfolio_ws.title)
except Exception as e:
    log.exception("讀取庫存失敗")
    st.error(f"讀取庫存失敗（可能是 Google Sheets 流量限制，請一分鐘後再試）：{e}")
    st.stop()

# -------------------------------------------------
# 📧 Gmail 寄信 + 停損停利檢查
# -------------------------------------------------
def send_alert_email(to_email, subject, html_body):
    try:
        sender   = st.secrets["GMAIL_SENDER"]
        password = st.secrets["GMAIL_APP_PASSWORD"]
        msg = MIMEMultipart("alternative")
        msg["Subject"] = subject
        msg["From"]    = sender
        msg["To"]      = to_email
        msg.attach(MIMEText(html_body, "html", "utf-8"))
        with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
            server.login(sender, password)
            server.sendmail(sender, to_email, msg.as_string())
        return True
    except Exception as e:
        log.exception("寄信失敗")
        st.warning(f"寄信失敗：{e}")
        return False


def get_latest_price(ticker):
    try:
        hist = yf.Ticker(str(ticker)).history(period="5d", auto_adjust=False)
        closes = hist["Close"].dropna() if "Close" in hist.columns else pd.Series(dtype=float)
        if not closes.empty:
            return round(float(closes.iloc[-1]), 2)
    except Exception:
        log.exception("抓取現價失敗：%s", ticker)
    return None


def get_latest_prices(tickers):
    return {t: get_latest_price(t) for t in dict.fromkeys(tickers)}


def to_price(value):
    """把試算表的價格轉成數字；空白、0、無法辨識的內容都視為未設定。"""
    try:
        price = float(str(value).replace(",", "").strip())
        return price if price > 0 else None
    except ValueError:
        return None


def check_and_alert(df, to_email):
    """回傳 (觸發清單, 是否寄信成功, 抓不到價格的代號)"""
    items = []
    for _, row in df.iterrows():
        sl, tp = to_price(row.get("停損價", "")), to_price(row.get("停利價", ""))
        if sl or tp:
            items.append((str(row.get("代號", "")).strip(), str(row.get("名稱", "")), sl, tp))

    prices  = get_latest_prices(t for t, *_ in items)
    missing = [t for t, p in prices.items() if p is None]

    triggered = []
    for ticker, name, sl, tp in items:
        price = prices[ticker]
        if price is None:
            continue
        hit_type = None
        if sl and price <= sl:
            hit_type = "🔴 停損觸發"
        elif tp and price >= tp:
            hit_type = "🟢 停利觸發"
        if hit_type:
            triggered.append({"代號": ticker, "名稱": name, "現價": price,
                              "停損價": sl, "停利價": tp, "類型": hit_type})

    sent = False
    if triggered:
        rows_html = "".join([
            f"<tr>"
            f"<td style='padding:8px;border:1px solid #ddd'>{t['類型']}</td>"
            f"<td style='padding:8px;border:1px solid #ddd'>{t['代號']} {t['名稱']}</td>"
            f"<td style='padding:8px;border:1px solid #ddd'><b>{t['現價']}</b></td>"
            f"<td style='padding:8px;border:1px solid #ddd'>{t['停損價'] or '—'}</td>"
            f"<td style='padding:8px;border:1px solid #ddd'>{t['停利價'] or '—'}</td>"
            f"</tr>"
            for t in triggered
        ])
        html_body = (
            "<html><body><h2>📊 台股庫存價格警示</h2>"
            "<p>以下持股已觸發停損或停利條件，請留意：</p>"
            "<table style='border-collapse:collapse;width:100%;font-family:sans-serif'>"
            "<tr style='background:#f0f0f0'>"
            "<th style='padding:8px;border:1px solid #ddd'>類型</th>"
            "<th style='padding:8px;border:1px solid #ddd'>股票</th>"
            "<th style='padding:8px;border:1px solid #ddd'>現價</th>"
            "<th style='padding:8px;border:1px solid #ddd'>停損價</th>"
            "<th style='padding:8px;border:1px solid #ddd'>停利價</th>"
            f"</tr>{rows_html}</table>"
            "<br><p style='color:gray;font-size:12px'>此信由台股潛伏策略篩選器自動發送，請勿回覆。</p>"
            "</body></html>"
        )
        sent = send_alert_email(
            to_email, f"台股庫存警示：{len(triggered)} 筆觸發（{today_tw()}）", html_body
        )
    return triggered, sent, missing


# -------------------------------------------------
# 頁面標題
# -------------------------------------------------
col_title, col_user = st.columns([5, 1])
with col_title:
    st.title("💤 台股潛伏/糾結策略篩選器 (進階版)")
with col_user:
    st.markdown(f"**👤 {user_name}**")
    if st.button("登出"):
        st.session_state.clear()
        st.rerun()

if "flash" in st.session_state:          # 新增/刪除後的提示，重新整理畫面後仍會顯示
    st.toast(st.session_state.pop("flash"))

st.markdown("""
---
### ⚠️ 免責聲明：市場沒有 100% 穩贏的策略
**所有篩選結果僅供技術分析參考，不代表買賣建議。請務必搭配基本面與籌碼面判斷。**
""")

with st.expander("🧠 停利與回測邏輯說明"):
    st.markdown("""
- **停利**：1:2 風報比，上限 +12%。例：現價 100、停損 97（風險 3 元）→ 停利 = min(106, 112) = 106
- **布林突破**的停損是布林中軌
- **回測進場**：訊號隔天開盤買進；隔天開盤已低於停損或高於停利則放棄
- **回測出場**：盤中碰到停損或停利即出場；同一天兩者都碰到，保守算停損；跳空則以開盤價成交
- **回測成本**：已扣買賣手續費 0.1425% ×2 與證交稅 0.3%
- **期末未平倉**：以最後收盤價計入損益
- 價格採還原權息，避免除息缺口被誤判為下跌
""")

# -------------------------------------------------
# 市場清單（名稱、產業、成交量）
# -------------------------------------------------
HEADERS = {"User-Agent": "Mozilla/5.0"}


def get_chip_link(ticker):
    return f"https://tw.stock.yahoo.com/quote/{ticker.split('.')[0]}/institutional-trading"


@st.cache_data(ttl=86400, show_spinner=False)
def fetch_market_list(mode):
    """mode 2=上市, 4=上櫃。失敗會丟出例外，因此空清單不會被快取。"""
    suffix = {"2": ".TW", "4": ".TWO"}[mode]
    r = requests.get(f"https://isin.twse.com.tw/isin/C_public.jsp?strMode={mode}",
                     headers=HEADERS, verify=False, timeout=30)
    r.raise_for_status()
    df = pd.read_html(StringIO(r.text))[0]
    stocks = {}
    for code_name, industry in zip(df[0], df[4]):     # 第 0 欄=代號及名稱，第 4 欄=產業別
        parts = str(code_name).split()
        if len(parts) >= 2 and parts[0].isdigit() and len(parts[0]) == 4:
            stocks[f"{parts[0]}{suffix}"] = {
                "name": parts[1],
                "industry": industry if isinstance(industry, str) and industry.strip() else "—",
            }
    if not stocks:
        raise RuntimeError("清單是空的，來源網頁格式可能已變更")
    return stocks


@st.cache_data(ttl=3600, show_spinner=False)
def fetch_volumes(market):
    """最近一個交易日的成交量（股），只用來決定掃描順序。"""
    url, code_key, vol_key, suffix = {
        "上市": ("https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL",
                 "Code", "TradeVolume", ".TW"),
        "上櫃": ("https://www.tpex.org.tw/openapi/v1/tpex_mainboard_quotes",
                 "SecuritiesCompanyCode", "TradingShares", ".TWO"),
    }[market]
    r = requests.get(url, headers=HEADERS, verify=False, timeout=20)
    r.raise_for_status()
    volumes = {}
    for item in r.json():
        volume = pd.to_numeric(str(item.get(vol_key, "")).replace(",", ""), errors="coerce")
        if pd.notna(volume):
            volumes[f"{str(item.get(code_key, '')).strip()}{suffix}"] = float(volume)
    if not volumes:
        raise RuntimeError("沒有成交量資料，來源欄位可能已變更")
    return volumes


def fetch_or_wait(fetch, key):
    """來源故障時 5 分鐘內不重試，避免每次點擊都卡在等待逾時。"""
    failures = st.session_state.setdefault("source_failures", {})
    slot = f"{fetch.__name__}:{key}"
    if slot in failures and time.time() - failures[slot][0] < 300:
        raise RuntimeError(failures[slot][1])
    try:
        data = fetch(key)
    except Exception as e:
        log.exception("資料來源抓取失敗：%s", slot)
        failures[slot] = (time.time(), str(e))
        raise
    failures.pop(slot, None)
    return data


def load_universe():
    stocks, errors = {}, []
    for mode, label in (("2", "上市"), ("4", "上櫃")):
        try:
            stocks.update(fetch_or_wait(fetch_market_list, mode))
        except Exception as e:
            errors.append(f"{label}清單抓取失敗：{e}")
    return stocks, errors


def load_volumes():
    volumes, errors = {}, []
    for market in ("上市", "上櫃"):
        try:
            volumes.update(fetch_or_wait(fetch_volumes, market))
        except Exception:
            errors.append(f"{market}成交量抓取失敗，這些股票會排在掃描順序最後")
    return volumes, errors


# -------------------------------------------------
# 歷史行情
# -------------------------------------------------
OHLCV = ["Open", "High", "Low", "Close", "Volume"]


def clean_ohlcv_df(df):
    if df is None or df.empty or any(c not in df.columns for c in OHLCV):
        return pd.DataFrame()
    return df[OHLCV].apply(pd.to_numeric, errors="coerce").dropna()


@st.cache_data(ttl=1800, show_spinner=False, max_entries=60)
def download_batch_data(tickers_batch, start):
    """tickers_batch 必須是 tuple。整批失敗會丟例外，因此不會被快取。"""
    data = yf.download(
        list(tickers_batch), start=start, interval="1d",
        group_by="ticker", progress=False, threads=True, auto_adjust=True,
    )
    result = {}
    if data is not None and not data.empty:
        available = set(data.columns.get_level_values(0))
        for t in tickers_batch:
            if t in available:
                df = clean_ohlcv_df(data[t])
                if not df.empty:
                    result[t] = df
    if not result:
        raise RuntimeError("這一批沒有取得任何行情")
    return result


def download_with_retry(batch, start, attempts=2):
    for n in range(attempts):
        try:
            return download_batch_data(batch, start)
        except Exception as e:
            log.warning("下載失敗（第 %d 次）%s...：%s", n + 1, batch[0], e)
            if n + 1 < attempts:
                time.sleep(2)
    return {}


# -------------------------------------------------
# 指標：每檔只算一次，所有策略與回測共用
# -------------------------------------------------
def compute_indicators(df):
    ind = df.copy()
    close, volume = df["Close"], df["Volume"]
    for n in (5, 10, 20, 60, 120):
        ind[f"ma{n}"] = close.rolling(n).mean()
    ind["bb_upper"]   = ind["ma20"] + 2 * close.rolling(20).std(ddof=0)
    ind["above_all"]  = pd.concat([close > ind[f"ma{n}"] for n in (5, 10, 20, 60, 120)], axis=1).all(axis=1)
    ind["prev_close"] = close.shift(1)
    ind["prev_vol"]   = volume.shift(1)
    ind["avg_vol5"]   = volume.rolling(5).mean().shift(1)            # 前 5 日均量，不含當日
    ind["high_n"]     = df["High"].rolling(PULLBACK_WINDOW).max().shift(1)
    ind["low_n"]      = df["Low"].rolling(PULLBACK_WINDOW).min().shift(1)
    touched           = (df["Low"] <= ind["ma5"]) | (df["Low"] <= ind["ma10"])
    ind["touched_n"]  = touched.astype(int).rolling(PULLBACK_WINDOW).max().shift(1) == 1
    ind["body_pct"]   = (close / df["Open"] - 1) * 100
    ind["bias5"]      = (close / ind["ma5"] - 1) * 100
    return ind


# -------------------------------------------------
# 策略：每個策略 = 訊號函式 + 顯示欄位函式
# 訊號函式回傳 (每日是否觸發, 每日停損價)；掃描看最後一天，回測看歷史每一天
# -------------------------------------------------
def signal_strong_trend(d, p):
    """強勢回測：低點破前日低，曾跌破 5/10MA 後收盤站回，且在 120MA 之上"""
    sig = (
        (d["Volume"] >= 1_000_000) & (d["Close"] > 20) & (d["Close"] > d["ma120"])
        & (d["Low"] < d["Low"].shift(1))
        & ((d["Low"] < d["ma5"]) | (d["Low"] < d["ma10"]))
        & ((d["Close"] > d["ma5"] * 1.001) | (d["Close"] > d["ma10"] * 1.001))
    )
    return sig, d["Low"]


def signal_bollinger(d, p):
    """布林突破：收盤過上軌 + 站穩所有均線 + 量增 1.5 倍，停損 = 布林中軌"""
    sig = (
        (d["Volume"] >= 500_000) & (d["prev_vol"] > 0) & (d["Volume"] >= d["prev_vol"] * 1.5)
        & (d["Close"] > d["bb_upper"]) & d["above_all"]
    )
    return sig, d["ma20"]


def signal_washout(d, p):
    """爆量回檔：前一日爆量黑K仍站 5MA，今日續黑仍站穩所有均線，乖離 <= 6%"""
    prev_avg5 = d["Volume"].rolling(5).mean().shift(2)               # 前一日之前的 5 日均量
    sig = (
        (d["Volume"] >= 500_000)
        & (d["Close"] < d["Open"]) & (d["prev_close"] < d["Open"].shift(1))
        & (d["prev_close"] > d["ma5"].shift(1)) & d["above_all"] & (d["bias5"] <= 6)
        & (d["prev_vol"] >= prev_avg5 * p["washout_vol"])
    )
    return sig, d["ma5"] * 0.99


def signal_pullback(d, p):
    """回後買上漲：近 N 日曾回檔碰 5/10MA + 紅K實體 >2% 過近 N 日高 + 量增 1.5 倍"""
    sig = (
        (d["Volume"] >= 1_000_000) & (d["Close"] >= 10)
        & (d["body_pct"] > 2.0) & d["above_all"]
        & (d["Close"] > d["high_n"]) & d["touched_n"]
        & (d["avg_vol5"] > 0) & (d["Volume"] >= d["avg_vol5"] * 1.5)
    )
    return sig, d["low_n"] * 0.99


def fields_strong_trend(d):
    x = d.iloc[-1]
    return {"今日低點": x["Low"], "昨日低點": d["Low"].iloc[-2], "5MA": x["ma5"], "10MA": x["ma10"],
            "站回均線": "5MA" if x["Close"] > x["ma5"] * 1.001 else "10MA"}


def fields_bollinger(d):
    x = d.iloc[-1]
    return {"布林上軌": x["bb_upper"], "布林中線": x["ma20"], "量增倍數": x["Volume"] / x["prev_vol"]}


def fields_washout(d):
    x = d.iloc[-1]
    return {"5日乖離率": x["bias5"],
            "昨日爆量倍數": x["prev_vol"] / d["Volume"].iloc[-7:-2].mean()}


def fields_pullback(d):
    x = d.iloc[-1]
    return {"紅K實體": x["body_pct"], f"近{PULLBACK_WINDOW}日高點": x["high_n"],
            "回檔低點": x["low_n"], "量增倍數": x["Volume"] / x["avg_vol5"]}


STRATEGIES = {
    "⚡ 強勢回測 5/10MA (底底低)":           (signal_strong_trend, fields_strong_trend),
    "🌀 布林突破 (站穩所有均線+量增1.5倍)": (signal_bollinger, fields_bollinger),
    "🛁 爆量回檔 (雙黑K站5MA)":              (signal_washout, fields_washout),
    f"🚀 回後買上漲 (紅K過近{PULLBACK_WINDOW}日高)": (signal_pullback, fields_pullback),
}
PULLBACK_KEY = list(STRATEGIES)[3]


# -------------------------------------------------
# 停利計算（掃描與回測共用）
# -------------------------------------------------
def calc_levels(close, stop):
    """回傳 (停損, 停利)；停損不低於現價時回傳 None"""
    stop = round(float(stop), 2)
    risk = close - stop
    if not risk > 0:
        return None
    return stop, round(min(close + risk * RR_RATIO, close * (1 + RR_CAP)), 2)


# -------------------------------------------------
# 回測引擎
# -------------------------------------------------
def net_return(entry, exit_price):
    return exit_price * (1 - FEE_RATE - TAX_RATE) / (entry * (1 + FEE_RATE)) - 1


def run_backtest(d, signal, stops, months):
    lookback = months * 22
    if len(d) < lookback + 20:
        return {"備註": "上市時間不足"}

    o, h, l, c = (d[k].to_numpy() for k in ("Open", "High", "Low", "Close"))
    sig, stop_arr = signal.to_numpy(), stops.to_numpy()
    last   = len(d) - 1
    trades = []
    i      = max(len(d) - lookback, MIN_BARS)

    while i < last:                       # 最後一天的訊號還沒有隔日開盤，不列入
        levels = calc_levels(c[i], stop_arr[i]) if sig[i] else None
        if levels is None:
            i += 1
            continue
        sl, tp = levels
        entry  = o[i + 1]
        if not sl < entry < tp:           # 隔日跳空超出範圍，放棄進場
            i += 1
            continue

        exit_price, j = None, i + 1
        while j <= last:
            if l[j] <= sl:                # 同日都碰到時先算停損
                exit_price = min(o[j], sl)
                break
            if h[j] >= tp:
                exit_price = max(o[j], tp)
                break
            j += 1
        if exit_price is None:            # 期末未平倉，以最後收盤價計
            exit_price, j = c[last], last
        trades.append(net_return(entry, exit_price))
        i = j                             # 出場當天收盤的新訊號可再次進場

    if not trades:
        return {"總交易": 0, "備註": "無訊號"}
    return {
        "回測勝率": sum(t > 0 for t in trades) / len(trades) * 100,
        "平均獲利": sum(trades) / len(trades) * 100,
        "總交易":   len(trades),
        "備註":     "樣本不足" if len(trades) < MIN_TRADES else "",
    }


def scan_ticker(ticker, info, df, selected, params, months):
    """回傳 {策略名稱: 結果列}"""
    if len(df) < MIN_BARS:
        return {}
    d, hits = compute_indicators(df), {}
    for key in selected:
        if key == PULLBACK_KEY and ticker.startswith("28"):   # 沿用原設定：排除金融股
            continue
        signal_fn, fields_fn = STRATEGIES[key]
        signal, stops = signal_fn(d, params)
        if not signal.iloc[-1]:
            continue
        close  = float(d["Close"].iloc[-1])
        levels = calc_levels(close, stops.iloc[-1])
        if levels is None:
            continue
        sl, tp = levels
        hits[key] = {
            "訊號日期": d.index[-1].strftime("%Y-%m-%d"),
            "代號": ticker, "名稱": info["name"], "族群": info["industry"],
            "現價": round(close, 2),
            "漲幅": (close / float(d["prev_close"].iloc[-1]) - 1) * 100,
            **fields_fn(d),
            "停損價(SL)": sl, "停利價(TP)": tp, "潛在獲利": (tp / close - 1) * 100,
            **run_backtest(d, signal, stops, months),
            "外資詳情": get_chip_link(ticker),
        }
    return hits


# -------------------------------------------------
# Sidebar
# -------------------------------------------------
with st.spinner("載入股票清單..."):
    universe, universe_errors = load_universe()

st.sidebar.header("股票來源")
source = st.sidebar.radio("選擇", ["手動", "全市場"])

if source == "手動":
    raw = st.sidebar.text_area("股票代碼", "2330.TW, 2317.TW, 2603.TW")
    tickers = list(dict.fromkeys(x.strip().upper() for x in raw.split(",") if x.strip()))
else:
    if st.sidebar.button("重抓上市上櫃清單"):
        fetch_market_list.clear()
        fetch_volumes.clear()
        st.session_state.pop("source_failures", None)
        st.rerun()
    volumes, volume_errors = load_volumes()
    for msg in universe_errors + volume_errors:
        st.sidebar.warning(msg)
    industries = st.sidebar.multiselect(
        "產業（不選 = 全部）", sorted({v["industry"] for v in universe.values()})
    )
    pool = [t for t, v in universe.items() if not industries or v["industry"] in industries]
    pool.sort(key=lambda t: volumes.get(t, -1), reverse=True)
    st.sidebar.write(f"符合範圍: {len(pool)} 檔（依成交量由大到小掃描）")
    limit = len(pool)
    if len(pool) > 50:
        limit = st.sidebar.slider("掃描數量", 50, len(pool), min(300, len(pool)))
    tickers = pool[:limit]

st.sidebar.header("策略選擇")
selected = [k for k in STRATEGIES if st.sidebar.checkbox(k, True)]
washout_vol = st.sidebar.slider(
    "爆量回檔：爆量倍數", 1.0, 3.0, 1.5, 0.1,
    help="前一日成交量 ÷ 再往前 5 日均量，達到此倍數才算爆量"
)
st.sidebar.markdown("---")
backtest_period = st.sidebar.selectbox(
    "回測區間 (月)", [3, 6, 9, 12, 24], index=3,
    format_func=lambda x: f"過去 {x} 個月"
)

# -------------------------------------------------
# 頁籤
# -------------------------------------------------
tab_scan, tab_portfolio = st.tabs(["🔍 策略掃描", "📦 我的庫存"])

# =================================================
# 📦 我的庫存
# =================================================
with tab_portfolio:
    st.subheader(f"📦 {user_name} 的庫存清單")
    st.markdown("### 🔔 停損停利警示")
    st.caption("只有按下按鈕時才會檢查，不會自動在背景執行。")
    col_a1, col_a2 = st.columns([3, 1], vertical_alignment="bottom")
    with col_a1:
        alert_email = st.text_input("通知信箱（預設為登入帳號）", value=user_email, key="alert_email")
    with col_a2:
        run_check = st.button("🔍 立即檢查並寄信", type="primary")
    if run_check:
        if df_port.empty:
            st.info("庫存是空的，無法檢查。")
        else:
            with st.spinner("正在抓取最新價格並檢查..."):
                triggered, sent, missing = check_and_alert(df_port, alert_email)
            for t in triggered:
                st.warning(
                    f"{t['類型']} **{t['代號']} {t['名稱']}** "
                    f"現價 {t['現價']}｜停損 {t['停損價'] or '—'}｜停利 {t['停利價'] or '—'}"
                )
            if missing:
                st.error(f"抓不到價格、未檢查：{', '.join(missing)}")
            if triggered and sent:
                st.success(f"✅ 已寄出通知信到 {alert_email}")
            elif triggered:
                st.error("有持股觸發，但通知信沒有寄出，請看上方錯誤訊息。")
            elif not missing:
                st.success("✅ 有設定停損停利的持股均在範圍內，無需通知。")

    st.markdown("---")
    with st.expander("➕ 手動新增持股", expanded=False):
        col1, col2, col3 = st.columns(3)
        with col1:
            p_ticker = st.text_input("代號 (例: 2330.TW)", key="p_ticker")
            p_name   = st.text_input("名稱", value=universe.get(p_ticker, {}).get("name", ""), key="p_name")
            p_sector = st.text_input("族群", value=universe.get(p_ticker, {}).get("industry", ""), key="p_sector")
        with col2:
            p_strategy  = st.selectbox("策略", list(STRATEGIES.keys()), key="p_strategy")
            p_buy_price = st.number_input("買入價", min_value=0.0, step=0.1, key="p_buy_price")
            p_lots      = st.number_input("張數", min_value=0, step=1, key="p_lots")
        with col3:
            p_sl   = st.number_input("停損價", min_value=0.0, step=0.1, key="p_sl")
            p_tp   = st.number_input("停利價", min_value=0.0, step=0.1, key="p_tp")
            p_note = st.text_input("備註", key="p_note")
            p_date = st.date_input("買入日期", value=today_tw(), key="p_date")
        if st.button("✅ 新增到庫存", type="primary"):
            if not p_ticker:
                st.error("請輸入代號！")
            elif p_buy_price <= 0:
                st.error("請輸入買入價！")
            else:
                append_to_portfolio(portfolio_ws, {
                    "買入日期": str(p_date), "代號": p_ticker, "名稱": p_name,
                    "族群": p_sector, "策略": p_strategy, "買入價": p_buy_price,
                    "成本總額(元)": round(p_buy_price * p_lots * 1000, 0),
                    "張數": p_lots, "停損價": p_sl, "停利價": p_tp, "備註": p_note,
                })
                st.session_state["flash"] = f"✅ {p_ticker} 已新增到庫存！"
                st.rerun()

    st.markdown("---")
    if df_port.empty:
        st.info("庫存是空的，可以從掃描結果一鍵加入，或手動新增。")
    else:
        if st.button("🔄 更新最新價格"):
            with st.spinner("抓取最新價格..."):
                st.session_state["live_prices"] = get_latest_prices(df_port["代號"])
        live_prices = st.session_state.get("live_prices", {})
        df_display  = df_port.copy()
        # 混合空白與數字的欄位先轉成數字，畫面才能正確排序
        for col in ("買入價", "成本總額(元)", "張數", "停損價", "停利價"):
            df_display[col] = pd.to_numeric(
                df_display[col].astype(str).str.replace(",", ""), errors="coerce")
        df_display["現價"] = pd.to_numeric(df_display["代號"].map(live_prices), errors="coerce")
        buy = df_display["買入價"].where(df_display["買入價"] > 0)
        df_display["損益(%)"] = (df_display["現價"] / buy - 1) * 100
        st.dataframe(
            df_display, width="stretch",
            column_config={"損益(%)": st.column_config.NumberColumn(format="%.2f%%")},
        )

        st.markdown("##### 🗑️ 刪除持股")
        del_idx = st.selectbox(
            "選擇要刪除的持股", range(len(df_port)), index=None, placeholder="請選擇",
            format_func=lambda i: (f"{i}｜{df_port.iloc[i]['代號']} {df_port.iloc[i]['名稱']}"
                                   f"｜{df_port.iloc[i]['買入日期']}｜買入價 {df_port.iloc[i]['買入價']}"),
        )
        if st.button("確認刪除", disabled=del_idx is None):
            row = df_port.iloc[del_idx]
            if delete_portfolio_row(portfolio_ws, int(del_idx), row):
                st.session_state["flash"] = f"已刪除 {row['代號']} {row['名稱']}"
            else:
                st.session_state["flash"] = "⚠️ 試算表內容已變動，沒有刪除，請重新選擇。"
            st.rerun()

# =================================================
# 🔍 策略掃描
# =================================================
PCT_COLS  = ("漲幅", "5日乖離率", "紅K實體", "潛在獲利", "回測勝率", "平均獲利")
MULT_COLS = ("量增倍數", "昨日爆量倍數")


def render_results(strategy_name, rows):
    if not rows:
        return
    st.subheader(f"📊 {strategy_name}　（{len(rows)} 筆）")
    df_res = pd.DataFrame(rows)
    config = {c: st.column_config.NumberColumn(format="%.2f") for c in df_res.select_dtypes("number")}
    config |= {c: st.column_config.NumberColumn(format="%.2f%%") for c in PCT_COLS}
    config |= {c: st.column_config.NumberColumn(format="%.2fx") for c in MULT_COLS}
    config["總交易"]   = st.column_config.NumberColumn(format="%d")
    config["外資詳情"] = st.column_config.LinkColumn("外資詳情", display_text="查看數據")
    st.dataframe(df_res, width="stretch", hide_index=True, column_config=config)

    st.markdown("**➕ 將篩選結果加入庫存：**")
    existing_codes = set(df_port["代號"].astype(str))
    cols_add = st.columns(5)
    for idx, row in enumerate(rows):
        with cols_add[idx % 5]:
            key = f"add_{strategy_name}_{row['代號']}"
            if row["代號"] in existing_codes:
                st.button(f"✅ {row['代號']} 已在庫存", key=key, disabled=True)
            elif st.button(f"{row['代號']} {row['現價']}", key=key):
                append_to_portfolio(portfolio_ws, {
                    "買入日期": today_tw().strftime("%Y-%m-%d"),
                    "代號": row["代號"], "名稱": row["名稱"], "族群": row["族群"],
                    "策略": strategy_name, "買入價": row["現價"],
                    "停損價": row["停損價(SL)"], "停利價": row["停利價(TP)"],
                })
                st.session_state["flash"] = f"✅ {row['代號']} 已加入庫存！"
                st.rerun()


def run_scan():
    result       = {k: [] for k in selected}
    missing, bad = [], []
    params       = {"washout_vol": washout_vol}
    start        = (today_tw() - timedelta(days=HISTORY_DAYS)).isoformat()
    progress     = st.progress(0.0, text="準備掃描...")
    for i in range(0, len(tickers), 50):
        batch = tuple(tickers[i: i + 50])
        progress.progress(i / len(tickers), text=f"掃描中... {i + 1} ~ {i + len(batch)} / {len(tickers)} 檔")
        data = download_with_retry(batch, start)
        missing += [t for t in batch if t not in data]
        for t, df in data.items():
            info = universe.get(t, {"name": t, "industry": "—"})
            try:
                hits = scan_ticker(t, info, df, selected, params, backtest_period)
            except Exception:
                log.exception("分析失敗：%s", t)
                bad.append(t)
                continue
            for k, row in hits.items():
                result[k].append(row)
    progress.empty()
    st.session_state["scan_results"] = result
    st.session_state["scan_meta"] = {
        "time": now_tw(), "count": len(tickers), "months": backtest_period,
        "washout_vol": washout_vol, "missing": missing, "bad": bad,
    }


with tab_scan:
    now = now_tw()
    if now.weekday() < 5 and 9 <= now.hour < 14:
        st.warning("現在可能是盤中，今日成交量與收盤價尚未確定，量增類訊號容易失準，建議收盤後再掃描。")

    if st.button("開始掃描", type="primary"):
        if not tickers:
            st.error("沒有股票代碼！")
        elif not selected:
            st.error("請至少選擇一個策略！")
        else:
            run_scan()
            st.rerun()

    if "scan_results" in st.session_state:
        result, meta = st.session_state["scan_results"], st.session_state["scan_meta"]
        st.caption(f"掃描時間 {meta['time']:%Y-%m-%d %H:%M}｜{meta['count']} 檔｜"
                   f"回測 {meta['months']} 個月｜爆量 {meta['washout_vol']} 倍")
        if meta["missing"]:
            with st.expander(f"⚠️ {len(meta['missing'])} 檔抓不到行情，未納入掃描"):
                st.write(", ".join(meta["missing"]))
        if meta["bad"]:
            st.warning(f"{len(meta['bad'])} 檔分析時發生錯誤：{', '.join(meta['bad'])}")
        for k in selected:
            render_results(k, result.get(k, []))
        total_hits = sum(len(result.get(k, [])) for k in selected)
        if total_hits:
            st.success(f"✅ 掃描完成，共找到 {total_hits} 筆符合訊號。")
        else:
            st.info("掃描完成，沒有符合條件的股票。")
