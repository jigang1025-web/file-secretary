"""파일 정리 비서 대시보드 (Streamlit).

API 서버(FastAPI)를 REST로 호출해서 화면에 보여 주는 '클라이언트'다.
실행: streamlit run app.py  →  http://localhost:8501
"""
from __future__ import annotations

import hashlib
import hmac
import json
import html
import os
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pandas as pd
import requests
import streamlit as st
import streamlit.components.v1 as components

API_URL = os.getenv("API_URL", "http://localhost:8000").rstrip("/")         # 컨테이너 안에서는 http://api:8000
PUBLIC_API_URL = os.getenv("PUBLIC_API_URL", "http://localhost:8000").rstrip("/")  # 브라우저에서 여는 주소
API_KEY = os.getenv("SECRETARY_API_KEY", "")
KST = ZoneInfo("Asia/Seoul")

PATTERNS = {
    "date_title": "날짜_제목  (2026-11-09_기말 프로젝트 안내.pdf)",
    "title_date": "제목_날짜  (기말 프로젝트 안내_2026-11-09.pdf)",
    "title_only": "제목만  (기말 프로젝트 안내.pdf)",
}
STATUS_LABEL = {"moved": "옮김", "skipped": "건너뜀", "undone": "되돌림", "undo_failed": "되돌리기 실패"}
EXT_LABEL = {"pdf": "PDF", "jpg": "IMG", "jpeg": "IMG", "png": "IMG", "gif": "IMG", "webp": "IMG", "heic": "IMG",
             "doc": "DOC", "docx": "DOC", "hwp": "HWP", "hwpx": "HWP", "txt": "TXT", "md": "TXT",
             "xls": "XLS", "xlsx": "XLS", "csv": "XLS", "ppt": "PPT", "pptx": "PPT",
             "zip": "ZIP", "7z": "ZIP", "rar": "ZIP", "exe": "EXE", "msi": "EXE", "dmg": "EXE",
             "mp3": "AUD", "m4a": "AUD", "wav": "AUD", "mp4": "VID", "mov": "VID"}

st.set_page_config(page_title="파일 정리 비서", page_icon="🗂️", layout="wide", initial_sidebar_state="collapsed")

# ---------------------------------------------------------------------------
# 디자인 (앰버 + 크림). 색은 여기 :root 변수만 바꾸면 전체가 바뀐다.
# ---------------------------------------------------------------------------
st.markdown("""
<style>
@import url("https://cdn.jsdelivr.net/gh/orioncactus/pretendard@v1.3.9/dist/web/variable/pretendardvariable-dynamic-subset.min.css");
:root {
  --bg: #FBF6EE; --card: #FFFDF9; --ink: #292524; --sub: #857A6E; --line: #EDE3D3;
  --acc: #D97706; --acc-hover: #B45309; --acc-soft: #FEF3C7; --acc-ink: #92400E;
  --done: #78350F; --done-soft: #F5E6D3; --muted-soft: #F5EEE2; --warn: #9A3412; --warn-soft: #FFEDD5;
}
html {font-size: 16px;}
html, body, .stApp, .stApp button, .stApp input, .stApp textarea {
  font-family: "Pretendard Variable", "Pretendard", "Noto Sans KR", "Apple SD Gothic Neo", "Malgun Gothic", system-ui, sans-serif;
  letter-spacing: -0.01em;}
.stApp {background: var(--bg); color: var(--ink);}
header[data-testid="stHeader"], [data-testid="stSidebar"], [data-testid="stSidebarCollapsedControl"],
[data-testid="stHeaderActionElements"] {display: none !important;}
h1, h2, h3, h4, h5 {color: var(--ink); letter-spacing: -0.02em;}
.stApp a {color: var(--acc-ink);}

/* ---- 레이아웃: 위에 고정된 상단 바(로고) + 왼쪽에 고정된 세로 메뉴(탭) ---- */
:root {--top-h: 64px; --nav-w: 220px;}
.block-container {max-width: calc(1400px + var(--nav-w)) !important; margin-left: 0 !important;
                  padding: calc(var(--top-h) + 28px) 2.5rem 3rem calc(var(--nav-w) + 2.5rem) !important;}
.fs-top {position: fixed; left: 0; top: 0; width: 100vw; height: var(--top-h); z-index: 40;
         background: var(--card); border-bottom: 1px solid var(--line);}
.fs-top .in {height: var(--top-h); padding: 0 24px; display: flex; align-items: center;}
.fs-brand {display: flex; align-items: center; gap: 10px; font-weight: 800; font-size: 1.15rem; white-space: nowrap;}
.fs-logo {width: 30px; height: 30px; border-radius: 9px; background: var(--acc); color: #fff; display: grid;
          place-items: center; font-size: .95rem; font-weight: 800;}
.fs-pills {margin-left: auto; display: flex; gap: 8px; flex-wrap: wrap; justify-content: flex-end;}
.fs-pill {display: flex; align-items: center; gap: 7px; border: 1px solid var(--line); background: var(--bg);
          border-radius: 999px; padding: 6px 12px; font-size: .8rem; color: #57534E; font-weight: 600; white-space: nowrap;}
.fs-dot {width: 8px; height: 8px; border-radius: 50%; background: var(--acc);}
.fs-dot.off {background: #C9BFB2;}
.fs-dot.busy {background: var(--acc); animation: fs-blink 1.2s infinite;}
@keyframes fs-blink {50% {opacity: .25;}}

div[data-testid="stTabs"] [role="tablist"] {position: fixed !important; left: 0; top: var(--top-h); bottom: 0; z-index: 30;
  width: var(--nav-w); box-sizing: border-box; margin: 0 !important; padding: 24px 16px;
  display: flex; flex-direction: column; align-items: stretch; gap: 6px;
  background: var(--card); border: 0 !important; border-right: 1px solid var(--line) !important; box-shadow: none !important;}
div[data-testid="stTabs"] [role="tablist"]::before, div[data-testid="stTabs"] [role="tablist"]::after {display: none !important;}
div[data-testid="stTabs"] > div > div:first-child {border: 0 !important; box-shadow: none !important;}
div[data-testid="stTabs"] .react-aria-SelectionIndicator {display: none !important;}
div[data-testid="stTab"] {padding: 12px 16px !important; border-radius: 10px; height: auto; background: transparent;
  margin: 0 !important; width: 100%; box-sizing: border-box; justify-content: flex-start;}
div[data-testid="stTab"] p {font-size: 1rem !important; font-weight: 600; color: var(--sub); display: flex; align-items: center; gap: 10px;}
div[data-testid="stTab"] p span[role="img"] {font-size: 1.3rem !important; color: inherit;}
div[data-testid="stTab"]:hover {background: var(--muted-soft);}
div[data-testid="stTab"]:hover p {color: var(--ink);}
div[data-testid="stTab"][aria-selected="true"] {background: var(--acc-soft);}
div[data-testid="stTab"][aria-selected="true"] p {color: var(--acc-ink);}

/* 좁은 화면(크게 확대했을 때): 왼쪽 메뉴를 아이콘만 남겨 폭을 줄인다 */
@media (max-width: 900px) {
  :root {--nav-w: 72px;}
  .block-container {padding-left: calc(var(--nav-w) + 1.25rem) !important; padding-right: 1.25rem !important;}
  div[data-testid="stTabs"] [role="tablist"] {padding: 20px 10px;}
  div[data-testid="stTab"] {justify-content: center; padding: 12px 0 !important;}
  div[data-testid="stTab"] p {font-size: 0 !important; gap: 0;}
  div[data-testid="stTab"] p span[role="img"] {font-size: 1.5rem !important;}
}

/* ---- 버튼 ---- */
.stApp button[kind="primary"], .stApp button[kind="primaryFormSubmit"], .stApp button[data-testid^="stBaseButton-primary"] {
  background: var(--acc); border-color: var(--acc); color: #fff; font-weight: 700; border-radius: 11px;
  box-shadow: 0 4px 14px rgba(217, 119, 6, .28);}
.stApp button[kind="primary"]:hover, .stApp button[kind="primaryFormSubmit"]:hover {background: var(--acc-hover); border-color: var(--acc-hover); color: #fff;}
.stApp button[kind="primary"]:disabled, .stApp button[data-testid^="stBaseButton-primary"]:disabled {
  background: #E7DFD3; border-color: #E7DFD3; color: #9A8F80; box-shadow: none; cursor: not-allowed;}
.stApp button[kind="secondary"], .stApp button[kind="secondaryFormSubmit"], .stApp [data-testid="stDownloadButton"] button {
  background: var(--card); border: 1px solid var(--line); color: #44403C; font-weight: 700; border-radius: 11px;}
.stApp button[kind="secondary"]:hover, .stApp [data-testid="stDownloadButton"] button:hover {border-color: var(--acc); color: var(--acc-ink);}
.stApp button p {font-weight: 700;}

/* ---- 카드·입력·표 ---- */
.stApp [class*="st-key-card"] {background: var(--card); border-radius: 16px !important; border-color: var(--line) !important;}
div[data-testid="stExpander"] details {border: 1px solid var(--line); border-radius: 14px; background: var(--card);}
div[data-testid="stExpander"] summary p {font-weight: 600;}
div[data-testid="stDataFrame"], div[data-testid="stDataEditor"] {border: 1px solid var(--line); border-radius: 14px; overflow: hidden; background: var(--card);}
.stApp input, .stApp textarea {border-radius: 10px !important;}
div[data-testid="stCode"] pre {border-radius: 12px;}

/* ---- 진행 단계 ---- */
.fs-steps {display: flex; gap: 10px; margin-bottom: 24px;}
.fs-step {flex: 1; display: flex; align-items: center; gap: 12px; padding: 14px 16px; border-radius: 14px;
          border: 1px solid var(--line); background: var(--card); color: var(--sub); font-weight: 600;}
.fs-step .n {width: 26px; height: 26px; border-radius: 50%; display: grid; place-items: center; font-size: .8rem;
             background: var(--muted-soft); color: var(--sub); font-weight: 700; flex: none;}
.fs-step.done {color: #44403C;} .fs-step.done .n {background: var(--done); color: #fff;}
.fs-step.on {border-color: #F59E0B; background: var(--acc-soft); color: var(--acc-ink);}
.fs-step.on .n {background: var(--acc); color: #fff;}
.fs-h {font-size: 1.45rem; font-weight: 800; margin: 0 0 4px; letter-spacing: -0.02em;}
.fs-lead {color: var(--sub); margin: 0 0 20px;}
.fs-lead b {color: var(--ink);}

/* ---- 숫자 카드 ---- */
.fs-kpis {display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap: 12px; margin-bottom: 22px;}
.fs-kpi {background: var(--card); border: 1px solid var(--line); border-radius: 16px; padding: 16px 18px;}
.fs-kpi small {color: var(--sub); font-weight: 600; font-size: .82rem;}
.fs-kpi b {display: block; font-size: 1.9rem; margin-top: 2px; letter-spacing: -0.03em; color: var(--ink);}
.fs-kpi.hl {background: var(--acc-soft); border-color: #FCD34D;} .fs-kpi.hl small {color: var(--acc-ink);}
.fs-kpi.hl b {color: var(--acc-hover);}

/* ---- 폴더 나무 ---- */
.fs-cmp {display: grid; grid-template-columns: 1fr 40px 1fr; margin-bottom: 22px;}
.fs-arrow {display: grid; place-items: center; color: #B8AC9C; font-size: 1.4rem;}
.fs-panel {background: var(--card); border: 1px solid var(--line); border-radius: 16px; padding: 18px 20px; min-width: 0;}
.fs-ph {margin: 0 0 12px; font-size: .88rem; color: var(--sub); font-weight: 700; display: flex; justify-content: space-between;}
@media (max-width: 900px) {.fs-cmp {grid-template-columns: 1fr;} .fs-arrow {transform: rotate(90deg); height: 36px;}}
.fs-tree {font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: .84rem; line-height: 1.75;
          white-space: pre; overflow-x: auto; max-height: 460px; overflow-y: auto; color: #44403C;}
.fs-tree .dir {color: var(--acc-ink); font-weight: 700;}
.fs-tree .muted {color: #B0A595;}

/* ---- 알림 상자 (초록·파랑 기본 알림 대신) ---- */
.fs-note {border-radius: 14px; padding: 14px 18px; margin: 0 0 16px; border: 1px solid var(--line); background: var(--card);
          font-size: .95rem;}
.fs-note.acc {background: var(--acc-soft); border-color: #FCD34D; color: #78350F;}
.fs-note.done {background: var(--done-soft); border-color: #E7CFAF; color: var(--done);}
.fs-note.warn {background: var(--warn-soft); border-color: #FDBA74; color: var(--warn);}

/* ---- 칩 ---- */
.fs-chip {display: inline-block; border-radius: 999px; padding: 2px 10px; font-size: .76rem; font-weight: 700;
          background: var(--acc-soft); color: var(--acc-ink); margin-right: 5px;}
.fs-chip.g {background: var(--muted-soft); color: #57534E;}
.fs-chip.src {background: var(--done-soft); color: var(--done);}
.fs-chip.lock {background: #44403C; color: #fff;}

/* ---- 하단 고정 버튼 줄 ---- */
[data-testid="stLayoutWrapper"]:has(> .st-key-actionbar) {position: sticky; bottom: 12px; z-index: 20;}
.st-key-actionbar {background: rgba(255, 253, 249, .96);
  backdrop-filter: blur(8px); border: 1px solid var(--line); border-radius: 16px; padding: 12px 16px;
  box-shadow: 0 -6px 24px rgba(41, 37, 36, .06); margin-top: 14px;}
.fs-barnote {color: var(--sub); font-size: .92rem;}
.fs-barnote b {color: var(--ink);}

/* ---- 찾기 ---- */
.st-key-searchbox {background: var(--card); border: 1px solid var(--line); border-radius: 16px; padding: 10px 12px 2px;
  box-shadow: 0 1px 2px rgba(41, 37, 36, .04);}
.st-key-searchbox input {font-size: 1.05rem; background: var(--bg) !important; border: 0 !important; padding: 12px 14px !important;}
.st-key-searchbox [data-baseweb="input"] {border: 0 !important; background: var(--bg) !important; border-radius: 11px !important;}
.st-key-searchbox button {height: 46px;}
.stApp [data-testid="stButtonGroup"] > div {flex-wrap: wrap;}
.stApp [data-testid="stButtonGroup"] button {border-radius: 999px; border: 1px solid var(--line);
  background: var(--card); font-weight: 600;}
.fs-answer {background: var(--card); border: 1px solid var(--line); border-left: 4px solid var(--acc); border-radius: 16px;
            padding: 16px 18px; margin: 12px 0 14px; display: flex; gap: 14px; align-items: flex-start;}
.fs-answer .ai {width: 34px; height: 34px; border-radius: 10px; background: var(--acc); color: #fff; display: grid;
                place-items: center; font-weight: 800; flex: none; font-size: .85rem;}
.fs-answer .a {font-weight: 700; font-size: 1.02rem;}
.fs-answer .meta {color: var(--sub); margin-top: 6px; font-size: .8rem;}
.fs-res {margin-bottom: 6px; background: var(--card); border: 1px solid var(--line); border-radius: 16px; padding: 16px 18px;
         display: grid; grid-template-columns: 44px 1fr; gap: 14px; align-items: start;}
.fs-ico {width: 44px; height: 44px; border-radius: 12px; background: var(--acc-soft); color: var(--acc-ink);
         display: grid; place-items: center; font-weight: 800; font-size: .72rem;}
.fs-res .t {font-weight: 700; font-size: 1.02rem; color: var(--ink) !important; text-decoration: none; display: inline-block;}
.fs-res a.t:hover {color: var(--acc-ink) !important; text-decoration: underline;}
.fs-res .p {color: var(--sub); font-size: .8rem; margin: 2px 0 8px; font-family: ui-monospace, Menlo, Consolas, monospace;
            word-break: break-all;}
.fs-res .s {color: #44403C; margin-top: 8px; font-size: .92rem;}
.fs-res .r {color: var(--sub); margin-top: 4px; font-size: .82rem;}
.fs-sec {font-size: 1.05rem; font-weight: 800; margin: 6px 0 10px;}
</style>
""", unsafe_allow_html=True)


# ---------------------------------------------------------------------------
# Streamlit에 들어 있는 영어 문구(표 메뉴·도구 막대 등)를 한국어로
# Streamlit에는 언어 설정이 없어서, 화면에 나타날 때 글자를 바꿔 준다 (높이 0인 보이지 않는 부품)
# ---------------------------------------------------------------------------
KO_LABELS = {
    "Sort ascending": "오름차순 정렬", "Sort descending": "내림차순 정렬", "Autosize": "너비 자동 맞춤",
    "Pin column": "열 고정", "Unpin column": "열 고정 풀기", "Hide column": "열 숨기기",
    "Show all columns": "모든 열 보기", "Format": "표시 형식", "Automatic": "자동", "Localized": "지역 형식",
    "Download as CSV": "CSV로 내려받기", "Search": "검색", "Fullscreen": "전체 화면",
    "Close fullscreen": "전체 화면 닫기", "Add row": "행 추가", "Delete row": "행 삭제",
    "Delete rows": "행 삭제", "Press Enter to apply": "Enter를 누르면 적용", "Show/hide columns": "열 보이기·숨기기",
    "Copy to clipboard": "복사", "Copied to clipboard": "복사했어요", "Clear search": "검색 지우기",
}
components.html("""
<script>
(function () {
  const doc = window.parent.document;
  if (window.parent.__fsKo) return;           // 이미 붙어 있으면 다시 붙이지 않는다
  window.parent.__fsKo = true;
  const KO = %s;
  const fix = (root) => {
    const walker = doc.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    let n;
    while ((n = walker.nextNode())) {
      const t = n.nodeValue.trim();
      if (KO[t]) n.nodeValue = n.nodeValue.replace(t, KO[t]);
    }
    if (root.querySelectorAll) {
      root.querySelectorAll("[title],[aria-label]").forEach((el) => {
        for (const a of ["title", "aria-label"]) {
          const v = el.getAttribute(a);
          if (v && KO[v]) el.setAttribute(a, KO[v]);
        }
      });
    }
  };
  fix(doc.body);
  new MutationObserver((ms) => ms.forEach((m) => m.addedNodes.forEach((x) => {
    if (x.nodeType === 1) fix(x);
    else if (x.nodeType === 3 && x.parentNode) fix(x.parentNode);
  }))).observe(doc.body, { childList: true, subtree: true });
})();
</script>
""" % json.dumps(KO_LABELS, ensure_ascii=False), height=0)
st.markdown("""<style>
/* 위의 보이지 않는 부품이 자리를 차지하지 않게 */
.stElementContainer:has(> iframe[height="0"]), .element-container:has(iframe[height="0"]) {display: none;}
/* 입력창의 'Press Enter to submit form' 안내는 숨긴다 (Enter로 찾기는 그대로 됨) */
[data-testid="InputInstructions"] {display: none;}
</style>""", unsafe_allow_html=True)


# ---------------------------------------------------------------------------
# API 호출
# ---------------------------------------------------------------------------
def api(method: str, path: str, timeout: int = 60, **kwargs):
    headers = {"X-API-Key": API_KEY} if API_KEY else {}
    try:
        r = requests.request(method, f"{API_URL}{path}", headers=headers, timeout=timeout, **kwargs)
    except requests.RequestException:
        st.error(f"서비스에 연결할 수 없어요. Docker Desktop이 켜져 있는지 확인해 주세요. ({API_URL})")
        st.stop()
    if r.status_code >= 400:
        try:
            detail = r.json().get("detail", r.text)
        except ValueError:
            detail = r.text
        st.error(f"요청을 처리하지 못했어요 ({r.status_code}): {detail}")
        return None
    if r.status_code == 204 or not r.content:
        return {}
    if "application/json" in r.headers.get("content-type", ""):
        return r.json()
    return r.content


def kst(iso: str | None) -> str:
    if not iso:
        return ""
    dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    if dt.tzinfo is None:  # SQLite는 시간대 없이 UTC로 저장한다
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(KST).strftime("%m/%d %H:%M")


def human(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f}{unit}" if unit == "B" else f"{size:.1f}{unit}"
        size /= 1024
    return f"{n}B"


def file_link(file_id: int) -> str:
    """브라우저 새 탭에서 파일을 여는 주소. API 서버가 확인하는 만료 시간 있는 서명을 붙인다 (1시간)."""
    exp = int(time.time()) + 3600
    sig = hmac.new((API_KEY or "local-dev").encode(), f"file:{file_id}:{exp}".encode(), hashlib.sha256).hexdigest()
    return f"{PUBLIC_API_URL}/api/v1/files/{file_id}/open?exp={exp}&sig={sig}"


def plain_summary(text: str) -> str:
    """서버가 붙이는 개발용 표시('(규칙 기반)')는 사용자 화면에서 뺀다."""
    return (text or "").replace("(규칙 기반) ", "").replace("(규칙 기반)", "").strip()


def esc(s) -> str:
    return html.escape(str(s or ""))


def note(text: str, kind: str = "") -> None:
    """초록·파랑 기본 알림 대신 쓰는 알림 상자. text 안의 HTML은 그대로 쓴다."""
    st.markdown(f'<div class="fs-note {kind}">{text}</div>', unsafe_allow_html=True)


def steps(current: int) -> None:
    labels = ["폴더 살펴보기", "정리안 확인", "정리 완료"]
    out = []
    for i, label in enumerate(labels, 1):
        cls, mark = ("done", "✓") if i < current else (("on", str(i)) if i == current else ("", str(i)))
        out.append(f'<div class="fs-step {cls}"><span class="n">{mark}</span>{label}</div>')
    st.markdown('<div class="fs-steps">' + "".join(out) + "</div>", unsafe_allow_html=True)


def heading(title: str, lead: str = "") -> None:
    st.markdown(f'<div class="fs-h">{title}</div>' + (f'<p class="fs-lead">{lead}</p>' if lead else ""),
                unsafe_allow_html=True)


# ---------------------------------------------------------------------------
# 폴더 나무 그리기
# ---------------------------------------------------------------------------
def tree_from_paths(paths: list[str]) -> dict:
    root: dict = {}
    for p in paths:
        node = root
        parts = p.split("/")
        for d in parts[:-1]:
            node = node.setdefault(d + "/", {})
        node.setdefault(parts[-1], None)
    return root


def tree_from_api(node: dict) -> dict:
    out: dict = {}
    for ch in node.get("children", []):
        out[ch["name"] + ("/" if ch["is_dir"] else "")] = tree_from_api(ch) if ch["is_dir"] else None
    return out


def count_files(node: dict) -> int:
    return sum(count_files(v) if k.endswith("/") else 1 for k, v in node.items())


def render_tree(tree: dict, title: str, max_files: int = 6, files: bool = True) -> str:
    """폴더 나무를 HTML로. files=False면 폴더와 파일 개수만 보여 준다."""
    lines = [f'<span class="dir">{esc(title)}</span>']

    def walk(node: dict, prefix: str, top: bool) -> None:
        dirs = sorted(k for k in node if k.endswith("/"))
        names = sorted(k for k in node if not k.endswith("/"))
        if files:
            entries, hidden = dirs + names[:max_files], len(names) - min(len(names), max_files)
            rest = f"… 외 {hidden}개" if hidden else ""
        else:
            entries, rest = dirs, (f"그대로 둘 파일 {len(names)}개" if top and names else "")
        for i, key in enumerate(entries):
            last = i == len(entries) - 1 and not rest
            branch = "└─ " if last else "├─ "
            if key.endswith("/"):
                count = "" if files else f'  <span class="muted">{count_files(node[key])}</span>'
                lines.append(f'{prefix}{branch}<span class="dir">{esc(key[:-1])}</span>{count}')
                walk(node[key], prefix + ("   " if last else "│  "), False)
            else:
                lines.append(f"{prefix}{branch}{esc(key)}")
        if rest:
            lines.append(f'{prefix}└─ <span class="muted">{rest}</span>')

    walk(tree, "", True)
    return '<div class="fs-tree">' + "\n".join(lines) + "</div>"


def panel(title: str, right: str, body: str) -> str:
    return f'<div class="fs-panel"><div class="fs-ph"><span>{title}</span><span>{right}</span></div>{body}</div>'


# ---------------------------------------------------------------------------
# 상단 바
# ---------------------------------------------------------------------------
health = api("GET", "/health") or {}
cfg = api("GET", "/api/v1/settings") or {}
is_gemini = cfg.get("llm_mode") == "gemini"
# 찾기 화면의 예시 질문: 어느 폴더에나 맞는 말 (서버 설정과 같아야 감시 데몬이 미리 검색해 둔 답이 바로 나온다)
EXAMPLES = cfg.get("examples") or ["과제·시험 공지", "영수증·결제 내역", "발표 자료", "최근에 받은 사진"]


def pill(text: str, dot: str = "", title: str = "") -> str:
    return f'<div class="fs-pill" title="{esc(title)}"><span class="fs-dot {dot}"></span>{esc(text)}</div>'


def ai_pill(c: dict) -> str:
    """지금 쓰는 AI 모델: 마지막으로 실제 답한 모델. 예비 모델 표시는 30분까지만
    (그 뒤에는 서비스가 다시 기본 모델부터 시도하므로 기본 모델을 보여 준다)."""
    if c.get("llm_mode") != "gemini":
        return pill("AI 꺼짐 · 규칙 기반", "off")
    primary, used = c.get("gemini_model", ""), c.get("ai_model") or ""
    if not used:
        return pill(f"AI · {primary}", "", "아직 이 모델로 답을 받은 적이 없어요")
    when = kst(c.get("ai_model_at"))
    if used != primary:
        age = None
        try:
            at = datetime.fromisoformat(str(c.get("ai_model_at")).replace("Z", "+00:00"))
            if at.tzinfo is None:
                at = at.replace(tzinfo=timezone.utc)
            age = (datetime.now(timezone.utc) - at).total_seconds()
        except (TypeError, ValueError):
            pass
        if age is not None and age > 30 * 60:
            return pill(f"AI · {primary}", "", f"다음 분석은 기본 모델부터 시도해요 · 마지막 답은 예비 모델({used}) {when}")
        return pill(f"AI · {used} (예비)", "busy", f"기본 모델({primary})이 붐비거나 한도에 걸려 예비 모델 사용 · 마지막 답 {when}")
    return pill(f"AI · {used}", "", f"마지막 답 {when}")


def watcher_pill(w: dict) -> str:
    if not w.get("running"):
        return pill("폴더 감시 데몬 · 꺼짐", "off")
    total, ready = w.get("loose", 0), w.get("ready", 0)
    if w.get("state") == "analyzing":
        if w.get("message", "").startswith("자주 쓰는 검색"):
            return pill("폴더 감시 데몬 · 검색 미리 준비 중", "busy", w.get("message", ""))
        return pill(f"폴더 감시 데몬 · 미리 분석 중 {ready}/{total}", "busy", w.get("message", ""))
    if total:
        return pill(f"폴더 감시 데몬 · {ready}/{total} 준비됨", "", w.get("message", ""))
    return pill("폴더 감시 데몬 · 켜짐", "", w.get("message", ""))


LIVE_SECONDS = 4  # 시작 화면과 개발자용 상태를 몇 초마다 저절로 새로 고칠지


def top_bar() -> None:
    """상단 바: 로고와 메뉴만. AI·폴더 감시·OCR 상태는 사용자가 알 필요가 없어 설정 탭의 개발자 정보로 옮겼다."""
    st.markdown('<div class="fs-top"><div class="in"><div class="fs-brand"><div class="fs-logo">F</div>파일 정리 비서</div>'
                '</div></div>', unsafe_allow_html=True)


top_bar()
tab_clean, tab_find, tab_log, tab_cfg = st.tabs([":material/folder_open: 정리하기", ":material/search: 찾기",
                                                ":material/history: 정리 기록", ":material/settings: 설정"])


# ---------------------------------------------------------------------------
# 1. 정리하기
# ---------------------------------------------------------------------------
def start_scan() -> None:
    with st.spinner("AI가 파일을 읽고 있어요… 파일이 많으면 조금 걸릴 수 있어요."):
        plan = api("POST", "/api/v1/plans", json={}, timeout=900)
    if plan is not None:
        st.session_state["plan"] = plan
        st.session_state.pop("batch", None)
        st.rerun()


def item_note(it: dict) -> str:
    notes = []
    if it["sensitive"]:
        notes.append(f"AI에 안 보여 줌 ({it['sensitive_reason']})")
    notes += it["flags"]
    if it.get("error") and it.get("source") != "fallback":  # AI 대신 규칙으로 분류한 사유는 개발용 정보라 숨김
        notes.append(f"문제: {it['error']}")
    return " · ".join(notes)


@st.fragment(run_every=LIVE_SECONDS)
def start_view() -> None:
    """1단계 시작 화면. 새 파일이 들어오거나 미리 읽기가 끝나면 저절로 바뀐다."""
    live_stats = api("GET", "/api/v1/stats") or {}
    loose = live_stats.get("loose_files", 0)
    organized = live_stats.get("organized_files", 0)
    if loose == 0 and organized > 0:   # 다 정리된 폴더: 단계 표시를 모두 완료로
        steps(4)
        heading("모두 정리돼 있어요", "새 파일이 들어오면 알아서 읽어 둘게요.")
    else:
        steps(1)
        heading(f"정리가 필요한 파일이 {loose}개 있어요",
                "AI가 파일을 열어 보고 알아보기 쉬운 이름과 폴더를 골라 드려요. <b>확인을 누르기 전에는 아무것도 옮기지 않아요.</b>")
    st.markdown(
        '<div class="fs-kpis">'
        f'<div class="fs-kpi hl"><small>정리할 파일</small><b>{loose}</b></div>'
        f'<div class="fs-kpi" title="이미 폴더 안에 들어 있는 파일"><small>폴더 안 파일</small><b>{organized}</b></div>'
        '</div>', unsafe_allow_html=True)
    left, right = st.columns([2, 3], gap="large")
    with left:
        with st.container(border=True, key="card-2"):
            st.markdown('<div class="fs-sec">폴더 살펴보기</div>', unsafe_allow_html=True)
            st.write("누르면 AI가 문서와 사진 내용을 읽고 **새 이름 → 종류 → 넣을 폴더**를 한 번에 정해 드려요. "
                     "신분증·통장 같은 개인 서류는 AI에게 보여 주지 않아요.")
            if st.button("폴더 살펴보기", type="primary", disabled=loose == 0, use_container_width=True):
                start_scan()
            if loose == 0:
                st.caption("지금은 정리할 파일이 없어요. 새 파일이 들어오면 알아서 읽어 둘게요.")
    with right:
        tree = api("GET", "/api/v1/tree", params={"depth": 1}) or {}
        st.markdown(panel("지금 폴더", f"정리할 파일 {loose}개", render_tree(tree_from_api(tree), "정리 폴더", max_files=12)),
                    unsafe_allow_html=True)


@st.fragment(run_every=LIVE_SECONDS)
def dev_status() -> None:
    """개발자용 서비스 상태 (사용자 화면에는 보이지 않고 설정 탭에만). 몇 초마다 저절로 갱신."""
    w = api("GET", "/api/v1/watcher") or {}
    live = api("GET", "/api/v1/settings") or cfg   # 예비 모델로 바뀌면 바로 보이도록 매번 새로 읽는다
    with st.container(border=True, key="card-dev"):
        st.markdown('<div class="fs-sec">서비스 상태</div>'
                    '<div class="fs-pills" style="margin:0 0 10px 0;justify-content:flex-start">'
                    + ai_pill(live)
                    + watcher_pill(w)
                    + "</div>", unsafe_allow_html=True)


with tab_clean:
    plan = st.session_state.get("plan")
    batch = st.session_state.get("batch")

    if batch:  # ---- 3단계: 정리 직후 ----
        steps(3)
        heading(f"파일 {batch['moved']}개를 정리했어요",
                "잘못 옮겨졌다면 <b>되돌리기</b>를 누르세요. 모두 원래 자리로 돌아가요."
                + (f" (옮기지 못한 파일 {batch['skipped']}개)" if batch["skipped"] else ""))
        skipped = [m for m in batch["moves"] if m["status"] == "skipped"]
        tree = api("GET", "/api/v1/tree", params={"depth": 3}) or {}
        left, right = st.columns([3, 2], gap="large")
        with left:
            t = tree_from_api(tree)
            st.markdown(panel("지금 폴더 모습", f"{count_files(t)}개", render_tree(t, "정리 폴더", files=False)),
                        unsafe_allow_html=True)
        with right:
            with st.container(border=True, key="card-1"):
                st.markdown('<div class="fs-sec">다음 할 일</div>', unsafe_allow_html=True)
                note(f"이제 <b>찾기</b> 탭에서 '{esc(EXAMPLES[0])}'처럼 말로 찾아보세요.", "acc")
                if st.button("방금 정리 되돌리기", type="primary", use_container_width=True):
                    res = api("POST", f"/api/v1/batches/{batch['id']}/undo")
                    if res is not None:
                        st.session_state.pop("batch", None)
                        st.session_state.pop("plan", None)
                        st.toast("원래대로 되돌렸어요.")
                        st.rerun()
                if st.button("다시 살펴보기", use_container_width=True):
                    start_scan()
            if skipped:
                with st.expander(f"옮기지 못한 파일 {len(skipped)}개"):
                    for m in skipped:
                        st.write(f"- `{m['src_rel']}` — {m['error']}")

    elif not plan:  # ---- 1단계: 시작 화면 (실시간) ----
        start_view()

    elif not plan["items"]:  # ---- 2단계: 옮길 파일이 하나도 없을 때 ----
        steps(2)
        heading("옮길 파일이 없어요",
                "폴더가 비어 있거나, 이미 정리가 끝난 폴더예요. 다른 폴더를 고르려면 <b>설정</b> 탭을 열어 주세요.")
        e1, e2, _ = st.columns([1, 1, 4])
        if e1.button("다시 살펴보기", use_container_width=True):
            start_scan()
        if e2.button("닫기", use_container_width=True):
            api("DELETE", f"/api/v1/plans/{plan['id']}")
            st.session_state.pop("plan", None)
            st.rerun()

    else:  # ---- 2단계: 미리보기 ----
        steps(2)
        items = plan["items"]
        n_sensitive = sum(i["sensitive"] for i in items)
        n_dup = sum(i["dest_dir"] == "중복 파일" for i in items)
        n_old = sum(any("설치 파일" in f for f in i["flags"]) for i in items)
        n_ai = sum(i["source"] == "gemini" for i in items)
        heading("AI가 정리 방법을 골랐어요",
                "<b>확인을 누르기 전에는 아무것도 옮기지 않아요.</b> 이름이나 폴더가 마음에 안 들면 아래 표에서 바로 고칠 수 있어요.")
        st.markdown(
            '<div class="fs-kpis">'
            f'<div class="fs-kpi"><small>살펴본 파일</small><b>{len(items)}</b></div>'
            f'<div class="fs-kpi hl"><small>AI가 내용을 읽은 파일</small><b>{n_ai if is_gemini else "-"}</b></div>'
            f'<div class="fs-kpi"><small>개인 서류 (AI에 안 보여 줌)</small><b>{n_sensitive}</b></div>'
            f'<div class="fs-kpi"><small>똑같은 파일</small><b>{n_dup}</b></div>'
            f'<div class="fs-kpi"><small>오래된 설치 파일</small><b>{n_old}</b></div>'
            '</div>', unsafe_allow_html=True)

        before_t = tree_from_paths([i["src_rel"] for i in items])
        after_t = tree_from_paths([f"{i['dest_dir']}/{i['new_name']}" if i["include"] else i["src_rel"] for i in items])
        n_dirs = sum(1 for k in after_t if k.endswith("/"))
        st.markdown(
            '<div class="fs-cmp">'
            + panel("정리 전", f"{len(items)}개", render_tree(before_t, "정리 폴더", max_files=12))
            + '<div class="fs-arrow">→</div>'
            + panel("정리 후 (미리보기)", f"폴더 {n_dirs}개", render_tree(after_t, "정리 폴더", files=False))
            + "</div>", unsafe_allow_html=True)

        st.markdown('<div class="fs-sec">정리안 확인·수정</div>', unsafe_allow_html=True)
        st.caption("칸을 눌러 새 이름과 넣을 폴더를 바꿀 수 있어요. 옮기고 싶지 않은 파일은 '포함' 체크를 빼세요.")
        df = pd.DataFrame([{
            "포함": i["include"], "새 이름": i["new_name"], "원래 이름": i["src_rel"], "넣을 폴더": i["dest_dir"],
            "분류": i["category"], "요약": plain_summary(i["summary"]),
            "알림": item_note(i), "id": i["id"],
        } for i in items])
        edited = st.data_editor(
            df, hide_index=True, use_container_width=True, height=min(560, 38 + 35 * len(df)),
            disabled=["원래 이름", "분류", "요약", "알림", "id"],
            column_order=["포함", "새 이름", "원래 이름", "넣을 폴더", "분류", "요약", "알림"],
            column_config={
                "포함": st.column_config.CheckboxColumn(width="small"),
                "새 이름": st.column_config.TextColumn(width="large"),
                "원래 이름": st.column_config.TextColumn(width="medium"),
                "넣을 폴더": st.column_config.TextColumn(width="medium"),
                "분류": st.column_config.TextColumn(width="small"),
                "요약": st.column_config.TextColumn(width="large"),
                "알림": st.column_config.TextColumn(width="medium"),
            }, key=f"editor-{plan['id']}")

        count = int(edited["포함"].sum())
        with st.container(key="actionbar"):
            c0, c1, c2, c3 = st.columns([5, 1.4, 1, 1.6], vertical_alignment="center")
            c0.markdown(f'<div class="fs-barnote">선택한 <b>{count}개</b> 파일을 정리해요 · 언제든 되돌릴 수 있어요</div>',
                        unsafe_allow_html=True)
            rescan = c1.button("다시 살펴보기", use_container_width=True)
            cancel = c2.button("취소", use_container_width=True)
            apply = c3.button(f"{count}개 정리하기", type="primary", use_container_width=True, disabled=count == 0)
        if apply:
            original = {i["id"]: i for i in items}
            for row in edited.to_dict("records"):
                old = original[int(row["id"])]
                patch = {}
                if row["새 이름"] != old["new_name"]:
                    patch["new_name"] = row["새 이름"]
                if row["넣을 폴더"] != old["dest_dir"]:
                    patch["dest_dir"] = row["넣을 폴더"]
                if bool(row["포함"]) != old["include"]:
                    patch["include"] = bool(row["포함"])
                if patch:
                    api("PATCH", f"/api/v1/plans/{plan['id']}/items/{old['id']}", json=patch)
            result = api("POST", f"/api/v1/plans/{plan['id']}/apply", timeout=300)
            if result is not None:
                st.session_state["batch"] = result
                st.session_state.pop("plan", None)
                st.rerun()
        if rescan:
            start_scan()
        if cancel:
            api("DELETE", f"/api/v1/plans/{plan['id']}")
            st.session_state.pop("plan", None)
            st.rerun()


# ---------------------------------------------------------------------------
# 2. 찾기
# ---------------------------------------------------------------------------


def use_example() -> None:
    """예시 질문을 누르면 검색창에 넣는다 (같은 예시를 다시 누를 수 있게 선택은 바로 지운다)."""
    picked = st.session_state.get("example")
    if picked:
        st.session_state["query"] = picked
        st.session_state["example"] = None


def file_icon(path: str) -> str:
    ext = path.rsplit(".", 1)[-1].lower() if "." in path else ""
    return EXT_LABEL.get(ext, (ext[:3] or "FILE").upper())


with tab_find:
    _, mid, _ = st.columns([1, 6, 1])
    with mid:
        heading("무엇을 찾을까요?", "말하듯 적어 보세요. 파일 이름이 아니라 <b>내용</b>으로 찾아 드려요.")
        with st.container(key="searchbox"):
            with st.form("search-form", border=False):
                c1, c2 = st.columns([6, 1], vertical_alignment="center")
                q = c1.text_input("검색어", key="query", label_visibility="collapsed",
                                  placeholder="예: 지난주에 받은 과제 안내 찾아줘")
                submitted = c2.form_submit_button("찾기", type="primary", use_container_width=True)
        st.pills("예시 질문", EXAMPLES, key="example", on_change=use_example, label_visibility="collapsed")

        if (submitted or st.session_state.get("query")) and q.strip():
            if submitted or st.session_state.get("search", {}).get("query") != q:
                with st.spinner("찾는 중…"):
                    started = time.perf_counter()
                    st.session_state["search"] = api("GET", "/api/v1/search", params={"q": q}, timeout=120) or {}
                    st.session_state["search_secs"] = time.perf_counter() - started
            res = st.session_state.get("search") or {}
            if res:
                secs = st.session_state.get("search_secs", 0)
                st.markdown(
                    f'<div class="fs-answer"><div class="ai">AI</div><div><div class="a">{esc(res["answer"])}</div>'
                    f'<div class="meta">'
                    f'결과 {len(res["results"])}개 · {secs:.1f}초</div></div></div>', unsafe_allow_html=True)
                for hit in res["results"]:
                    f = hit["file"]
                    chips = f'<span class="fs-chip">{esc(f["category"])}</span>'
                    if f["course"]:
                        chips += f'<span class="fs-chip g">{esc(f["course"])}</span>'
                    if f["date"]:
                        chips += f'<span class="fs-chip g">{esc(f["date"])}</span>'
                    if f["sensitive"]:
                        chips += '<span class="fs-chip lock">개인 서류 · AI에 안 보여 줌</span>'
                    st.markdown(
                        f'<div class="fs-res"><div class="fs-ico">{file_icon(f["path_rel"])}</div><div>'
                        f'<a class="t" href="{esc(file_link(f["id"]))}" target="_blank" rel="noopener" '
                        f'title="눌러서 파일 열기">{esc(f["title"] or f["original_name"])}</a>'
                        f'<div class="p">{esc(f["path_rel"])} · {human(f["size"])}</div>{chips}'
                        f'<div class="s">{esc(plain_summary(f["summary"]))}</div>'
                        f'<div class="r">→ {esc(hit["reason"])}</div></div></div>', unsafe_allow_html=True)


# ---------------------------------------------------------------------------
# 3. 정리 기록
# ---------------------------------------------------------------------------
with tab_log:
    heading("정리 기록", "언제 어떤 파일을 옮겼는지 모두 남아 있어요. 어느 기록이든 되돌릴 수 있어요.")
    batches = api("GET", "/api/v1/batches") or []
    if not batches:
        note("아직 정리한 기록이 없어요.")
    for b in batches:
        state = f"되돌림 ({kst(b['undone_at'])})" if b["undone_at"] else "정리됨"
        with st.expander(f"#{b['id']}  ·  {kst(b['created_at'])}  ·  {b['moved']}개 정리  ·  {state}"):
            st.dataframe(pd.DataFrame([{"원래 위치": m["src_rel"], "정리된 위치": m["dst_rel"],
                                        "상태": STATUS_LABEL.get(m["status"], m["status"]), "메모": m["error"] or ""} for m in b["moves"]]),
                         hide_index=True, use_container_width=True)
            if not b["undone_at"] and st.button("이 정리 되돌리기", key=f"undo-{b['id']}"):
                if api("POST", f"/api/v1/batches/{b['id']}/undo") is not None:
                    st.session_state.pop("batch", None)
                    st.toast("되돌렸어요.")
                    st.rerun()


# ---------------------------------------------------------------------------
# 4. 설정
# ---------------------------------------------------------------------------
def choose_folder(rel: str) -> None:
    with st.spinner("정리 폴더를 바꾸는 중이에요… 이미 정리된 파일도 찾을 수 있게 목록을 만들어요."):
        res = api("PUT", "/api/v1/folder", json={"rel": rel}, timeout=300)
    if res is not None:
        for key in ("plan", "batch", "search", "knime_csv", "folder_q"):
            st.session_state.pop(key, None)
        st.toast("정리 폴더를 바꿨어요.")
        st.rerun()


def count_label(d: dict) -> str:
    """'폴더 3개 · 파일 142개' (없는 것은 빼고)."""
    parts = []
    if d.get("folders"):
        parts.append(f"폴더 {d['folders']}개")
    parts.append(f"파일 {d.get('files', 0)}{'개 이상' if d.get('files', 0) >= 999 else '개'}")
    return " · ".join(parts)


def folder_picker() -> None:
    """정리 폴더: 이름으로 찾거나 폴더를 둘러보며 고른다 (내 사용자 폴더 안에서)."""
    with st.container(border=True, key="card-3"):
        st.markdown('<div class="fs-sec">정리 폴더</div>', unsafe_allow_html=True)
        st.code(cfg.get("target_dir", "?"), language=None)
        if not cfg.get("browse_enabled"):
            st.caption("다른 폴더를 고르려면 설정 파일(`.env`)에 `HOST_HOME_DIR=C:/Users/내아이디`를 한 번 적고 "
                       "`docker compose up -d`로 다시 시작해 주세요. 그다음부터는 여기서 바로 바꿀 수 있어요.")
            return
        if not cfg.get("is_default_folder") and st.button("연습 폴더로 돌아가기", icon=":material/school:",
                                                          use_container_width=True):
            choose_folder("")
        q = st.text_input("폴더 이름으로 찾기", key="folder_q", placeholder="예: Downloads, file-test")
        if q.strip():
            hits = api("GET", "/api/v1/folders/search", params={"q": q.strip()}, timeout=30) or []
            if not hits:
                st.caption("그 이름의 폴더를 찾지 못했어요.")
            with st.container(height=min(60 + 52 * len(hits[:8]), 300), border=False):
                for h in hits[:8]:
                    if st.button(f"{h['rel']}  —  {count_label(h)}", key=f"hit-{h['rel']}", icon=":material/folder:",
                                 use_container_width=True):
                        choose_folder(h["rel"])
        with st.expander("폴더 둘러보기", icon=":material/travel_explore:"):
            cur = st.session_state.get("browse_rel", "")
            data = api("GET", "/api/v1/folders", params={"rel": cur}) or {}
            here = data.get("rel", "")
            st.markdown(f"**지금 보고 있는 폴더:** {esc('내 폴더' + (' / ' + here if here else ''))}  \n"
                        f"<span style='color:var(--sub)'>{count_label(data)}</span>", unsafe_allow_html=True)
            c1, c2 = st.columns([1, 2])
            if data.get("parent") is not None and c1.button("위 폴더로", key="browse-up", icon=":material/arrow_upward:",
                                                           use_container_width=True):
                st.session_state["browse_rel"] = data["parent"]
                st.rerun()
            if here and c2.button("이 폴더 정리하기", key="browse-pick", type="primary",
                                  icon=":material/check:", use_container_width=True):
                choose_folder(here)
            dirs = data.get("dirs", [])
            st.markdown('<div class="fs-sec" style="font-size:.9rem;margin:12px 0 6px">안에 있는 폴더</div>',
                        unsafe_allow_html=True)
            if not dirs:
                st.caption("안에 다른 폴더가 없어요.")
            else:
                st.caption("누르면 그 폴더 안으로 들어가요.")
                with st.container(height=min(20 + 52 * len(dirs), 360), border=False):   # 많으면 이 안에서 스크롤
                    for d in dirs[:200]:
                        if st.button(f"{d['name']}  —  {count_label(d)}", key=f"dir-{d['rel']}", icon=":material/folder:",
                                     use_container_width=True):
                            st.session_state["browse_rel"] = d["rel"]
                            st.rerun()

with tab_cfg:
    heading("설정", "바꾼 내용은 다음에 '폴더 살펴보기'를 누를 때부터 적용돼요.")
    left, right = st.columns([3, 2], gap="large")
    with left:
        with st.form("settings-form"):
            st.markdown('<div class="fs-sec">새 이름 규칙</div>', unsafe_allow_html=True)
            keys = list(PATTERNS)
            pattern = st.radio("이름 규칙", keys, index=keys.index(cfg.get("name_pattern", keys[0])) if cfg.get("name_pattern") in keys else 0,
                               format_func=PATTERNS.get, label_visibility="collapsed")
            keep_good = st.toggle("이미 알아보기 쉬운 이름은 그대로 두기", value=cfg.get("keep_good_names", True),
                                  help="'한국근현대사 연표 양식'처럼 이름만 봐도 알 수 있는 파일은 이름을 바꾸지 않고 폴더만 옮겨요.")
            st.markdown('<div class="fs-sec">개인정보</div>', unsafe_allow_html=True)
            analyze_images = st.toggle("사진 내용도 AI에게 보여 주기", value=cfg.get("analyze_images", True),
                                       help="끄면 사진은 파일 이름과 내 컴퓨터 안에서 읽은 글자로만 분류해요.")
            extra = st.text_area("이 단어가 들어간 파일은 AI에게 보여 주지 않기 (한 줄에 하나)",
                                 value="\n".join(cfg.get("extra_sensitive_keywords", [])), height=80,
                                 placeholder="예: 성적증명서")
            if st.form_submit_button("저장", type="primary"):
                body = {"courses": cfg.get("courses", []), "name_pattern": pattern,
                        "analyze_images": analyze_images, "keep_good_names": keep_good,
                        "extra_sensitive_keywords": [k for k in extra.splitlines() if k.strip()]}
                if api("PUT", "/api/v1/settings", json=body) is not None:
                    st.toast("저장했어요. 다음 '폴더 살펴보기'부터 적용돼요.")
                    st.rerun()
    with right:
        folder_picker()
        with st.expander("개발자용", icon=":material/code:"):
            dev_status()
            if cfg.get("demo_reset_available"):
                st.markdown('<div class="fs-sec">연습 폴더</div>', unsafe_allow_html=True)
                st.caption("발표 시연·리허설용: 연습 폴더를 처음 상태로 되돌려요.")
                if st.button("연습 폴더 초기화", use_container_width=True):
                    res = api("POST", "/api/v1/demo/reset", timeout=120)
                    if res is not None:
                        for key in ("plan", "batch", "search"):
                            st.session_state.pop(key, None)
                        st.toast(f"연습용 파일 {res.get('copied', 0)}개를 다시 넣었어요.")
                        st.rerun()
            st.markdown('<div class="fs-sec">기본 모델로 다시 분석</div>', unsafe_allow_html=True)
            st.caption("지금 폴더의 흩어진 파일을 Flash-Lite 없이 기본 모델로 다시 읽어요. 감시 데몬이 백그라운드에서 "
                       "처리하고, 하루 한도를 써요. 파일은 옮기지 않아요.")
            if st.button("기본 모델로 다시 분석", use_container_width=True, key="reanalyze"):
                res = api("POST", "/api/v1/reanalyze")
                if res is not None:
                    for key in ("plan", "search"):
                        st.session_state.pop(key, None)
                    st.toast(f"파일 {res.get('files', 0)}개를 다시 읽기 시작했어요. "
                             f"{res.get('hours', 3)}시간 동안은 Flash-Lite를 쓰지 않아요.")
            st.markdown('<div class="fs-sec">KNIME 실습용 데이터</div>', unsafe_allow_html=True)
            st.caption("파일 정보와 분류 결과를 표(CSV)로 내려받아요. AI를 새로 부르지 않아요. 사용법은 `knime/README.md`.")
            if st.button("CSV 만들기", use_container_width=True):
                with st.spinner("파일을 읽는 중이에요… 사진이 많으면 조금 걸려요."):
                    data = api("GET", "/api/v1/export/knime.csv", timeout=300)
                if isinstance(data, (bytes, bytearray)):
                    st.session_state["knime_csv"] = bytes(data)
            if st.session_state.get("knime_csv"):
                st.download_button("knime_files.csv 내려받기", data=st.session_state["knime_csv"],
                                   file_name="knime_files.csv", mime="text/csv", use_container_width=True)
            st.markdown(f'<p class="fs-lead" style="margin-top:8px"><a href="{PUBLIC_API_URL}/docs" '
                        f'target="_blank">API 문서 (/docs)</a></p>', unsafe_allow_html=True)
