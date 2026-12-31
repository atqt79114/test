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
