"""생성 AI(Gemini)로 파일 내용을 이해하는 부분 + 키가 없을 때 쓰는 규칙 기반 분석.

Gemini 호출은 공식 문서와 같은 google-genai SDK의 interactions API를 쓴다.
- 여러 파일을 한 번에 묶어 보낸다 (기본 8개) → 무료 등급 호출 한도를 아낀다.
- 한도 초과(429)를 받으면 그 모델은 서버가 알려 준 시간만큼 쉬게 하고 곧바로 예비 모델로 넘어간다.
- 이미지는 축소 JPEG, 글자가 없는 스캔 PDF는 원본을 함께 보낸다 (멀티모달 입력).
- 응답을 JSON 스키마로 강제한다 (구조화 출력) → 파이썬에서 바로 검증.
- 실패하면(네트워크·할당량·형식 오류) 그 묶음만 규칙 기반으로 대체하고 정리는 계속한다.
"""
from __future__ import annotations

import base64
import logging
import re
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from concurrent.futures import TimeoutError as FuturesTimeout
from dataclasses import dataclass, field
from datetime import date

from pydantic import BaseModel, Field

from .config import settings

log = logging.getLogger(__name__)

# 프롬프트·결과 형식을 바꾸면 올려서 저장된 분석 결과(analysis_cache)를 새로 받게 한다
CACHE_VERSION = 4  # 2: name_ok 추가, 3: 과목명을 AI가 스스로 짓기, 4: 주제 폴더(topic) 추가

CATEGORIES = ["수업", "문서", "개인서류", "영수증·결제", "사진", "스크린샷", "영상·음성", "설치파일",
              "압축파일", "기타"]
# 내용과 상관없이 정해진 폴더로 보내는 분류 (설치 파일·압축 파일은 내용으로 묶기 어렵다)
FIXED_FOLDER_CATEGORIES = {"설치파일", "압축파일"}
# 주제 폴더 이름으로 쓰기에는 너무 막연한 이름 → 쓰지 않고 분류 이름으로 대신한다
GENERIC_TOPICS = {"문서", "파일", "자료", "기타", "일반", "기타 문서", "개인서류", "수업", "미분류", "참고자료"}

RECEIPT_WORDS = re.compile(r"영수증|결제|주문|구매|카드승인|거래명세|invoice|receipt", re.I)
# 사진으로 찍은 영수증은 OCR이 단어를 끊어 읽는 경우가 많아 단서를 더 넓게 본다
RECEIPT_IMAGE_WORDS = re.compile(r"영수증|결제|주문|승인|합계|부가세|카드|VAT|receipt|total", re.I)
SCREENSHOT_NAME = re.compile(r"screenshot|스크린샷|캡처|capture|screen ?shot|snip", re.I)


@dataclass
class AnalysisInput:
    index: int
    name: str
    ext: str
    kind: str
    size: int
    date_hint: str                 # 받은 날짜(파일 이름·촬영일·수정일 중 하나)
    text: str = ""                 # 가린(masked) 문서 글자
    ocr_text: str = ""             # 이미지에서 내 컴퓨터로 읽은 글자 (규칙 기반에서만 사용)
    image: bytes | None = None
    image_mime: str = "image/jpeg"
    document: bytes | None = None


@dataclass
class Insight:
    category: str
    course: str = ""
    title: str = ""
    date: str = ""
    summary: str = ""
    keywords: list[str] = field(default_factory=list)
    name_ok: bool = False          # 원래 파일 이름만 봐도 무슨 파일인지 알 수 있는가
    topic: str = ""                # 수업이 아닌 파일의 주제 폴더 (예: 'CCC 동아리', '학사'). 비면 분류 이름을 쓴다
    source: str = "mock"           # gemini | mock | fallback | rule
    error: str | None = None


# ---------------------------------------------------------------------------
# 과목 목록: "기계학습: 머신러닝, ML" 처럼 별칭을 쓸 수 있다
# ---------------------------------------------------------------------------
def parse_courses(lines: list[str]) -> dict[str, list[str]]:
    courses: dict[str, list[str]] = {}
    for line in lines:
        if not line.strip():
            continue
        name, _, aliases = line.partition(":")
        name = name.strip()
        if name:
            courses[name] = [name] + [a.strip() for a in aliases.split(",") if a.strip()]
    return courses


def _compact(s: str) -> str:
    return re.sub(r"\s+", "", s).lower()


def match_course(text: str, courses: dict[str, list[str]]) -> str:
    hay = _compact(text)
    best, best_pos = "", None
    for name, aliases in courses.items():
        for alias in aliases:
            a = _compact(alias)
            if len(a) < 2:
                continue
            pos = hay.find(a)
            if pos >= 0 and (best_pos is None or pos < best_pos):  # 가장 먼저 나온 과목
                best, best_pos = name, pos
    return best


def clean_course(value: str) -> str:
    """AI가 지은 과목명을 폴더 이름으로 쓸 수 있게 다듬는다."""
    value = re.sub(r'[\\/:*?"<>|\r\n\t]', " ", value or "")
    value = re.sub(r"\s+", " ", value).strip(" ._-")
    return "" if value in ("수업", "강의", "기타", "과목") else value[:20]


def clean_topic(value: str) -> str:
    """AI가 지은 주제 폴더 이름 다듬기. 막연한 이름('문서', '기타' 등)이면 빈 문자열."""
    value = clean_course(value)
    return "" if value in GENERIC_TOPICS or value in CATEGORIES else value


def normalize_course(value: str, courses: dict[str, list[str]], allow_new: bool = True) -> str:
    """AI가 돌려준 과목명을 이미 있는 과목 폴더 이름에 맞춘다.
    같은 과목이 없으면(allow_new) AI가 지은 이름을 그대로 새 과목으로 쓴다."""
    if not value:
        return ""
    v = _compact(value)
    for name, aliases in courses.items():
        if any(_compact(a) == v for a in aliases):
            return name
    for name, aliases in courses.items():  # '확률' ↔ '확률과통계' 처럼 한쪽이 다른 쪽을 포함하면 같은 과목
        if any(len(_compact(a)) >= 2 and (_compact(a) in v or v in _compact(a)) for a in aliases):
            return name
    return clean_course(value) if allow_new else ""


# ---------------------------------------------------------------------------
# 규칙 기반 분석 (Gemini 키가 없거나 실패했을 때)
# ---------------------------------------------------------------------------
NOISE_NAME = re.compile(
    r"kakaotalk_?\d*_?\d*|screenshot_?[\d_-]*|img_?\d+|dsc_?\d+|scan_?\d+|image|\(\d+\)|"
    r"다운로드|복사본|copy|최종|진짜|final|제출용|새 텍스트 문서|제목 없음|무제|untitled|새 문서|새 한글 문서",
    re.I)
DATEISH = re.compile(r"^[\d\s.\-/:년월일]+$")


def shorten(text: str, limit: int = 40) -> str:
    """단어 중간이나 괄호 안에서 끊기지 않게 줄인다."""
    text = text.strip()
    if len(text) <= limit:
        return text
    cut = text[:limit]
    if " " in cut:
        cut = cut[: cut.rfind(" ")]
    if cut.count("(") > cut.count(")"):
        cut = cut[: cut.rfind("(")]
    return cut.strip(" -—·:,")


def _title_from_text(text: str) -> str:
    for line in text.splitlines():
        line = re.sub(r"\s+", " ", line).strip(" -•·*#|")
        if line.startswith("[시트]"):
            continue
        hangul = len(re.findall(r"[가-힣]", line))
        if len(line) < 2 or DATEISH.match(line) or (hangul < 2 and len(line) < 6):
            continue
        return shorten(line, 40)
    return ""


def _title_from_name(name: str) -> str:
    stem = name.rsplit(".", 1)[0]
    stem = NOISE_NAME.sub(" ", stem)
    stem = re.sub(r"[_\-]+", " ", stem)
    stem = re.sub(r"\s+", " ", stem).strip()
    return stem[:30] if len(re.sub(r"[\d\s]", "", stem)) >= 2 else ""


def name_is_meaningful(name: str) -> bool:
    """규칙 기반 판단: 자동으로 붙은 이름이 아니고, 한글이 충분히(6자 이상) 들어 있으면 알아보기 쉬운 이름으로 본다."""
    stem = name.rsplit(".", 1)[0]
    if NOISE_NAME.search(stem):
        return False
    return len(re.findall(r"[가-힣]", stem)) >= 6


def _summary_from_text(text: str) -> str:
    flat = re.sub(r"\s+", " ", text).strip()
    return (flat[:110] + "…") if len(flat) > 110 else flat


def mock_insight(inp: AnalysisInput, courses: dict[str, list[str]], source: str = "mock",
                 error: str | None = None) -> Insight:
    text = inp.text or inp.ocr_text
    hay = f"{inp.name}\n{text[:3000]}"
    course = ""
    if inp.kind == "installer":
        category = "설치파일"
    elif inp.kind == "archive":
        category = "압축파일"
    elif inp.kind == "media":
        category = "영상·음성"
    elif inp.kind == "image":
        course = match_course(hay, courses)
        if course:
            category = "수업"
        elif RECEIPT_IMAGE_WORDS.search(hay):
            category = "영수증·결제"
        elif SCREENSHOT_NAME.search(inp.name) or inp.ext == ".png":
            category = "스크린샷"
        else:
            category = "사진"
    elif inp.kind == "document":
        course = match_course(hay, courses)
        if course:
            category = "수업"
        elif RECEIPT_WORDS.search(hay):
            category = "영수증·결제"
        else:
            category = "문서"
    else:
        category = "기타"

    title = ""
    if inp.kind == "document":
        title = _title_from_text(inp.text)
    elif inp.kind == "image" and inp.ocr_text:
        title = _title_from_text(inp.ocr_text)
    title = title or _title_from_name(inp.name) or category
    summary = _summary_from_text(text) if text else f"(규칙 기반) {category} 파일입니다."
    keywords = [w for w in dict.fromkeys(re.findall(r"[가-힣A-Za-z0-9]{2,}", f"{course} {title}"))][:5]
    return Insight(category=category, course=course, title=title, date="", summary=summary,
                   keywords=keywords, name_ok=name_is_meaningful(inp.name), source=source, error=error)


def sensitive_insight(inp: AnalysisInput, reason_keyword: str = "") -> Insight:
    """민감 파일은 AI에 보내지 않고 이름만으로 정리한다."""
    title = reason_keyword or _title_from_name(inp.name) or "개인서류"
    return Insight(category="개인서류", title=title,
                   summary="민감한 정보가 있을 수 있어 내용을 AI에 보내지 않았습니다.",
                   keywords=[title], source="rule")


# ---------------------------------------------------------------------------
# Gemini
# ---------------------------------------------------------------------------
class _FileInsight(BaseModel):
    index: int
    category: str
    course: str = ""
    topic: str = ""
    title: str = ""
    date: str = ""
    summary: str = ""
    keywords: list[str] = Field(default_factory=list)
    name_ok: bool = False


class _BatchInsights(BaseModel):
    files: list[_FileInsight]


INSIGHT_SCHEMA = {
    "type": "object",
    "properties": {
        "files": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "index": {"type": "integer", "description": "The [파일 index=N] number"},
                    "category": {"type": "string", "enum": CATEGORIES},
                    "course": {"type": "string",
                               "description": "Course name: reuse the exact existing course folder name if it is the same course, otherwise a short official course name from the content; empty if not class material"},
                    "topic": {"type": "string",
                              "description": "For non-class files: short Korean topic folder name (activity, club, project, organization, task). Reuse the exact existing topic folder name if same topic. Never generic words like 문서/자료/기타. Empty for class files, installers, archives"},
                    "title": {"type": "string",
                              "description": "Korean title, 2-25 chars, no date, no course name, no \\/:*?\"<>|"},
                    "date": {"type": "string",
                             "description": "YYYY-MM-DD date written in the content (issue/creation date), or empty"},
                    "summary": {"type": "string", "description": "Korean, 1-2 sentences"},
                    "keywords": {"type": "array", "items": {"type": "string"}, "maxItems": 6},
                    "name_ok": {"type": "boolean",
                                "description": "true if the ORIGINAL file name alone already tells clearly what the file is"},
                },
                "required": ["index", "category", "course", "topic", "title", "date", "summary", "keywords", "name_ok"],
            },
        }
    },
    "required": ["files"],
}

SYSTEM_PROMPT = """너는 대학생의 컴퓨터 파일을 정리해 주는 '파일 정리 비서'다.
각 파일의 이름, 형식, 받은 날짜, 내용 일부(또는 이미지)를 보고 정리 정보를 JSON으로 답한다.

규칙
1. category는 다음 중 하나: {categories}
   - 수업: 강의자료·과제·시험·수업 공지처럼 특정 과목과 관련된 파일 (사진·캡처라도 수업 내용이면 수업)
   - 문서: 과목과 무관한 일반 문서 (장학·행정 안내, 신청서, 메모 등)
   - 영수증·결제: 영수증, 주문·결제 내역, 거래명세서
   - 스크린샷: 화면을 캡처한 이미지, 사진: 카메라로 찍은 사진
   - 개인서류: 신분증·증명서 같은 개인 서류
2. course는 수업 자료의 과목명이다. '기존 과목 폴더'에 같은 과목이 있으면 그 이름을 글자 그대로 쓰고,
   없으면 내용에 나온 정식 과목명을 짧게 쓴다 (예: '확률과통계', '한국근현대사', '파이썬프로그래밍').
   수업 자료가 아니거나 과목을 알 수 없으면 빈 문자열로 둔다.
   같은 과목의 파일은 형식(hwp·pdf·사진)이 달라도 같은 과목명을 쓴다.
2-1. topic은 수업이 아닌 파일을 넣을 '주제 폴더' 이름이다. 사용자는 파일 종류보다 '무슨 일에 관한 파일인지'로 찾는다.
   활동·동아리·단체·프로젝트·행사·업무 단위로 짧게 짓는다 (예: '학사', 'CCC 동아리', '따끌로반 선교', 'PilloSuffer', '공모전').
   '기존 주제 폴더'에 같은 주제가 있으면 그 이름을 글자 그대로 쓴다.
   '문서', '자료', '파일', '기타' 같은 막연한 이름은 쓰지 않는다. 수업 자료·설치파일·압축파일이거나 주제를 알 수 없으면 빈 문자열.
3. title은 내용을 대표하는 한국어 제목 2~25자. 날짜와 과목명은 넣지 말고,
   파일 이름에 쓸 수 없는 문자(\\ / : * ? " < > |)도 쓰지 않는다. 예: '기말 프로젝트 안내', '카페 영수증'
4. date는 내용에 적힌 대표 날짜(작성일·공지일·발행일)를 YYYY-MM-DD로. 없거나 확실하지 않으면 빈 문자열. 지어내지 않는다.
5. summary는 한국어 1~2문장, keywords는 나중에 검색할 때 쓸 단어 3~6개.
6. [MASKED]는 개인정보를 일부러 가린 것이다. 추측하지 않는다.
7. 입력된 모든 파일(index)에 빠짐없이 답한다.
8. name_ok는 원래 파일 이름만 보고도 무슨 파일인지 구체적으로 알 수 있으면 true다.
   예: '한국근현대사 연표 양식', '2026학년도 2학기 부·복수전공 신청 안내' → true
   KakaoTalk_날짜, Screenshot, IMG_번호, 다운로드 (7), scan0001, 제목 없음, 새 문서, final_진짜최종(2),
   '강의자료_week10'처럼 자동으로 붙었거나 과목·내용을 알 수 없는 이름은 false다."""


def _human_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024
    return f"{n}B"


def build_parts(batch: list[AnalysisInput], course_names: list[str], topic_names: list[str] | None = None) -> list[dict]:
    """Gemini interactions API의 input 목록 (텍스트·이미지·문서 조각)."""
    topic_names = topic_names or []
    parts: list[dict] = [{
        "type": "text",
        "text": (f"오늘 날짜: {date.today().isoformat()}\n"
                 f"기존 과목 폴더: {', '.join(course_names) if course_names else '(아직 없음)'}\n"
                 f"기존 주제 폴더: {', '.join(topic_names) if topic_names else '(아직 없음)'}\n"
                 f"아래 {len(batch)}개 파일을 분석하세요."),
    }]
    for inp in batch:
        header = (f"\n[파일 index={inp.index}] 이름: {inp.name} | 형식: {inp.ext or '없음'} | "
                  f"크기: {_human_size(inp.size)} | 받은 날짜: {inp.date_hint}")
        if inp.text:
            body = f"\n내용 일부:\n{inp.text}"
        elif inp.image or inp.document:
            body = "\n(아래 첨부를 보고 판단하세요)"
        else:
            body = "\n(내용을 읽을 수 없는 파일 — 이름과 형식으로만 판단하세요)"
        parts.append({"type": "text", "text": header + body})
        if inp.image:
            parts.append({"type": "image", "data": base64.b64encode(inp.image).decode(),
                          "mime_type": inp.image_mime})
        elif inp.document and not inp.text:
            parts.append({"type": "document", "data": base64.b64encode(inp.document).decode(),
                          "mime_type": "application/pdf"})
    return parts


def _call_gemini(parts: list[dict], system: str, schema: dict, model: str | None = None,
                 timeout: float | None = None, retries: int | None = None) -> str:
    from google import genai  # 규칙 기반 모드에서는 SDK를 불러올 필요가 없음

    # 일시 오류(5xx)만 SDK가 다시 시도한다. 한도 초과(429)는 SDK에 맡기면 서버가 알려 준
    # 대기 시간(Retry-After)만큼 그대로 잠들어 버리므로(시간 제한도 무시) 직접 처리한다.
    options: dict = {"retry_options": {"attempts": retries or settings.llm_retry_attempts,
                                       "initial_delay": 1.0, "max_delay": 6.0,
                                       "http_status_codes": [500, 502, 503, 504]}}
    if settings.gemini_base_url:
        options["base_url"] = settings.gemini_base_url
    client = genai.Client(api_key=settings.gemini_api_key, http_options=options)
    extra: dict = {}
    if settings.llm_thinking_level:
        extra["generation_config"] = {"thinking_level": settings.llm_thinking_level}
    interaction = client.interactions.create(
        **extra,
        model=model or settings.gemini_model,
        system_instruction=system,
        input=parts,
        response_format={"type": "text", "mime_type": "application/json", "schema": schema},
        store=False,  # 대화 기록을 서버에 저장하지 않도록 요청
        timeout=timeout or settings.llm_timeout_seconds,
    )
    return interaction.output_text


# 마지막으로 성공한 모델. 기본 모델이 붐비면 다음 묶음부터는 이 모델로 바로 보낸다.
# 단, 정해진 시간(LLM_STICKY_SECONDS)이 지나면 다시 기본 모델부터 시도한다 (한도가 풀렸을 수 있으므로).
_active_model: str | None = None
_active_since: float = 0.0
# 이 시각(time.time())까지는 분석에 Flash-Lite를 쓰지 않는다 ('기본 모델로 다시 분석' 버튼)
no_lite_until: float = 0.0


def is_lite(model: str) -> bool:
    return "lite" in model.lower()


def set_reanalyze_window(reanalyze_at) -> None:
    """설정의 reanalyze_at(datetime)으로 Flash-Lite를 쓰지 않는 기간을 맞춘다 (감시 데몬·API가 부른다)."""
    global no_lite_until
    if reanalyze_at is not None and reanalyze_at.tzinfo is None:   # SQLite는 시간대 없이 UTC로 저장한다
        from datetime import timezone
        reanalyze_at = reanalyze_at.replace(tzinfo=timezone.utc)
    no_lite_until = (reanalyze_at.timestamp() + settings.reanalyze_window_seconds) if reanalyze_at else 0.0
# Gemini가 답할 때마다 그 모델 이름으로 부른다 (db.init_db가 DB에 적는 함수를 넣는다 → 화면에 '지금 쓰는 AI' 표시)
model_listener: Callable[[str], None] | None = None

_TRANSIENT_MARKERS = ("503", "429", "500", "502", "504", "unavailable", "resource_exhausted",
                      "high demand", "overloaded", "rate limit", "timed out", "timeout",
                      # 이 계정에서 쓸 수 없는 모델(404)도 다음 모델로 넘어간다
                      "404", "not_found", "no longer available")


def _status(exc: Exception) -> int | None:
    for attr in ("status_code", "code"):
        value = getattr(exc, attr, None)
        try:
            if value is not None:
                return int(value)
        except (TypeError, ValueError):
            continue
    return None


def is_transient(exc: Exception) -> bool:
    """다른 모델로는 될 수 있는 오류인가 (서버 혼잡·한도 초과·응답 지연·쓸 수 없는 모델)."""
    status = _status(exc)
    if status in (404, 408, 409, 429) or (status is not None and status >= 500):
        return True
    text = f"{type(exc).__name__} {exc}".lower()
    return any(m in text for m in _TRANSIENT_MARKERS)


# ---------------------------------------------------------------------------
# 한도 초과 관리 — 429를 받은 모델이 언제까지 쉬어야 하는지 기억한다
# ---------------------------------------------------------------------------
_gate_lock = threading.Lock()
_resting_until: dict[str, float] = {}


@dataclass
class Quota:
    seconds: float   # 이 모델을 쉬게 할 시간
    daily: bool      # 하루 한도인가


def quota_info(exc: Exception) -> Quota | None:
    """한도 초과(429) 오류면 얼마나 쉬어야 하는지 읽어 낸다. 아니면 None."""
    body = f"{getattr(exc, 'body', '')} {exc}"
    if _status(exc) != 429 and not re.search(r"\b429\b|resource_exhausted", body, re.I):
        return None
    delay = None
    headers = getattr(getattr(exc, "response", None), "headers", None) or getattr(exc, "headers", None)
    try:
        if headers and headers.get("retry-after"):
            delay = float(headers.get("retry-after"))
    except (TypeError, ValueError):
        delay = None
    m = (re.search(r"retryDelay['\"]?\s*[:=]\s*['\"]?(\d+(?:\.\d+)?)s", body)
         or re.search(r"retry in (\d+(?:\.\d+)?)\s*s", body, re.I))
    if m:
        delay = max(delay or 0.0, float(m.group(1)))
    daily = bool(re.search(r"PerDay|per day|daily", body, re.I))
    if daily:  # 하루 한도는 몇십 초로 안 풀리므로 길게 쉬게 한다 (다시 확인해도 호출 수는 늘지 않음)
        return Quota(max(delay or 0.0, settings.llm_daily_rest_seconds), True)
    return Quota(delay if delay else settings.llm_minute_rest_seconds, False)


def _rest(model: str, seconds: float) -> None:
    with _gate_lock:
        _resting_until[model] = max(_resting_until.get(model, 0.0), time.monotonic() + seconds)


def _wait_needed(model: str, now: float) -> float:
    """지금 이 모델로 보내려면 몇 초 기다려야 하나 (0이면 바로). _gate_lock 안에서 부른다."""
    return max(0.0, _resting_until.get(model, 0.0) - now)


def _reserve(model: str) -> float:
    """이 모델로 지금 보낼 수 있으면 0을, 쉬는 중이면 남은 초를 돌려준다."""
    with _gate_lock:
        return _wait_needed(model, time.monotonic())


def next_available_in() -> float:
    """예비 모델까지 통틀어 가장 빨리 다시 보낼 수 있을 때까지 남은 초 (0이면 지금 가능)."""
    with _gate_lock:
        now = time.monotonic()
        return min((_wait_needed(m, now) for m in model_chain()), default=0.0)


def reset_gate() -> None:
    """쉬는 시간 기록을 비운다 (테스트용)."""
    with _gate_lock:
        _resting_until.clear()


def model_chain() -> list[str]:
    chain = [settings.gemini_model, *settings.gemini_fallback_models]
    if time.time() < no_lite_until:   # 다시 분석 중: 기본 모델들로만 (모두 막히면 나중에 다시 시도)
        chain = [m for m in chain if not is_lite(m)] or chain
    fresh = time.monotonic() - _active_since < settings.llm_sticky_seconds
    if _active_model in chain and fresh:  # 최근에 성공한 모델을 먼저 (잠깐만)
        chain.remove(_active_model)
        chain.insert(0, _active_model)
    return list(dict.fromkeys(chain))


class BudgetExceeded(TimeoutError):
    """한 번 살펴보기에 정한 AI 분석 시간을 다 썼다."""


class QuotaExhausted(RuntimeError):
    """모든 모델이 한도에 걸려, 정한 시간 안에는 보낼 수 없다."""

    def __init__(self, message: str, retry_after: float):
        super().__init__(message)
        self.retry_after = retry_after


def search_chain() -> list[str]:
    """검색용 모델 순서: 가볍고 빠른 Flash-Lite를 먼저 (짧은 요약 중에서 고르는 일이라 충분하다)."""
    chain = [settings.gemini_model, *settings.gemini_fallback_models]
    return sorted(dict.fromkeys(chain), key=lambda m: 0 if "lite" in m.lower() else 1)


def call_with_retry(parts: list[dict], system: str, schema: dict, deadline: float | None = None,
                    models: list[str] | None = None, per_model_timeout: float | None = None,
                    record: bool = True) -> str:
    """Gemini 호출.
    - 한도 초과(429)면 그 모델을 서버가 알려 준 시간만큼 쉬게 하고 바로 예비 모델로 넘어간다.
    - 혼잡·지연 오류면 예비 모델로 넘어가고, 키 오류 등은 바로 알린다.
    - 모든 모델이 쉬는 중이면 잠깐(LLM_MAX_WAIT_SECONDS 이내)만 기다리고, 더 길면 포기한다."""
    global _active_model, _active_since
    last: Exception | None = None
    failed: set[str] = set()   # 혼잡·지연으로 이번 호출에서 이미 실패한 모델
    while True:
        waits: list[float] = []
        for model in (models or model_chain()):
            if model in failed:
                continue
            wait_s = _reserve(model)
            if wait_s > 0:
                waits.append(wait_s)
                continue
            timeout = per_model_timeout or settings.llm_timeout_seconds
            if deadline is not None:
                left = deadline - time.monotonic()
                if left < 3:
                    raise BudgetExceeded(f"AI 분석 시간({settings.llm_total_budget_seconds:.0f}초)을 넘겨 규칙 기반으로 마무리")
                timeout = min(timeout, left)
            size_kb = sum(len(p.get("text", "")) + len(p.get("data", "")) for p in parts) // 1024
            started = time.monotonic()
            log.info("Gemini 호출 시작: %s, 보낸 양 약 %dKB", model, size_kb)
            try:
                # 모델별 시간 제한이 있으면 SDK가 같은 모델로 다시 시도하지 않게 해서 바로 다음 모델로 간다
                text = _call_gemini(parts, system, schema, model, timeout,
                                    retries=1 if per_model_timeout else None)
            except Exception as exc:  # noqa: BLE001
                last = exc
                quota = quota_info(exc)
                if quota:
                    _rest(model, quota.seconds)
                    log.warning("Gemini %s %s 한도 초과 → %.0f초 쉬게 하고 다음 모델로", model,
                                "하루" if quota.daily else "분당", quota.seconds)
                    continue
                log.warning("Gemini 호출 실패: %s, %.1f초, %s", model, time.monotonic() - started, str(exc)[:160])
                if not is_transient(exc):
                    raise  # 키 오류 등은 다른 모델로 바꿔도 안 되므로 바로 알림
                failed.add(model)
                continue
            log.info("Gemini 호출 성공: %s, %.1f초", model, time.monotonic() - started)
            if not record:   # 검색처럼 따로 정한 순서로 부른 경우: 분석용 모델 기록·표시는 그대로 둔다
                return text
            if model != _active_model:
                log.info("Gemini 모델 %s 사용", model)
            _active_model, _active_since = model, time.monotonic()
            if model_listener:
                try:
                    model_listener(model)
                except Exception:  # noqa: BLE001
                    pass
            return text
        if not waits:   # 쓸 수 있는 모델이 모두 실패함
            if last is None:
                raise QuotaExhausted("쓸 수 있는 Gemini 모델이 없습니다", 0)
            raise last
        wait_s = min(waits)
        limit = settings.llm_max_wait_seconds
        if deadline is not None:
            limit = min(limit, deadline - time.monotonic() - 3)
        if wait_s > limit:
            raise QuotaExhausted(f"모든 Gemini 모델이 호출 한도에 걸림 ({wait_s:.0f}초 뒤 다시 가능)", wait_s)
        log.info("모든 모델이 잠시 한도에 걸림 → %.0f초 기다렸다 보냄", wait_s)
        time.sleep(wait_s)


def clean_title(title: str) -> str:
    title = re.sub(r'[\\/:*?"<>|\r\n\t]', " ", title or "")
    return re.sub(r"\s+", " ", title).strip()[:40]


def valid_date(value: str) -> str:
    m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", (value or "").strip())
    if not m:
        return ""
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat()
    except ValueError:
        return ""


def _make_batches(items: list[AnalysisInput]) -> list[list[AnalysisInput]]:
    """한 번에 보낼 묶음: 개수(LLM_BATCH_SIZE)와 용량(약 12MB, 요청 한도 20MB)을 함께 제한."""
    batches, current, size = [], [], 0
    for inp in items:
        weight = len(inp.text) + len(inp.image or b"") + len(inp.document or b"")
        if current and (len(current) >= settings.llm_batch_size or size + weight > 12 * 1024 * 1024):
            batches.append(current)
            current, size = [], 0
        current.append(inp)
        size += weight
    if current:
        batches.append(current)
    return batches


def _gemini_batch(batch: list[AnalysisInput], courses: dict[str, list[str]],
                  deadline: float | None = None, topics: list[str] | None = None) -> dict[int, Insight]:
    system = SYSTEM_PROMPT.format(categories=", ".join(CATEGORIES))
    text = call_with_retry(build_parts(batch, list(courses), topics), system, INSIGHT_SCHEMA, deadline)
    parsed = _BatchInsights.model_validate_json(text)
    results: dict[int, Insight] = {}
    for f in parsed.files:
        category = f.category if f.category in CATEGORIES else "기타"
        course = normalize_course(f.course, courses)
        if category == "수업" and not course:
            course = ""
        topic = "" if category == "수업" or category in FIXED_FOLDER_CATEGORIES else clean_topic(f.topic)
        results[f.index] = Insight(
            category=category, course=course, topic=topic, title=clean_title(f.title), date=valid_date(f.date),
            summary=(f.summary or "").strip()[:300], keywords=[k.strip() for k in f.keywords if k.strip()][:6],
            name_ok=bool(f.name_ok), source="gemini")
    return results


def analyze(items: list[AnalysisInput], course_lines: list[str],
            on_batch: Callable[[dict[int, Insight]], None] | None = None,
            topics: list[str] | None = None) -> dict[int, Insight]:
    """파일 목록을 분석해 {index: Insight}를 돌려준다.
    on_batch: 묶음 하나가 끝날 때마다 그 결과로 부른다 (바로 저장·진행률 표시용, 호출한 스레드에서 실행)."""
    courses = parse_courses(course_lines)
    if not settings.use_gemini:
        return {inp.index: mock_insight(inp, courses) for inp in items}

    deadline = time.monotonic() + settings.llm_total_budget_seconds

    def run(batch: list[AnalysisInput]) -> dict[int, Insight]:
        try:
            got = _gemini_batch(batch, courses, deadline, topics)
        except Exception as exc:  # noqa: BLE001 — 실패한 묶음만 규칙 기반으로 대체
            log.warning("Gemini 분석 실패 → 규칙 기반으로 대체: %s", str(exc)[:200])
            err = f"{type(exc).__name__}: {str(exc)[:200]}"
            got = {inp.index: mock_insight(inp, courses, "fallback", err) for inp in batch}
        return {inp.index: got.get(inp.index) or mock_insight(
            inp, courses, "fallback", "Gemini 응답에 이 파일이 빠져 규칙 기반으로 분석") for inp in batch}

    # 묶음들을 동시에 보낸다 → 끝나는 대로 결과를 넘긴다 (바로 저장·진행률 표시)
    batches = _make_batches(items)
    results: dict[int, Insight] = {}
    workers = min(settings.llm_concurrency, len(batches)) or 1
    pool = ThreadPoolExecutor(max_workers=workers)
    futures = {pool.submit(run, b): b for b in batches}
    finished = set()
    try:
        # 어디서 멈추든(네트워크·SDK 내부 등) 정한 시간이 지나면 기다리지 않는다 (시연이 멈추지 않도록)
        for fut in as_completed(futures, timeout=settings.llm_total_budget_seconds + 5):
            finished.add(fut)
            got = fut.result()
            results.update(got)
            if on_batch:
                on_batch(got)
    except FuturesTimeout:
        pass
    not_done = [f for f in futures if f not in finished]
    if not_done:
        log.warning("AI 분석이 %.0f초 안에 끝나지 않은 묶음 %d개 → 규칙 기반으로 마무리",
                    settings.llm_total_budget_seconds, len(not_done))
        for fut in not_done:
            fut.cancel()
            for inp in futures[fut]:
                results[inp.index] = mock_insight(inp, courses, "fallback", "AI 응답 시간 초과로 규칙 기반으로 분석")
    pool.shutdown(wait=False, cancel_futures=True)
    return results


# ---------------------------------------------------------------------------
# 마지막 정리: 묶음별로 따로 지은 과목·주제 폴더 이름을 전체를 보고 한 번에 맞춘다
# ---------------------------------------------------------------------------
@dataclass
class FolderItem:
    index: int
    name: str            # 원래 파일 이름 (민감 파일은 여기에 넣지 않는다)
    category: str
    course: str
    topic: str
    title: str
    summary: str


class _FolderChoice(BaseModel):
    index: int
    course: str = ""
    topic: str = ""


class _FolderChoices(BaseModel):
    files: list[_FolderChoice]


CONSOLIDATE_SCHEMA = {
    "type": "object",
    "properties": {"files": {"type": "array", "items": {
        "type": "object",
        "properties": {"index": {"type": "integer"},
                       "course": {"type": "string", "description": "과목 폴더 이름 (분류=수업인 파일만, 모르면 빈 문자열)"},
                       "topic": {"type": "string", "description": "주제 폴더 이름 (수업이 아닌 파일만, 모르면 빈 문자열)"}},
        "required": ["index", "course", "topic"]}}},
    "required": ["files"],
}

CONSOLIDATE_PROMPT = """너는 '파일 정리 비서'의 폴더 이름 맞추기 담당이다.
파일들을 몇 개씩 나눠 따로 분석했기 때문에, 같은 과목·같은 주제인데 폴더 이름이 다르거나 비어 있는 경우가 있다.
전체 목록을 보고 폴더 이름을 맞춰 JSON으로 답한다.

규칙
1. 분류가 '수업'인 파일은 course(과목 폴더)를 정한다. 같은 과목이면 글자까지 같은 이름으로 맞춘다.
   과목이 비어 있어도 제목·요약·파일 이름으로 다른 파일과 같은 과목임이 분명하면 그 과목 이름을 넣는다.
2. 분류가 '수업'이 아닌 파일은 topic(주제 폴더)을 정한다. 같은 활동·단체·프로젝트·행사·업무는 같은 이름으로 묶는다.
   너무 잘게 나누지 않는다. 파일 1개짜리 주제가 여러 개 생기면 더 넓은 주제로 합친다 (예: 전공 신청·재적 → '학사').
   '문서', '자료', '파일', '기타' 같은 막연한 이름은 쓰지 않는다.
3. '기존 과목 폴더'·'기존 주제 폴더'에 같은 것이 있으면 그 이름을 글자 그대로 쓴다.
4. 확실하지 않으면 지금 이름을 그대로 두고, 모르면 빈 문자열로 둔다. 지어내지 않는다.
5. 목록의 모든 index에 답한다."""


def consolidate_parts(items: list[FolderItem], course_names: list[str], topic_names: list[str]) -> list[dict]:
    lines = [f"기존 과목 폴더: {', '.join(course_names) or '(없음)'}",
             f"기존 주제 폴더: {', '.join(topic_names) or '(없음)'}",
             f"아래 {len(items)}개 파일의 폴더 이름을 맞추세요."]
    for it in items:
        lines.append(f"[항목 index={it.index}] 파일: {it.name} | 분류: {it.category} | 과목: {it.course or '(비어 있음)'} | "
                     f"주제: {it.topic or '(비어 있음)'} | 제목: {it.title} | 요약: {shorten(it.summary, 80)}")
    return [{"type": "text", "text": "\n".join(lines)}]


def consolidate(items: list[FolderItem], course_names: list[str], topic_names: list[str],
                timeout: float | None = None) -> dict[int, tuple[str, str]]:
    """{index: (course, topic)} — 바꿀 것만이 아니라 답이 온 항목 전부. 실패하면 예외."""
    deadline = time.monotonic() + (timeout or settings.llm_timeout_seconds + 5)
    text = call_with_retry(consolidate_parts(items, course_names, topic_names), CONSOLIDATE_PROMPT,
                           CONSOLIDATE_SCHEMA, deadline)
    parsed = _FolderChoices.model_validate_json(text)
    known = {it.index for it in items}
    return {f.index: (clean_course(f.course), clean_topic(f.topic)) for f in parsed.files if f.index in known}


def run_with_limit(fn, seconds: float):
    """fn()을 따로 실행하고 seconds가 지나면 기다리지 않고 TimeoutError를 낸다."""
    pool = ThreadPoolExecutor(max_workers=1)
    fut = pool.submit(fn)
    try:
        return fut.result(timeout=seconds)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
