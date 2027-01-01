import base64
import hmac
import html
import io
import json
import logging
import re
import secrets
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode

import segno
import streamlit as st
import pandas as pd
import gspread
from gspread.utils import rowcol_to_a1
from google.oauth2.service_account import Credentials

COLUMNS = ["姓名", "電話", "地址", "備註"]
PAGE_SIZE = 10
SCOPES = ["https://spreadsheets.google.com/feeds", "https://www.googleapis.com/auth/drive"]
# 「加入主畫面」時的預設名稱（畫面上方的大標題另外寫在標題列）
PAGE_TITLE = "信眾管理查詢系統"  # 瀏覽器分頁標題
APP_TITLE = "信眾查詢"
# 手機入口頁（docs/，GitHub Pages）；openExternalBrowser=1 讓 LINE 改用手機瀏覽器開啟
ENTRY_URL = "https://kakichuang.github.io/people-system/?openExternalBrowser=1"
BASE_DIR = Path(__file__).parent
TAIPEI = timezone(timedelta(hours=8))
CACHE_SECONDS = 60
# 密碼存在客戶自己試算表的這個分頁（A1 標題、B1 密碼），系統本身不保存任何客戶清單
SETTINGS_TAB = "系統設定"
PIN_LABEL = "查詢密碼"
RESET_LABEL = "🔄 清空／重置查詢"
log = logging.getLogger("people")

BAD_URL_MSG = "這看起來不是 Google 試算表的網址喔，請回到試算表頁面複製最上面那串網址再貼上"
PIN_TAB_MISSING_MSG = (f"這份試算表裡找不到「{SETTINGS_TAB}」分頁，還不能查詢。"
                       "請回首頁貼上試算表網址，產生專屬網址時系統會自動建立")
PIN_EMPTY_MSG = (f"試算表的「{SETTINGS_TAB}」分頁裡，密碼欄（B1 格）是空的，無法核對密碼。"
                 "請在 B1 填上密碼，或回首頁輸入密碼重新產生網址")
LINK_WARNING = "網址裡不會出現密碼，但拿到完整連結或 QR Code 的人不用輸入密碼就能查詢和修改，請只傳給信任的人。"
NOT_CONNECTED_MSG = "還沒連上您的名冊，請確認已把這份試算表共用給上面的系統信箱，並確認網址沒有貼錯"

st.set_page_config(
    page_title=PAGE_TITLE,
    page_icon=str(BASE_DIR / "favicon.png"),
    layout="wide",
    initial_sidebar_state="collapsed",
)

# 加入主畫面用的圖示：Streamlit 無法直接改 <head>，改以腳本把 apple-touch-icon 等標籤補進頁面
# （圖示檔在 static/，需 .streamlit/config.toml 開啟 enableStaticServing，網址為 app/static/...）。
# Streamlit Cloud 會把 App 包在同網域的外框頁裡，所以同時嘗試補進最外層頁面。
st.html(f"""
<script>
(function () {{
  const base = new URL("app/static/", window.location.href).href;
  const tags = [
    ["link", {{rel: "apple-touch-icon", sizes: "180x180", href: base + "apple-touch-icon.png"}}],
    ["link", {{rel: "icon", type: "image/png", sizes: "192x192", href: base + "icon-192.png"}}],
    ["link", {{rel: "icon", type: "image/png", sizes: "512x512", href: base + "icon-512.png"}}],
    ["meta", {{name: "apple-mobile-web-app-title", content: {json.dumps(APP_TITLE)}}}],
    ["meta", {{name: "application-name", content: {json.dumps(APP_TITLE)}}}],
    ["meta", {{name: "apple-mobile-web-app-capable", content: "yes"}}],
    ["meta", {{name: "mobile-web-app-capable", content: "yes"}}],
    ["meta", {{name: "theme-color", content: "#FAF8F5"}}],
  ];
  function inject(doc) {{
    if (!doc || !doc.head) return;
    // Streamlit 內建 manifest 的起始網址是首頁，會讓主畫面圖示遺失專屬鑰匙，移除後改用目前網址
    doc.head.querySelectorAll('link[rel="manifest"]').forEach((el) => el.remove());
    if (doc.head.querySelector("[data-people-icon]")) return;
    for (const [tag, attrs] of tags) {{
      const el = doc.createElement(tag);
      for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, v);
      el.setAttribute("data-people-icon", "1");
      doc.head.appendChild(el);
    }}
  }}
  inject(document);
  try {{ inject(window.top.document); }} catch (e) {{ /* 外框頁不同網域時無法存取，略過 */ }}
}})();

// 一鍵複製：點擊帶有 data-copy 的按鈕，複製其內容（剪貼簿 API 不可用時改用舊式複製）
(function () {{
  if (window.__peopleCopy) return;
  window.__peopleCopy = true;
  function legacyCopy(text) {{
    const t = document.createElement("textarea");
    t.value = text;
    t.style.position = "fixed";
    t.style.opacity = "0";
    document.body.appendChild(t);
    t.select();
    let ok = false;
    try {{ ok = document.execCommand("copy"); }} catch (e) {{ /* 下方顯示失敗 */ }}
    t.remove();
    return ok;
  }}
  document.addEventListener("click", async (e) => {{
    const btn = e.target.closest("[data-copy]");
    if (!btn) return;
    const label = btn.dataset.label || btn.textContent;
    btn.dataset.label = label;
    let ok = false;
    try {{ await navigator.clipboard.writeText(btn.dataset.copy); ok = true; }}
    catch (err) {{ ok = legacyCopy(btn.dataset.copy); }}
    btn.textContent = ok ? "✅ 已複製" : "請長按文字自行複製";
    setTimeout(() => {{ btn.textContent = label; }}, 2000);
  }});
}})();

// 浮動檢視視窗：按住標題列（姓名那一列）即可拖曳；位置記在 window 上，重新整理畫面或換一筆資料時維持原位
(function () {{
  if (window.__peopleFloatDrag) return;
  window.__peopleFloatDrag = true;
  const SEL = ".st-key-floatview";
  let drag = null;
  function place(el, x, y) {{
    const r = el.getBoundingClientRect();
    // 限制在畫面內，至少留住標題列，避免拖出畫面後找不回來
    x = Math.min(Math.max(x, 0), Math.max(window.innerWidth - r.width, 0));
    y = Math.min(Math.max(y, 0), Math.max(window.innerHeight - 60, 0));
    el.style.left = x + "px";
    el.style.top = y + "px";
    el.style.right = "auto";
    el.style.bottom = "auto";
    window.__peopleFloatPos = {{ x, y }};
  }}
  document.addEventListener("pointerdown", (e) => {{
    const handle = e.target.closest(".float-handle");
    const el = handle && handle.closest(SEL);
    if (!el) return;
    const r = el.getBoundingClientRect();
    drag = {{ el, dx: e.clientX - r.left, dy: e.clientY - r.top }};
    e.preventDefault();
  }}, true);
  document.addEventListener("pointermove", (e) => {{
    if (drag) place(drag.el, e.clientX - drag.dx, e.clientY - drag.dy);
  }});
  const stop = () => {{ drag = null; }};
  document.addEventListener("pointerup", stop);
  document.addEventListener("pointercancel", stop);
  // Streamlit 重繪後視窗元素可能被重建，自動套回上次拖曳的位置
  new MutationObserver(() => {{
    const el = document.querySelector(SEL);
    const pos = window.__peopleFloatPos;
    if (el && pos && el.style.left !== pos.x + "px") place(el, pos.x, pos.y);
  }}).observe(document.body, {{ childList: true, subtree: true }});
  window.addEventListener("resize", () => {{
    const el = document.querySelector(SEL);
    const pos = window.__peopleFloatPos;
    if (el && pos) place(el, pos.x, pos.y);
  }});
}})();
</script>
""", unsafe_allow_javascript=True)

st.markdown("""
<style>
    .stApp, [data-testid="stAppViewContainer"], [data-testid="stHeader"] {
        background-color: #FAF8F5;
    }
    /* 不使用側邊欄：連同展開箭頭一起隱藏，主畫面滿版 */
    [data-testid="stSidebar"], [data-testid="stSidebarCollapsedControl"], [data-testid="collapsedControl"] {
        display: none !important;
    }
    html, body, [class*="css"] {
        font-size: 19px;
        -webkit-text-size-adjust: 100%;
    }
    /* 主內容區：限制最大寬度並加大左右留白，平板直式／橫式皆舒適 */
    [data-testid="stMainBlockContainer"], .block-container {
        max-width: 1400px;
        /* 上方留出 Streamlit 固定頂列的高度，標題列與「重新整理」才不會被遮住 */
        padding: 4.5rem 2rem 4rem 2rem;
    }
    .app-title { text-align: center; white-space: nowrap; }
    /* 首頁、密碼頁：單欄置中 */
    .st-key-home { max-width: 760px; width: 100%; margin: 0 auto; }
    .copy-box {
        display: flex;
        flex-wrap: wrap;
        align-items: center;
        gap: 10px;
        background: #FFFFFF;
        border: 1px solid #D1C7BD;
        border-radius: 14px;
        padding: 12px 14px;
    }
    .copy-text {
        flex: 1 1 260px;
        min-width: 0;
        font-size: 17px;
        color: #3F3A33;
        overflow-wrap: anywhere;
        user-select: all;
    }
    .copy-box button {
        flex: 0 0 auto;
        min-height: 48px;
        padding: 8px 18px;
        font-size: 18px;
        font-weight: 600;
        color: #FFFFFF;
        background: #8A6D3B;
        border: none;
        border-radius: 12px;
        cursor: pointer;
    }
    /* 狀態列：最後讀取時間與重新整理 */
    .st-key-statusbar { max-width: 760px; width: 100%; margin: 0 auto; }
    .status-text { font-size: 16px; line-height: 1.6; color: #6B5E4B; }
    /* 搜尋列：限制最大寬度並置中，不要拉滿整個畫面 */
    .st-key-searchbar {
        max-width: 760px;
        width: 100%;
        margin-left: auto;
        margin-right: auto;
    }
    .st-key-searchbar button {
        white-space: nowrap;
        padding: 12px 14px;
    }
    label, [data-testid="stWidgetLabel"] p {
        font-size: 19px !important;
        font-weight: 600;
        color: #5A4A35;
    }
    /* 加上 !important：Streamlit 的 markdown 段落樣式優先權較高，否則字體設定不會生效 */
    [data-testid="stMarkdownContainer"] p.app-title, .app-title {
        /* 依螢幕寬度自動縮放：手機約 26px、iPad 約 30px、電腦最大 40px */
        font-size: clamp(26px, 3.6vw, 40px) !important;
        font-weight: 700 !important;
        color: #5A4A35;
        margin: 0 !important;
        line-height: 1.25 !important;
        letter-spacing: 0.08em;
    }

    /* ── 輸入框：加高、加大字，方便手指點選 ── */
    .stTextInput input, .stTextArea textarea {
        background-color: #FFFFFF;
        border: 1px solid #D1C7BD;
        border-radius: 12px;
        font-size: 21px !important;
        padding: 14px 16px !important;
        min-height: 56px;
    }

    /* ── 按鈕：最小高度 56px（大於 iOS 建議的 44px 觸控區） ── */
    .stButton > button, .stFormSubmitButton > button, [data-testid="stBaseButton-secondary"],
    [data-testid="stBaseButton-primary"], [data-testid="stBaseButton-secondaryFormSubmit"],
    [data-testid="stBaseButton-primaryFormSubmit"] {
        min-height: 56px;
        padding: 12px 24px;
        font-size: 20px !important;
        font-weight: 600;
        border-radius: 14px;
    }
    .stButton > button p, .stFormSubmitButton > button p {
        font-size: 20px !important;
    }

    /* ── 卡片網格：窄螢幕（iPad 直式、手機）單欄，寬螢幕（iPad 橫式、電腦）雙欄 ── */
    .st-key-cards {
        display: grid !important;
        grid-template-columns: minmax(0, 1fr);
        gap: 14px;
        margin-top: 8px;
    }
    @media (min-width: 1000px) {
        .st-key-cards { grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); }
    }
    /* 每張卡片是一個 Streamlit 容器（內含資料與編輯按鈕） */
    [class*="st-key-card_"] {
        background-color: #FFFFFF;
        border: 1px solid #E6E0D5;
        border-radius: 16px;
        /* 卡片內距隨螢幕寬度縮放 */
        padding: clamp(14px, 1.8vw, 20px) clamp(16px, 2vw, 22px) clamp(18px, 2.2vw, 24px);
        box-shadow: 0 2px 8px rgba(90, 74, 53, 0.07);
        gap: 8px;
        height: 100%;
        min-width: 0;
        overflow: hidden;
    }
    .card {
        display: flex;
        flex-direction: column;
        gap: 6px;
        padding-top: 10px;
        border-top: 1px solid #EFE8DC;
    }
    .delete-ask {
        font-size: 21px;
        line-height: 1.7;
        color: #3F3A33;
        overflow-wrap: anywhere;
        padding-bottom: 8px;
    }
    .card-title {
        font-size: clamp(20px, 2.2vw, 24px);
        font-weight: 700;
        color: #5A4A35;
        line-height: 1.3;
        word-break: break-word;
    }
    /* 卡片標題列（姓名＋編輯＋刪除）：任何寬度都維持同一列，按鈕靠右上 */
    [class*="st-key-card_"] [data-testid="stHorizontalBlock"] {
        flex-wrap: nowrap !important;
        gap: 12px;
        align-items: center;
    }
    [class*="st-key-card_"] [data-testid="stColumn"] {
        min-width: 0 !important;
    }
    [class*="st-key-card_"] [data-testid="stColumn"]:not(:first-child) {
        flex: 0 0 auto !important;
        width: auto !important;
    }
    [class*="st-key-edit_"] button {
        min-height: 44px;
        padding: 4px 14px;
        border-radius: 12px;
        background: #F7F2EA;
        border: 1px solid #D9CCB8;
        white-space: nowrap;
    }
    [class*="st-key-edit_"] button p {
        font-size: 16px !important;
    }
    /* 刪除：無框無底色的灰字小按鈕，保持低調 */
    [class*="st-key-del_"] button {
        min-height: 44px;
        padding: 4px 8px;
        border: none;
        background: transparent;
        color: #A8987F;
        white-space: nowrap;
    }
    [class*="st-key-del_"] button:hover { background: #F7F2EA; color: #9A4B3C; }
    [class*="st-key-del_"] button p { font-size: 15px !important; font-weight: 500; }
    .card-row {
        display: flex;
        gap: 10px;
        font-size: clamp(16px, 1.6vw, 18px);
        line-height: 1.5;
        color: #3F3A33;
    }
    .card-label {
        flex: 0 0 auto;
        min-width: 4.4em;
        color: #8A7A63;
        font-weight: 600;
    }
    .card-value {
        flex: 1 1 auto;
        min-width: 0;
        overflow-wrap: anywhere;
    }
    .card-value a, .related a {
        color: #3F3A33;
        text-decoration: none;
        border-bottom: 1px dashed #C8B79E;
    }
    .related {
        background-color: #F7F2EA;
        border-left: 4px solid #C8B79E;
        border-radius: 10px;
        padding: 10px 14px;
        margin-top: 4px;
        font-size: clamp(14px, 1.4vw, 16px);
        line-height: 1.55;
        color: #5A4A35;
        word-break: break-word;
    }
    .related-title {
        font-weight: 700;
        margin-bottom: 4px;
    }
    .related-item {
        padding: 4px 0;
        border-top: 1px dashed #E0D6C8;
    }
    .related-item:first-of-type { border-top: none; }

    /* ── 點卡片放大：透明按鈕鋪滿整張卡片；編輯、刪除按鈕與電話連結放在上層，仍可各自點擊 ── */
    [class*="st-key-card_"] {
        position: relative;
        cursor: pointer;
        transition: box-shadow 0.15s, border-color 0.15s;
    }
    [class*="st-key-card_"]:hover {
        border-color: #C8B79E;
        box-shadow: 0 4px 14px rgba(90, 74, 53, 0.14);
    }
    [class*="st-key-cardopen_"] {
        position: absolute !important;
        top: 0 !important;
        left: 0 !important;
        width: 100% !important;
        height: 100% !important;
        max-width: none !important;
        z-index: 1;
        margin: 0 !important;
    }
    [class*="st-key-cardopen_"] > div, [class*="st-key-cardopen_"] .stButton, [class*="st-key-cardopen_"] button {
        width: 100% !important;
        height: 100% !important;
        min-height: 0 !important;
    }
    [class*="st-key-cardopen_"] button {
        opacity: 0;
        padding: 0 !important;
        border: none !important;
        cursor: pointer;
    }
    [class*="st-key-edit_"], [class*="st-key-del_"], .card a, .related a {
        position: relative;
        z-index: 2;
    }

    /* ── 放大檢視（浮動視窗）：不遮住背後畫面，按住標題列可拖曳到任何位置 ── */
    .st-key-floatview {
        position: fixed !important;
        top: 90px;
        right: 24px;
        width: min(480px, calc(100vw - 24px)) !important;
        max-height: calc(100vh - 110px);
        overflow-y: auto;
        z-index: 1000;
        background: #FFFFFF;
        border: 1px solid #C8B79E;
        border-radius: 18px;
        box-shadow: 0 12px 36px rgba(90, 74, 53, 0.28);
        padding: 14px 18px 18px;
        gap: 12px;
    }
    .st-key-floatview [data-testid="stHorizontalBlock"] {
        flex-wrap: nowrap !important;
        gap: 10px;
        align-items: center;
    }
    .st-key-floatview [data-testid="stColumn"] { min-width: 0 !important; }
    /* 標題列：✕ 依內容寬度靠右；底部按鈕列則兩顆等寬 */
    .st-key-float_header [data-testid="stColumn"]:last-child {
        flex: 0 0 auto !important;
        width: auto !important;
    }
    .st-key-float_actions [data-testid="stColumn"] {
        flex: 1 1 0 !important;
        width: auto !important;
    }
    /* 右上角 ✕：無外框、無背景，只留符號；點擊範圍維持 48px */
    [class*="st-key-float_close"] button {
        min-height: 48px;
        min-width: 48px;
        padding: 0 !important;
        border: none !important;
        background: transparent !important;
        box-shadow: none !important;
        color: #5A4A35 !important;
        border-radius: 12px;
    }
    [class*="st-key-float_close"] button p { font-size: 26px !important; }
    [class*="st-key-float_close"] button:hover { background: #F7F2EA !important; }
    .float-handle {
        cursor: grab;
        touch-action: none;      /* 觸控拖曳時不要捲動畫面 */
        user-select: none;
        -webkit-user-select: none;
    }
    .float-handle:active { cursor: grabbing; }
    .float-grip { font-size: 13px; color: #A8987F; letter-spacing: 0.05em; }
    @media (max-width: 640px) {
        .st-key-floatview { top: 70px; right: 12px; padding: 12px 14px 14px; }
    }
    .detail {
        display: flex;
        flex-direction: column;
        gap: 16px;
        padding-top: 12px;
        border-top: 2px solid #EFE8DC;
    }
    .detail-name {
        font-size: clamp(24px, 4vw, 32px);
        font-weight: 700;
        color: #5A4A35;
        line-height: 1.3;
        overflow-wrap: anywhere;
    }
    .detail-field { display: flex; flex-direction: column; gap: 4px; }
    .detail-label {
        font-size: clamp(16px, 2.6vw, 19px);
        font-weight: 600;
        color: #8A7A63;
    }
    .detail-value {
        font-size: clamp(22px, 4vw, 28px);
        line-height: 1.5;
        color: #3F3A33;
        overflow-wrap: anywhere;
    }
    .detail-value a, .detail-related a {
        color: #3F3A33;
        text-decoration: none;
        border-bottom: 2px dashed #C8B79E;
    }
    .detail-related {
        background: #F7F2EA;
        border-left: 5px solid #C8B79E;
        border-radius: 12px;
        padding: 14px 18px;
        display: flex;
        flex-direction: column;
        gap: 8px;
    }
    .detail-related-item {
        font-size: clamp(18px, 3vw, 22px);
        line-height: 1.5;
        color: #5A4A35;
        padding-top: 8px;
        border-top: 1px dashed #E0D6C8;
        overflow-wrap: anywhere;
    }
    .detail-related-note { font-size: 0.85em; color: #8A7A63; }

    /* ── 分頁列：上一頁｜頁碼選單｜下一頁，任何寬度都維持同一列 ── */
    .st-key-pager {
        margin-top: 22px;
        padding: 14px;
        background: #FFFFFF;
        border: 1px solid #E6E0D5;
        border-radius: 18px;
    }
    .st-key-pager [data-testid="stHorizontalBlock"] {
        flex-wrap: nowrap !important;
        gap: 12px;
        align-items: center;
    }
    .st-key-pager [data-testid="stColumn"] {
        min-width: 0 !important;
        width: auto !important;
    }
    .st-key-pager button:disabled {
        opacity: 0.35;
    }
    .st-key-pager [data-baseweb="select"] > div {
        min-height: 56px;
        border-radius: 14px;
        font-size: 20px;
        font-weight: 600;
        justify-content: center;
    }

    /* ── 手機（640px 以下）：縮小留白與字體，標籤改在內容上方 ── */
    @media (max-width: 640px) {
        [data-testid="stMainBlockContainer"], .block-container {
            padding: 4rem 0.9rem 3rem 0.9rem;
        }
        [class*="st-key-edit_"] button { padding: 4px 10px; min-height: 40px; }
        [class*="st-key-edit_"] button p { font-size: 15px !important; }
        [class*="st-key-card_"] { border-radius: 14px; }
        .card-row { gap: 8px; }
        .card-label { min-width: 3.6em; font-size: 14px; padding-top: 2px; }
        .st-key-pager { padding: 10px; }
        .st-key-pager [data-testid="stHorizontalBlock"] { gap: 6px; }
        .st-key-pager button { padding: 10px 6px; }
        .st-key-pager button p, .st-key-pager [data-baseweb="select"] > div { font-size: 16px !important; }
    }
</style>
""", unsafe_allow_html=True)


REQUIRED_SA_KEYS = ["type", "project_id", "private_key", "client_email", "token_uri"]
SECRETS_WHERE = "本機：`.streamlit/secrets.toml`；Streamlit Cloud：App 的 ⋮ → Settings → Secrets"


class SetupError(Exception):
    """連線設定錯誤：title 為錯誤摘要，hint 為給使用者的解決方式（不含任何密鑰內容）。"""

    def __init__(self, title: str, hint: str = ""):
        super().__init__(title)
        self.title = title
        self.hint = hint


def _secret(key: str):
    try:
        return st.secrets.get(key)
    except Exception:
        # 完全沒有 secrets（本機無 secrets.toml、雲端未設定 Secrets）時，存取 st.secrets 會直接拋錯
        raise SetupError("找不到任何 Secrets 設定", f"請在 {SECRETS_WHERE} 貼上 `[gcp_service_account]` 區塊。")


def fix_private_key(pk: str) -> str:
    """自動修正私鑰常見的貼上錯誤：\\n 被多跳脫、缺少開頭／結尾標記。"""
    pk = pk.strip().strip('"').strip()
    if "\\n" in pk and "\n" not in pk:
        pk = pk.replace("\\n", "\n")
    begin, end = "-----BEGIN PRIVATE KEY-----", "-----END PRIVATE KEY-----"
    if begin not in pk:
        pk = begin + "\n" + pk.lstrip("\n")
    if end not in pk:
        pk = pk.rstrip("\n") + "\n" + end
    return pk.rstrip("\n") + "\n"


def load_service_account_info() -> dict:
    raw = _secret("gcp_service_account")
    if raw is None:
        raise SetupError(
            "Secrets 中找不到 [gcp_service_account] 區塊",
            f"請在 {SECRETS_WHERE} 加入以 `[gcp_service_account]` 開頭的服務帳號憑證（標題名稱需一字不差）。",
        )
    if isinstance(raw, str):
        # 支援把整份服務帳號 JSON 直接貼成一個字串
        try:
            raw = json.loads(raw)
        except ValueError:
            raise SetupError("[gcp_service_account] 不是有效的格式", "請改用 `key = \"value\"` 的 TOML 格式，或貼上完整的服務帳號 JSON。")
    info = {k: v for k, v in dict(raw).items()}
    missing = [k for k in REQUIRED_SA_KEYS if not str(info.get(k, "")).strip()]
    if missing:
        raise SetupError(
            "[gcp_service_account] 缺少必要欄位：" + "、".join(missing),
            "請確認服務帳號憑證有完整貼上（從 `type` 到 `client_x509_cert_url` 的每一行）。",
        )
    info["private_key"] = fix_private_key(str(info["private_key"]))
    return info


def service_account_email() -> str:
    return str(load_service_account_info()["client_email"]).strip()


# 只快取成功的連線：拋出例外時 st.cache_resource 不會記住，修好 Secrets 後重新整理頁面即可重連
# 這裡只快取系統自己的登入身分，不含任何客戶資料
@st.cache_resource
def init_client():
    info = load_service_account_info()
    try:
        creds = Credentials.from_service_account_info(info, scopes=SCOPES)
    except Exception:
        raise SetupError(
            "服務帳號私鑰（private_key）無法載入",
            "請確認 `private_key` 整段放在同一對雙引號內，以 `-----BEGIN PRIVATE KEY-----` 開頭、"
            "`-----END PRIVATE KEY-----` 結尾，中間的換行寫成 `\\n`。",
        )
    return gspread.authorize(creds)


def extract_sheet_id(text: str) -> str | None:
    """從整串 Google 試算表網址擷取 ID，也接受直接貼純 ID；格式不對回傳 None。"""
    text = str(text or "").strip()
    match = re.search(r"/(?:spreadsheets(?:/u/\d+)?|file)/d/([A-Za-z0-9_-]{20,})", text)
    if match:
        return match.group(1)
    return text if re.fullmatch(r"[A-Za-z0-9_-]{20,}", text) else None


def friendly_error(e: Exception, writing: bool = False) -> SetupError:
    """把 Google 的錯誤轉成白話中文；原始錯誤只寫進系統記錄，不顯示給客戶。"""
    log.warning("Google Sheets error: %s: %s", type(e).__name__, str(e)[:300])
    text = str(e)
    code = getattr(e, "code", None)
    if code == 429:
        return SetupError("現在查詢的人比較多，請等一分鐘後再試一次")
    if "not supported for this document" in text:
        return SetupError("這份還是 Excel 檔，請先用 Google 試算表打開，按「檔案」→「另存為 Google 試算表」，再貼上新檔案的網址")
    if writing and (code == 403 or isinstance(e, PermissionError)):
        return SetupError("目前只能看、不能修改。請在試算表按「共用」，把系統信箱的權限改成「編輯者」")
    if writing and code == 400:
        return SetupError(f"Google 沒有完成這次修改，請按「{RESET_LABEL}」後再試一次")
    if isinstance(e, (gspread.exceptions.SpreadsheetNotFound, PermissionError)) or code in (400, 403, 404):
        return SetupError(NOT_CONNECTED_MSG)
    return SetupError("暫時連不上 Google，請稍等一下再試一次")


def open_worksheets(spreadsheet_id: str):
    """回傳 (名冊分頁, 系統設定分頁或 None)；名冊固定為最左邊的分頁。"""
    tabs = init_client().open_by_key(spreadsheet_id).worksheets()
    settings = next((t for t in tabs if t.title == SETTINGS_TAB), None)
    roster = next((t for t in tabs if t.title != SETTINGS_TAB), None)
    if roster is None:
        raise SetupError("這份試算表裡找不到名冊分頁")
    return roster, settings


def save_pin(spreadsheet_id: str, pin: str) -> None:
    """把密碼寫進客戶試算表的「系統設定」分頁（沒有就建立，並放在最後面）。"""
    try:
        roster, settings = open_worksheets(spreadsheet_id)
        if settings is None:
            settings = roster.spreadsheet.add_worksheet(title=SETTINGS_TAB, rows=10, cols=2)
        settings.update([[PIN_LABEL, pin]], "A1:B1", value_input_option="RAW")
    except SetupError:
        raise
    except Exception as e:
        raise friendly_error(e, writing=True)
    finally:
        clear_cache(spreadsheet_id)


# 密碼與名冊分開讀取：先核對密碼，通過後才會去讀名冊
@st.cache_data(ttl=CACHE_SECONDS, max_entries=200, show_spinner="確認密碼中…")
def load_pin(spreadsheet_id: str) -> str | None:
    """回傳試算表內設定的密碼；沒有「系統設定」分頁回傳 None，分頁存在但密碼欄空白回傳空字串。"""
    try:
        _, settings = open_worksheets(spreadsheet_id)
        return None if settings is None else str(settings.acell("B1").value or "").strip()
    except SetupError:
        raise
    except Exception as e:
        raise friendly_error(e)


def clear_cache(spreadsheet_id: str) -> None:
    load_pin.clear(spreadsheet_id)
    load_book.clear(spreadsheet_id)


def header_positions(header: list) -> dict:
    """標題名稱 → 欄位位置；比對時忽略前後空白與全形／半形差異（例如「姓名 」也視為「姓名」）。"""
    cleaned = [unicodedata.normalize("NFKC", str(h)).strip() for h in header]
    return {name: cleaned.index(name) for name in COLUMNS if name in cleaned}


# 快取以 spreadsheet_id 區分，不同客戶的試算表不會互相取用；讀取失敗不會被快取
@st.cache_data(ttl=CACHE_SECONDS, max_entries=50, show_spinner="讀取名冊中…")
def load_book(spreadsheet_id: str) -> dict:
    """讀取整張表；DataFrame 的 index 即為該筆資料在試算表中的實際列號（標題列為第 1 列）。"""
    try:
        sheet, _ = open_worksheets(spreadsheet_id)
        # get_all_values 一律回傳字串，電話 0912… 不會被轉成數字而遺失開頭 0
        values = sheet.get_all_values()
    except SetupError:
        raise
    except Exception as e:
        raise friendly_error(e)
    title = getattr(sheet, "title", "第一個分頁")
    if not values:
        raise SetupError(f"已連線，但試算表的「{title}」分頁是空的", "程式讀取的是試算表的**第一個分頁**，請確認資料放在最左邊的分頁。")
    header = values[0]
    pos = header_positions(header)
    if "姓名" not in pos:
        found = "、".join(h for h in header if str(h).strip()) or "（空白）"
        raise SetupError(
            f"「{title}」分頁的第一列找不到「姓名」欄",
            f"第一列必須是標題：**姓名、電話、地址、備註**。\n\n目前讀到的第一列是：{found}\n\n"
            "若資料在其他分頁，請把它移到最左邊。",
        )
    records, row_numbers, raw_rows = [], [], {}
    for sheet_row, cells in enumerate(values[1:], start=2):
        if not any(c.strip() for c in cells):
            continue
        records.append({name: (cells[pos[name]] if name in pos and pos[name] < len(cells) else "") for name in COLUMNS})
        row_numbers.append(sheet_row)
        raw_rows[sheet_row] = cells
    return {
        "df": pd.DataFrame(records, columns=COLUMNS, index=row_numbers).fillna("").astype(str),
        "header": header,
        "raw_rows": raw_rows,  # 列號 → 整列原始內容，刪除前用來確認沒有刪錯列
        "read_at": datetime.now(TAIPEI).strftime("%Y/%m/%d %H:%M:%S"),
    }


def pin_matches(stored: str, pin: str) -> bool:
    return bool(stored) and hmac.compare_digest(stored.encode(), pin.strip().encode())


def link_key(spreadsheet_id: str, pin: str) -> str:
    """專屬網址用的鑰匙：以服務帳號私鑰簽章，無法反推密碼；沒有期限，改密碼（或更換服務帳號私鑰）後才失效。"""
    secret = load_service_account_info()["private_key"].encode()
    message = json.dumps(["people-link-v1", spreadsheet_id, pin]).encode()
    return base64.urlsafe_b64encode(hmac.digest(secret, message, "sha256")[:24]).decode()


def key_matches(spreadsheet_id: str, stored: str, key: str) -> bool:
    return bool(stored) and hmac.compare_digest(link_key(spreadsheet_id, stored).encode(), key.encode())


def sk(name: str) -> str:
    """session_state／元件 key 一律加上目前的 spreadsheet_id，避免不同客戶的連結互相串資料。"""
    return f"{name}_{SPREADSHEET_ID}"


def norm_text(value: str) -> str:
    """搜尋用正規化：全形→半形、英文不分大小寫、忽略所有空白。"""
    return "".join(unicodedata.normalize("NFKC", str(value)).lower().split())


def only_digits(value: str) -> str:
    return "".join(ch for ch in unicodedata.normalize("NFKC", str(value)) if ch.isdigit())


def search_mask(df: pd.DataFrame, query: str) -> pd.Series:
    q = norm_text(query)
    mask = df.apply(lambda col: col.map(norm_text).str.contains(q, regex=False)).any(axis=1)
    # 輸入的是電話號碼（只有數字與 - 空白 括號 +）：電話比對時忽略分隔符號
    if q and all(ch.isdigit() or ch in "-()+" for ch in q):
        digits = only_digits(q)
        if digits:
            mask |= df["電話"].map(only_digits).str.contains(digits, regex=False)
    return mask


def esc(value) -> str:
    return html.escape(str(value))


def norm_address(value: str) -> str:
    return "".join(str(value).split())


def phone_html(phone: str) -> str:
    # 電話做成可點擊連結，平板／手機上點一下即可撥號
    digits = "".join(ch for ch in phone if ch.isdigit() or ch == "+")
    return f"<a href='tel:{digits}'>{esc(phone)}</a>" if digits else esc(phone)


def card_body_html(row, others: pd.DataFrame) -> str:
    rows = [("📞 電話", phone_html(row["電話"])), ("📍 地址", esc(row["地址"]))]
    if row["備註"].strip():
        rows.append(("📝 備註", esc(row["備註"])))
    body = "".join(
        f"<div class='card-row'><span class='card-label'>{label}</span><span class='card-value'>{value or '—'}</span></div>"
        for label, value in rows
    )
    related = ""
    if not others.empty:
        items = "".join(
            f"<div class='related-item'><b>{esc(o['姓名'])}</b>　{phone_html(o['電話'])}"
            + (f"<br><span style='color:#8A7A63'>{esc(o['備註'])}</span>" if o["備註"].strip() else "")
            + "</div>"
            for _, o in others.iterrows()
        )
        related = f"<div class='related'><div class='related-title'>🏠 同地址其他關聯資料（{len(others)} 筆）</div>{items}</div>"
    return f"<div class='card'>{body}{related}</div>"


def missing_column(header: list, values: dict) -> str | None:
    """有填內容、但試算表沒有對應標題的欄位：先擋下來，避免客戶以為已經存好。"""
    pos = header_positions(header)
    lost = [name for name in COLUMNS if values[name] and name not in pos]
    return f"試算表第一列沒有「{'、'.join(lost)}」這個標題，請先補上再儲存。" if lost else None


def save_row(header: list, sheet_row: int, original: dict, updated: dict) -> str | None:
    """只更新有改到的儲存格；寫入前先確認該列仍是原資料，避免改到別人剛改過或已錯位的列。回傳錯誤訊息或 None。"""
    pos = header_positions(header)
    if error := missing_column(header, updated):
        return error
    try:
        sheet, _ = open_worksheets(SPREADSHEET_ID)
        current = sheet.row_values(sheet_row)
        current = current + [""] * (len(header) - len(current))
        if any(current[pos[name]] != original[name] for name in pos):
            return f"這筆資料已在其他地方被修改或移動，為避免覆蓋錯誤，已取消儲存。請按「{RESET_LABEL}」後重新搜尋再編輯。"
        sheet.batch_update(
            [{"range": rowcol_to_a1(sheet_row, i + 1), "values": [[updated[name]]]}
             for name, i in pos.items() if updated[name] != original[name]],
            value_input_option="RAW",
        )
    except SetupError as e:
        return e.title
    except Exception as e:
        return friendly_error(e, writing=True).title
    load_book.clear(SPREADSHEET_ID)
    return None


def add_row(header: list, values: dict) -> str | None:
    """依試算表實際的標題位置新增一列。回傳錯誤訊息或 None。"""
    if error := missing_column(header, values):
        return error
    cells = [""] * len(header)
    for name, i in header_positions(header).items():
        cells[i] = values[name]
    try:
        open_worksheets(SPREADSHEET_ID)[0].append_row(cells, value_input_option="RAW")
    except SetupError as e:
        return e.title
    except Exception as e:
        return friendly_error(e, writing=True).title
    load_book.clear(SPREADSHEET_ID)
    return None


def strip_tail(cells: list) -> list:
    """去掉列尾的空白儲存格：Google 回傳單列時會省略它們，比對前要先統一。"""
    cells = list(cells)
    while cells and not cells[-1]:
        cells.pop()
    return cells


def delete_row(sheet_row: int, raw: list) -> str | None:
    """刪除試算表中的那一列；刪除前確認該列號的「整列內容」與畫面上那筆完全相同，否則取消。回傳錯誤訊息或 None。"""
    try:
        if sheet_row < 2:
            return "標題列不能刪除。"
        sheet, _ = open_worksheets(SPREADSHEET_ID)
        if strip_tail(sheet.row_values(sheet_row)) != strip_tail(raw):
            return "這筆資料已在其他地方被修改或移動，為避免刪錯，已取消刪除。請重新搜尋後再試一次。"
        sheet.delete_rows(sheet_row)
    except SetupError as e:
        return e.title
    except Exception as e:
        return friendly_error(e, writing=True).title
    finally:
        load_book.clear(SPREADSHEET_ID)
    return None


def _close_deleter() -> None:
    st.session_state.pop(sk("deleting"), None)


def _confirm_delete() -> None:
    # 先取出再刪除：連點兩下「確定刪除」時，第二下已沒有目標，不會多刪一列
    target = st.session_state.pop(sk("deleting"), None)
    if target is None:
        return
    error = delete_row(target["row"], target["raw"])
    if error:
        st.session_state[sk("flash_error")] = error
    else:
        st.session_state[sk("flash")] = "已刪除"


@st.dialog("刪除資料", on_dismiss=_close_deleter)
def delete_dialog(name: str) -> None:
    st.markdown(f"<div class='delete-ask'>確定要刪除『{esc(name)}』這筆資料嗎？<br>刪除後無法復原。</div>",
                unsafe_allow_html=True)
    col_cancel, col_delete = st.columns(2)
    cancelled = col_cancel.button("取消", key=sk("delete_cancel"), width="stretch", on_click=_close_deleter)
    confirmed = col_delete.button("確定刪除", key=sk("delete_confirm"), type="primary", width="stretch",
                                  on_click=_confirm_delete)
    if cancelled or confirmed:
        st.rerun()


def _close_editor() -> None:
    st.session_state.pop(sk("editing"), None)


# 正在編輯的列記在 session_state 的 editing；按 ✕ 或點視窗外關閉時一併清除，避免下次重新整理又跳出
@st.dialog("✏️ 編輯客戶資料", on_dismiss=_close_editor)
def edit_dialog(header: list, sheet_row: int, original: dict) -> None:
    with st.form(sk("edit_form"), border=False):
        name = st.text_input("姓名 *", value=original["姓名"], autocomplete="off")
        phone = st.text_input("電話", value=original["電話"], autocomplete="off")
        address = st.text_input("地址", value=original["地址"], autocomplete="off")
        remark = st.text_area("備註", value=original["備註"])
        col_save, col_cancel = st.columns(2)
        saved = col_save.form_submit_button("💾 儲存", type="primary", width="stretch")
        cancelled = col_cancel.form_submit_button("取消", width="stretch")
    if cancelled:
        _close_editor()
        st.rerun()
    if saved:
        updated = {"姓名": name.strip(), "電話": phone.strip(), "地址": address.strip(), "備註": remark.strip()}
        if not updated["姓名"]:
            st.error("姓名不可空白。")
            return
        if updated != original:
            error = save_row(header, sheet_row, original, updated)
            if error:
                st.error(error)
                return
            st.session_state[sk("flash")] = f"已更新：{updated['姓名']}"
        _close_editor()
        st.rerun()


def _close_adder() -> None:
    st.session_state.pop(sk("adding"), None)


@st.dialog("➕ 新增客戶", on_dismiss=_close_adder)
def add_dialog(header: list) -> None:
    with st.form(sk("add_form"), border=False):
        new_name = st.text_input("姓名 *", autocomplete="off")
        new_phone = st.text_input("電話", autocomplete="off")
        new_address = st.text_input("地址", autocomplete="off")
        new_remark = st.text_area("備註")
        col_save, col_cancel = st.columns(2)
        saved = col_save.form_submit_button("✅ 確認新增", type="primary", width="stretch")
        cancelled = col_cancel.form_submit_button("取消", width="stretch")
    if cancelled:
        _close_adder()
        st.rerun()
    if saved:
        if not new_name.strip():
            st.error("請至少填寫姓名。")
            return
        error = add_row(header, {"姓名": new_name.strip(), "電話": new_phone.strip(),
                                 "地址": new_address.strip(), "備註": new_remark.strip()})
        if error:
            st.error(error)
            return
        # 重新執行讓資料重新讀取，新客戶立刻可被搜尋到
        st.session_state[sk("flash")] = f"已新增客戶：{new_name.strip()}"
        _close_adder()
        st.rerun()


def render_search(header: list, df: pd.DataFrame, raw_rows: dict) -> None:
    with st.container(key="searchbar"):
        col_input, col_btn, col_add = st.columns([5, 1.4, 1.4], vertical_alignment="bottom")
    with col_input:
        # autocomplete="off"：不讓瀏覽器顯示搜尋歷史
        query = st.text_input(
            "搜尋",
            placeholder="輸入關鍵字立即尋找...",
            autocomplete="off",
            label_visibility="collapsed",
            key=sk("query"),
        ).strip().lower()
    with col_btn:
        # 點按鈕會讓輸入框失去焦點並送出，平板上不必找鍵盤的 Enter
        st.button("🔍 搜尋", key=sk("do_search"), width="stretch")
    with col_add:
        if st.button("➕ 新增", key=sk("open_add"), width="stretch"):
            open_dialog("adding", True)

    # 同一時間只能開一個對話框
    if st.session_state.get(sk("adding")):
        add_dialog(header)

    if df.empty:
        st.info("名冊目前沒有任何資料，可按「➕ 新增」加入第一筆。")
        return
    if not query:
        return

    mask = search_mask(df, query)
    result = df[mask]
    if result.empty:
        st.info("沒有找到符合的客戶資料。")
        return

    # 換關鍵字時頁碼重設為第 1 頁；只記住「目前這一個」關鍵字用來比對，不保留任何搜尋歷史
    pages = (len(result) - 1) // PAGE_SIZE + 1
    if st.session_state.get(sk("pager_query")) != query:
        st.session_state[sk("pager_query")] = query
        st.session_state[sk("page")] = 1
    st.session_state[sk("page")] = min(max(st.session_state.get(sk("page"), 1), 1), pages)
    start = (st.session_state[sk("page")] - 1) * PAGE_SIZE
    page_rows = result.iloc[start:start + PAGE_SIZE]

    addr_key = df["地址"].map(norm_address)
    with st.container(key="cards"):
        for sheet_row, row in page_rows.iterrows():
            key = addr_key[sheet_row]
            others = df[(addr_key == key) & (df.index != sheet_row)] if key else df.iloc[0:0]
            with st.container(key=sk(f"card_{sheet_row}")):
                # 卡片標題列：姓名在左、編輯與刪除按鈕在右上角
                col_name, col_edit, col_del = st.columns([4, 1, 1], vertical_alignment="center")
                col_name.markdown(f"<div class='card-title'>👤 {esc(row['姓名'])}</div>", unsafe_allow_html=True)
                if col_edit.button("✏️ 編輯", key=sk(f"edit_{sheet_row}"), width="stretch"):
                    open_dialog("editing", {"row": sheet_row, "original": row.to_dict()})
                if col_del.button("刪除", key=sk(f"del_{sheet_row}"), width="stretch"):
                    # 記住試算表的真實列號與整列內容，與搜尋結果的順序、頁碼無關
                    open_dialog("deleting", {"row": sheet_row, "name": row["姓名"], "raw": raw_rows[sheet_row]})
                st.markdown(card_body_html(row, others), unsafe_allow_html=True)
                # 覆蓋整張卡片、看不見的點擊區：點卡片任何地方就放大檢視（編輯、刪除按鈕與電話連結疊在它上層，仍可單獨點）
                if st.button("放大檢視", key=sk(f"cardopen_{sheet_row}"), width="stretch"):
                    open_dialog("viewing", sheet_row)

    if pages > 1:
        render_pager(pages)

    # 同一時間只開一個視窗（浮動檢視、編輯或刪除確認）
    viewing = st.session_state.get(sk("viewing"))
    editing = st.session_state.get(sk("editing"))
    deleting = st.session_state.get(sk("deleting"))
    if viewing is not None and viewing in df.index:
        key = addr_key[viewing]
        others = df[(addr_key == key) & (df.index != viewing)] if key else df.iloc[0:0]
        render_viewer(viewing, df.loc[viewing].to_dict(), others)
    elif editing and not st.session_state.get(sk("adding")):
        edit_dialog(header, editing["row"], editing["original"])
    elif deleting and not st.session_state.get(sk("adding")):
        delete_dialog(deleting["name"])


DIALOG_KEYS = ("adding", "editing", "viewing", "deleting")


def open_dialog(name: str, value) -> None:
    """開啟某個對話框前先清掉其他對話框的狀態，確保畫面上只會有一個。"""
    for k in DIALOG_KEYS:
        st.session_state.pop(sk(k), None)
    st.session_state[sk(name)] = value


def _close_viewer() -> None:
    st.session_state.pop(sk("viewing"), None)


def render_viewer(sheet_row: int, row: dict, others: pd.DataFrame) -> None:
    """放大檢視：可拖曳的浮動視窗（不遮住背後畫面，可邊看邊捲動、點其他卡片直接換一筆）。"""
    with st.container(key="floatview"):
        with st.container(key="float_header"):
            col_name, col_close = st.columns([5, 1], vertical_alignment="center")
        col_name.markdown(
            f"<div class='float-handle'><div class='float-grip'>⠿ 按住此列可拖曳</div>"
            f"<div class='detail-name'>👤 {esc(row['姓名'])}</div></div>",
            unsafe_allow_html=True,
        )
        col_close.button("✕", key=sk("float_close"), help="關閉", on_click=_close_viewer)
        render_detail(sheet_row, row, others)


def render_detail(sheet_row: int, row: dict, others: pd.DataFrame) -> None:
    fields = [("📞 電話", phone_html(row["電話"])), ("📍 地址", esc(row["地址"])), ("📝 備註", esc(row["備註"]))]
    body = "".join(
        f"<div class='detail-field'><div class='detail-label'>{label}</div>"
        f"<div class='detail-value'>{value or '—'}</div></div>"
        for label, value in fields
    )
    related = ""
    if not others.empty:
        items = "".join(
            f"<div class='detail-related-item'><b>{esc(o['姓名'])}</b>　{phone_html(o['電話'])}"
            + (f"<div class='detail-related-note'>{esc(o['備註'])}</div>" if o["備註"].strip() else "")
            + "</div>"
            for _, o in others.iterrows()
        )
        related = (f"<div class='detail-related'><div class='detail-label'>🏠 同地址其他關聯資料（{len(others)} 筆）</div>"
                   f"{items}</div>")
    st.markdown(f"<div class='detail'>{body}{related}</div>", unsafe_allow_html=True)
    # 用 on_click 回呼：在本次重繪前就切換狀態，浮動視窗關閉、編輯對話框同一次打開
    with st.container(key="float_actions"):
        col_edit, col_close = st.columns(2)
    col_edit.button("✏️ 編輯這筆", key=sk("view_to_edit"), type="primary", width="stretch",
                    on_click=open_dialog, args=("editing", {"row": sheet_row, "original": row}))
    col_close.button("✕ 關閉", key=sk("view_close"), width="stretch", on_click=_close_viewer)


def _shift_page(delta: int) -> None:
    st.session_state[sk("page")] += delta


def render_pager(pages: int) -> None:
    page = st.session_state[sk("page")]
    with st.container(key="pager"):
        col_prev, col_jump, col_next = st.columns([1, 1.3, 1])
        with col_prev:
            st.button("◀ 上一頁", key=sk("page_prev"), width="stretch",
                      disabled=page <= 1, on_click=_shift_page, args=(-1,))
        with col_jump:
            # 下拉選單綁定 session_state 的 page，可直接跳到任一頁
            st.selectbox("跳頁", options=list(range(1, pages + 1)), key=sk("page"),
                         format_func=lambda p: f"第 {p} / {pages} 頁", label_visibility="collapsed")
        with col_next:
            st.button("下一頁 ▶", key=sk("page_next"), width="stretch",
                      disabled=page >= pages, on_click=_shift_page, args=(1,))


def copy_box(text: str, button: str) -> None:
    st.html(f"<div class='copy-box'><span class='copy-text'>{esc(text)}</span>"
            f"<button type='button' data-copy='{esc(text)}'>{esc(button)}</button></div>")


def render_share_guide(email: str) -> None:
    st.markdown("**先把名冊共用給系統**：打開您的 Google 試算表，按右上角「共用」，貼上這個系統信箱，權限選「編輯者」。")
    copy_box(email, "📋 複製信箱")


def personal_url(spreadsheet_id: str, pin: str) -> str:
    # 鑰匙放在 # 後面：瀏覽器不會把這段傳給 GitHub Pages，由入口頁轉交給查詢系統
    return f"{ENTRY_URL}#{urlencode({'sheet': spreadsheet_id, 'key': link_key(spreadsheet_id, pin)})}"


def qr_png(text: str) -> bytes:
    buffer = io.BytesIO()
    segno.make(text, error="m", micro=False).save(buffer, kind="png", scale=8, border=4)
    return buffer.getvalue()


def render_home(email: str) -> None:
    """首頁：貼上試算表網址 → 產生專屬網址。此時尚未讀取任何客戶的名冊。"""
    render_share_guide(email)
    st.caption("如果您的名冊是 Excel 檔，請先用 Google 試算表打開，按「檔案」→「另存為 Google 試算表」。")
    with st.form("home_form", border=False):
        raw = st.text_input("貼上整串 Google 試算表網址", autocomplete="off",
                            placeholder="https://docs.google.com/spreadsheets/d/...")
        pin = st.text_input("簡單密碼（選填）", autocomplete="off", max_chars=30,
                            help="密碼會存放在您試算表的「系統設定」分頁（沒有會自動新增）。留空時，系統會幫您產生一組 6 位數密碼。").strip()
        st.caption("密碼會以明碼存放在您的試算表裡，請不要使用其他帳號的密碼。")
        submitted = st.form_submit_button("🔗 產生我的專屬網址", type="primary", width="stretch")
    if submitted:
        spreadsheet_id = extract_sheet_id(raw)
        if not spreadsheet_id:
            st.error(BAD_URL_MSG)
            return
        clear_cache(spreadsheet_id)
        try:
            stored = load_pin(spreadsheet_id)
            if stored and not pin_matches(stored, pin):
                time.sleep(1)
                st.error("這份名冊已經設定過密碼，請在上面輸入原本的密碼。忘記的話，可到試算表的「系統設定」分頁查看。")
                return
            load_book(spreadsheet_id)  # 先確認名冊讀得到、標題正確，再寫入密碼
            auto_pin = not stored and not pin
            if auto_pin:
                pin = f"{secrets.randbelow(10**6):06d}"
            if not stored:
                save_pin(spreadsheet_id, pin)
        except SetupError as err:
            show_error(err)
            return
        render_link(spreadsheet_id, pin, auto_pin)


def render_link(spreadsheet_id: str, pin: str, auto_pin: bool) -> None:
    st.success("您的專屬網址做好了！" + (f"您沒有填密碼，系統已幫您設定一組：{pin}" if auto_pin else ""))
    url = personal_url(spreadsheet_id, pin)
    st.markdown("**📱 手機、平板：用相機掃描，再照畫面加入主畫面**")
    st.image(qr_png(url), width=280)
    st.markdown("**💬 或複製連結，用 LINE 傳給對方點開**")
    copy_box(url, "📋 一鍵複製")
    st.warning(LINK_WARNING + "若連結外流，請到試算表的「系統設定」分頁更改密碼，再重新產生網址。", icon="🔑")
    st.button("➡️ 直接進入查詢", key=f"home_enter_{spreadsheet_id}", type="primary", width="stretch",
              on_click=st.query_params.from_dict, args=({"sheet": spreadsheet_id, "key": link_key(spreadsheet_id, pin)},))


def show_error(err: SetupError) -> None:
    st.error(err.title)
    if err.hint:
        st.markdown(err.hint)


def _refresh() -> None:
    clear_cache(SPREADSHEET_ID)


def _reset() -> None:
    """把這個分頁的查詢畫面歸零並重新讀取名冊；session_state 每個分頁各自獨立，不影響其他裝置的畫面。

    必須以 on_click 呼叫：callback 在元件建立前執行，才能清空搜尋框的值。
    """
    st.session_state[sk("query")] = ""
    for name in (*DIALOG_KEYS, "pager_query", "page", "flash", "flash_error"):
        st.session_state.pop(sk(name), None)
    clear_cache(SPREADSHEET_ID)


def _submit_pin() -> None:
    # 只暫存在伺服器端等待核對，不寫進網址
    st.session_state[sk("pin_try")] = st.session_state.get(sk("pin_input"), "").strip()


st.html("<p class='app-title'>📋 資料查詢</p>")

# 目前網址指定的試算表；所有快取與 session_state 都以它區分
SHEET_PARAM = st.query_params.get("sheet", "").strip()
SPREADSHEET_ID = extract_sheet_id(SHEET_PARAM) or ""

try:
    SA_EMAIL = service_account_email()
    init_client()
except SetupError as err:
    show_error(err)
    st.stop()

if not SPREADSHEET_ID:
    with st.container(key="home"):
        if SHEET_PARAM:
            st.error(BAD_URL_MSG)
        render_home(SA_EMAIL)
    st.stop()

def stop_with_error(err: SetupError) -> None:
    with st.container(key="home"):
        render_share_guide(SA_EMAIL)
        show_error(err)
        st.button("🔄 重新整理資料", key=sk("retry"), type="primary", on_click=_refresh)
        st.button("回首頁重新貼網址", key=sk("go_home"), on_click=st.query_params.clear)
    st.stop()


def require_pin() -> None:
    """核對網址鑰匙或密碼，不通過就停在這裡（此時尚未讀取名冊）。"""
    # 舊版網址帶的是明碼密碼：先從網址列移除，核對正確後換成鑰匙
    old_pin = st.query_params.get("pin", "").strip()
    if "pin" in st.query_params:
        del st.query_params["pin"]
    pin = st.session_state.pop(sk("pin_try"), "") or old_pin
    key = st.query_params.get("key", "").strip()
    stored = load_pin(SPREADSHEET_ID)
    if stored is None:
        raise SetupError(PIN_TAB_MISSING_MSG)
    if not stored:
        raise SetupError(PIN_EMPTY_MSG)
    if key_matches(SPREADSHEET_ID, stored, key):
        return
    if pin_matches(stored, pin):
        st.query_params["key"] = link_key(SPREADSHEET_ID, stored)
        return
    with st.container(key="home"):
        if pin:
            time.sleep(1)
            st.error("密碼不對，請再輸入一次。")
        elif key:
            time.sleep(1)
            st.error("這個連結已經失效（密碼可能改過了），請輸入新的密碼，或向管理者索取新連結。")
        with st.form(sk("pin_form"), border=False):
            st.text_input("這份名冊有設定密碼，請輸入密碼", type="password", key=sk("pin_input"))
            st.form_submit_button("進入查詢", type="primary", width="stretch", on_click=_submit_pin)
    st.stop()


try:
    require_pin()
    book = load_book(SPREADSHEET_ID)
except SetupError as err:
    stop_with_error(err)

with st.container(key="statusbar"):
    col_status, col_refresh = st.columns([2, 1], vertical_alignment="center")
    col_status.markdown(
        f"<div class='status-text'>🕒 最後讀取時間：{book['read_at']}<br>"
        "多機可同時查詢，修改或新增請由單一裝置操作</div>",
        unsafe_allow_html=True,
    )
    col_refresh.button(RESET_LABEL, key=sk("reset"), width="stretch", on_click=_reset,
                       help="清空搜尋條件並重新載入最新資料，只影響這台裝置的畫面")

if sk("flash") in st.session_state:
    st.toast(st.session_state.pop(sk("flash")), icon="✅")

if sk("flash_error") in st.session_state:
    st.error(st.session_state.pop(sk("flash_error")))

render_search(book["header"], book["df"], book["raw_rows"])
