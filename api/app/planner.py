"""폴더를 살펴보고 '정리 계획'(원래 이름 → 새 이름·폴더)을 만드는 부분.

순서
1. 정리할 폴더 맨 위에 있는 파일 목록 (하위 폴더 = 이미 정리된 것은 건드리지 않음)
2. 내용 지문(SHA-256)으로 중복 파일 찾기
3. 글자·이미지 추출 → 민감 파일 판별 → 개인정보 가리기
4. AI 분석 (Gemini 또는 규칙 기반)
5. 새 이름 만들기: 날짜_과목_제목.확장자 (Windows에서 못 쓰는 문자 제거, 이름 겹침 방지)
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import analyzer
from .config import settings
from .db import AnalysisCache, AppSettings, FileRecord, Plan, PlanItem
from .extractors import Extracted, extract, kind_of
from .security import SENSITIVE_KEYWORDS, detect_sensitive, mask_text

log = logging.getLogger(__name__)

MARKER = ".file-secretary-demo"
SKIP_NAMES = {"desktop.ini", "thumbs.db", ".ds_store", MARKER}
PARTIAL_EXT = {".crdownload", ".part", ".partial", ".download", ".tmp", ".opdownload"}
DUPLICATE_DIR = "중복 파일"

NAME_PATTERNS = {             # 새 이름 규칙: 날짜와 제목만 쓴다 (과목은 폴더 이름으로 충분)
    "date_title": ["date", "title"],
    "title_date": ["title", "date"],
    "title_only": ["title"],
}
LEGACY_PATTERNS = {"date_course_title": "date_title", "course_title_date": "title_date"}  # 예전 설정값


def normalize_pattern(pattern: str | None) -> str:
    pattern = LEGACY_PATTERNS.get(pattern or "", pattern or "")
    return pattern if pattern in NAME_PATTERNS else "date_title"

WINDOWS_RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)),
                    *(f"lpt{i}" for i in range(1, 10))}


# ---------------------------------------------------------------------------
# 경로·이름 도구
# ---------------------------------------------------------------------------
def rel(root: Path, path: Path) -> str:
    return path.relative_to(root).as_posix()


def safe_join(root: Path, relative: str) -> Path:
    """root 밖으로 나가는 경로(../ 등)를 막는다."""
    candidate = (root / relative).resolve()
    if not candidate.is_relative_to(root.resolve()):
        raise ValueError(f"정리 폴더 밖의 경로입니다: {relative}")
    return candidate


def sanitize_component(text: str, max_len: int = 80) -> str:
    """파일·폴더 이름 한 조각에서 Windows에서 못 쓰는 문자를 없앤다."""
    text = re.sub(r'[\\/:*?"<>|\x00-\x1f]', " ", text or "")
    text = re.sub(r"\s+", " ", text).strip().strip(".")
    text = text[:max_len].strip().strip(".")
    if text.lower() in WINDOWS_RESERVED:
        text = f"_{text}"
    return text


def sanitize_dest_dir(value: str) -> str:
    parts = [sanitize_component(p, 60) for p in re.split(r"[\\/]+", value or "")]
    parts = [p for p in parts if p and p not in (".", "..")]
    return "/".join(parts)


def strip_course(title: str, course: str) -> str:
    """제목에 과목명이 또 들어 있으면 뺀다 ('오픈소스 프로그래밍 기말 안내' → '기말 안내')."""
    compact = course.replace(" ", "")
    if compact:
        pattern = r"\s*".join(map(re.escape, compact))
        title = re.sub(pattern, " ", title, flags=re.I)
    return re.sub(r"\s+", " ", title).strip(" _-")


def build_name(pattern: str, date_str: str, course: str, title: str, ext: str) -> str:
    title = sanitize_component(strip_course(title, course), 60) or "파일"
    values = {"date": date_str, "course": sanitize_component(course, 30), "title": title}
    segments = [values[k] for k in NAME_PATTERNS[normalize_pattern(pattern)] if values[k]]
    stem = "_".join(segments)[:120].strip(" ._")
    return f"{stem}{ext.lower()}"


def unique_name(dest_abs: Path, name: str, taken: set[str]) -> str:
    """같은 폴더에 같은 이름이 있으면 '이름 (2).pdf' 처럼 번호를 붙인다 (대소문자 무시 = Windows 기준)."""
    stem, dot, ext = name.rpartition(".")
    if not dot:
        stem, ext = name, ""
    existing = {p.name.lower() for p in dest_abs.iterdir()} if dest_abs.is_dir() else set()
    candidate, n = name, 2
    while candidate.lower() in existing or f"{dest_abs}/{candidate}".lower() in taken:
        candidate = f"{stem} ({n}).{ext}" if ext else f"{stem} ({n})"
        n += 1
    taken.add(f"{dest_abs}/{candidate}".lower())
    return candidate


def course_folders(root: Path) -> list[str]:
    """정리 폴더의 '수업' 아래에 이미 있는 과목 폴더 이름 (사용자가 만든 정리 방식을 따른다)."""
    base = root / "수업"
    if not base.is_dir():
        return []
    return sorted(p.name for p in base.iterdir() if p.is_dir() and not p.name.startswith(".") and p.name != "기타")


def known_courses(root: Path, cfg) -> list[str]:
    """AI에게 알려 줄 과목: 이미 있는 과목 폴더 + 예전에 저장된 과목 목록(있으면)."""
    return list(dict.fromkeys([*course_folders(root), *(cfg.courses or [])]))


# 주제 폴더로 보지 않는 맨 위 폴더 (정해진 폴더·예전 분류 이름)
RESERVED_TOP = {"수업", DUPLICATE_DIR, "개인서류", "기타", *analyzer.CATEGORIES}
PERSONAL_DIR = "개인서류"


def topic_folders(root: Path) -> list[str]:
    """정리 폴더 맨 위에 이미 있는 주제 폴더 이름 (예: 'CCC 동아리'). 같은 주제는 이 이름을 그대로 쓴다."""
    if not root.is_dir():
        return []
    return sorted(p.name for p in root.iterdir()
                  if p.is_dir() and not p.name.startswith(".") and p.name not in RESERVED_TOP)


def dest_dir_for(category: str, course: str, topic: str = "") -> str:
    """수업 → 수업/과목, 설치·압축 파일 → 정해진 폴더, 그 밖 → 주제 폴더 (주제가 없으면 분류 이름)."""
    if category == "수업":
        return f"수업/{sanitize_component(course, 40) or '기타'}"
    if category in analyzer.FIXED_FOLDER_CATEGORIES:
        return category
    return sanitize_component(topic, 40) or category


_WORD = re.compile(r"[가-힣A-Za-z]{2,}")
_NAME_NOISE = {"dpi", "jpg", "png", "pdf", "scan", "img", "image", "copy", "final", "최종", "복사본", "다운로드"}


def personal_dir_for(name: str, others: list[tuple[str, str]]) -> str:
    """민감 파일은 내용을 AI에 보내지 않으므로, 내 컴퓨터에서 파일 이름의 단어만으로
    같은 주제의 다른 파일을 찾아 그 폴더 안의 '개인서류'에 넣는다. 못 찾으면 맨 위 '개인서류'.
    others: (다른 파일의 이름·제목·키워드를 합친 글, 그 파일이 갈 폴더)"""
    words = [w for w in _WORD.findall(Path(name).stem) if w.lower() not in _NAME_NOISE]
    best, best_score = "", 0
    for hay, folder in others:
        score = sum(len(w) for w in words if w in hay)
        if score > best_score:
            best, best_score = folder, score
    if best and best_score >= 3:       # 두 글자 단어 하나('앞면' 등)로는 묶지 않는다
        return f"{best}/{PERSONAL_DIR}"
    return PERSONAL_DIR


# ---------------------------------------------------------------------------
# 날짜
# ---------------------------------------------------------------------------
NAME_DATE = [re.compile(r"(?<!\d)(20\d{2})(\d{2})(\d{2})(?!\d)"),
             re.compile(r"(?<!\d)(20\d{2})[-_.](\d{1,2})[-_.](\d{1,2})(?!\d)")]
_DATE = r"(20\d{2})\s*[.\-/년]\s*(\d{1,2})\s*[.\-/월]\s*(\d{1,2})(?!\d)"
TEXT_DATE = re.compile(r"(?<!\d)" + _DATE)
# '공지일: 2026년 11월 9일'처럼 이름표가 붙은 날짜를 먼저 쓴다 (마감일은 대표 날짜가 아님)
LABELED_DATE = re.compile(r"(?:공지일|게시일|작성일|발행일|결제일|등록일|발급일|작성\s?일자|일자|날짜)\s*[:：]?\s*" + _DATE)
SPREADSHEET_EXT = {".xlsx", ".xls", ".csv"}


def _ymd(y: str, m: str, d: str) -> str:
    try:
        return date(int(y), int(m), int(d)).isoformat()
    except ValueError:
        return ""


def date_from_name(name: str) -> str:
    for pattern in NAME_DATE:
        for m in pattern.finditer(name):
            value = _ymd(*m.groups())
            if value:
                return value
    return ""


def date_from_text(text: str) -> str:
    """문서의 대표 날짜: 이름표가 붙은 날짜 → 없으면 제목 근처(앞 120자)의 날짜."""
    for m in LABELED_DATE.finditer(text[:3000]):
        value = _ymd(*m.groups())
        if value:
            return value
    for m in TEXT_DATE.finditer(text[:120]):
        value = _ymd(*m.groups())
        if value:
            return value
    return ""


def mtime_date(mtime: float) -> str:
    return datetime.fromtimestamp(mtime).date().isoformat()


# ---------------------------------------------------------------------------
# 파일 목록·지문
# ---------------------------------------------------------------------------
def list_candidates(root: Path, limit: int) -> list[Path]:
    files = []
    for p in root.iterdir():
        name = p.name
        if name.startswith(".") or name.startswith("~$") or name.lower() in SKIP_NAMES:
            continue
        if p.suffix.lower() in PARTIAL_EXT or p.is_symlink() or not p.is_file():
            continue
        files.append(p)
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)  # 최근 파일부터
    return files[:limit]


def file_hash(path: Path) -> str:
    """내용 지문. 아주 큰 파일(200MB 초과)은 앞·뒤 4MB와 크기로 빠르게 계산한다."""
    size = path.stat().st_size
    h = hashlib.sha256()
    with path.open("rb") as f:
        if size <= 200 * 1024 * 1024:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                h.update(chunk)
            return h.hexdigest()
        h.update(f.read(4 * 1024 * 1024))
        f.seek(-4 * 1024 * 1024, 2)
        h.update(f.read())
        h.update(str(size).encode())
        return "p:" + h.hexdigest()


# ---------------------------------------------------------------------------
# 계획 만들기
# ---------------------------------------------------------------------------
@dataclass
class _Work:
    path: Path
    rel: str
    size: int
    mtime: float
    sha: str
    ext: str
    kind: str
    flags: list[str] = field(default_factory=list)
    duplicate_of: str = ""
    extracted: Extracted | None = None
    sensitive: bool = False
    sensitive_reason: str = ""
    masked_text: str = ""


def sensitive_title(name: str, text: str, extra: list[str] | None = None) -> str:
    """민감 파일 제목: 파일 이름 → 문서 첫머리 순서로 '가족관계증명서' 같은 단어를 찾는다 (내 컴퓨터에서만)."""
    keywords = SENSITIVE_KEYWORDS + [k for k in (extra or []) if k.strip()]
    for hay in (name.replace(" ", ""), text[:300].replace(" ", "")):
        for kw in keywords:
            if kw.replace(" ", "") in hay:
                return kw.replace(" ", "")
    return ""


def keep_original_name(kind: str, source: str) -> bool:
    """설치 파일·음성/영상은 원래 이름이 더 알아보기 쉽다. 압축 파일은 AI가 안을 보고 이름을 지었을 때만 바꾼다."""
    if kind in ("installer", "media"):
        return True
    return kind in ("archive", "other") and source != "gemini"


def _cache_key(sha: str, cfg, want_image: bool) -> str:
    basis = json.dumps([sha, cfg.courses or [], want_image, settings.gemini_model, analyzer.CACHE_VERSION],
                       ensure_ascii=False)
    return hashlib.sha256(basis.encode()).hexdigest()


def _store_cache(session, key: str, ins: analyzer.Insight) -> None:
    """분석 결과 저장. 감시 데몬과 API가 같은 파일을 동시에 저장해도 오류 없이 넘어간다."""
    try:
        session.merge(AnalysisCache(key=key, insight=dataclasses.asdict(ins)))
        session.commit()
    except IntegrityError:
        session.rollback()


def _analyze_with_cache(session, inputs, works, cfg, want_image, courses: list[str] | None = None,
                        progress=None, topics: list[str] | None = None) -> dict:
    """저장된 Gemini 결과가 있는 파일은 그대로 쓰고, 처음 보는 파일만 Gemini에 보낸다.
    묶음 하나가 끝날 때마다 바로 저장하므로, 중간에 멈춰도 끝난 묶음은 다시 묻지 않는다.
    progress(n): 지금까지 새로 AI 결과를 받은 파일 수를 알려 준다 (감시 데몬 진행률 표시)."""
    courses = (cfg.courses or []) if courses is None else courses
    if not (settings.use_gemini and settings.llm_cache) or not inputs:
        return analyzer.analyze(inputs, courses, topics=topics)
    keys = {inp.index: _cache_key(works[inp.index].sha, cfg, want_image) for inp in inputs}
    rows = {r.key: r for r in session.scalars(select(AnalysisCache).where(AnalysisCache.key.in_(keys.values())))}
    session.commit()  # AI를 기다리는 동안 DB 트랜잭션을 열어 두지 않는다
    insights: dict = {}
    misses = []
    for inp in inputs:
        row = rows.get(keys[inp.index])
        if row:
            insights[inp.index] = analyzer.Insight(**row.insight)
        else:
            misses.append(inp)
    if misses:
        saved = [0]

        def on_batch(got: dict) -> None:
            for index, ins in got.items():
                if ins.source == "gemini":  # 실패해서 규칙 기반으로 대신한 결과는 저장하지 않음
                    _store_cache(session, keys[index], ins)
                    saved[0] += 1
            if progress:
                progress(saved[0])

        insights.update(analyzer.analyze(misses, courses, on_batch=on_batch, topics=topics))
    log.info("AI 분석: 저장된 결과 %d개, 새로 분석 %d개", len(inputs) - len(misses), len(misses))
    return insights


def _collect(session: Session, root: Path, paths: list[Path]) -> list[_Work]:
    """① 파일 정보와 내용 지문 → ② 중복 표시 → 오래된 설치 파일 표시."""
    works: list[_Work] = []
    for p in paths:
        st = p.stat()
        works.append(_Work(path=p, rel=rel(root, p), size=st.st_size, mtime=st.st_mtime,
                           sha=file_hash(p), ext=p.suffix.lower(), kind=kind_of(p.suffix)))

    # ② 중복: 같은 지문 중 가장 오래된 파일을 원본으로 본다
    by_hash: dict[str, list[_Work]] = {}
    for w in works:
        by_hash.setdefault(w.sha, []).append(w)
    for group in by_hash.values():
        group.sort(key=lambda w: (w.mtime, len(w.path.name)))
        for dup in group[1:]:
            dup.duplicate_of = group[0].path.name
            dup.flags.append(f"'{group[0].path.name}'와 내용이 같은 중복 파일")
    current = {w.rel for w in works}
    for w in works:
        if w.duplicate_of:
            continue
        twin = session.scalars(select(FileRecord).where(FileRecord.root == str(root), FileRecord.sha256 == w.sha)).first()
        if twin and twin.path_rel not in current and safe_join(root, twin.path_rel).exists():
            w.duplicate_of = twin.path_rel
            w.flags.append(f"이미 정리된 '{twin.path_rel}'와 같은 파일")

    # 오래된 설치 파일
    now = time.time()
    for w in works:
        if w.kind == "installer" and now - w.mtime > settings.old_installer_days * 86400:
            w.flags.append(f"{settings.old_installer_days}일 넘은 설치 파일 — 지워도 되는지 확인해 보세요")
    return works


def _extract_all(targets: list[_Work], cfg: AppSettings, want_image: bool) -> None:
    """③ 내용 추출 (병렬) → 민감 판별 → 가리기."""
    def _extract(w: _Work) -> Extracted:
        return extract(w.path, settings.max_text_chars, want_image=want_image,
                       ocr=settings.ocr_enabled and w.kind == "image")

    with ThreadPoolExecutor(max_workers=settings.extract_workers) as pool:
        for w, ex in zip(targets, pool.map(_extract, targets)):
            w.extracted = ex
            check = detect_sensitive(w.path.name, f"{ex.text}\n{ex.ocr_text}", cfg.extra_sensitive_keywords)
            w.sensitive, w.sensitive_reason = check.sensitive, check.reason
            if not w.sensitive:
                w.masked_text, _ = mask_text(ex.text)


def _make_inputs(works: list[_Work], want_image: bool) -> list[analyzer.AnalysisInput]:
    """④ AI에 보낼 입력 (중복·민감·추출 안 한 파일 제외)."""
    inputs: list[analyzer.AnalysisInput] = []
    for i, w in enumerate(works):
        if w.duplicate_of or w.sensitive or w.extracted is None:
            continue
        ex = w.extracted
        inputs.append(analyzer.AnalysisInput(
            index=i, name=w.path.name, ext=w.ext, kind=w.kind, size=w.size,
            date_hint=date_from_name(w.path.name) or ex.exif_date or mtime_date(w.mtime),
            text=w.masked_text, ocr_text=ex.ocr_text,
            image=ex.image if want_image else None, image_mime=ex.image_mime,
            document=ex.document if settings.use_gemini else None))
    return inputs


def forget_analysis(session: Session, root: Path, cfg: AppSettings) -> int:
    """'기본 모델로 다시 분석': 지금 폴더의 흩어진 파일에 저장된 AI 분석·폴더 이름 맞추기·검색 답을 지운다.
    지운 파일 수를 돌려준다. 파일 자체와 정리 기록은 건드리지 않는다."""
    from .db import SearchCache

    root = root.resolve()
    works = _collect(session, root, list_candidates(root, settings.max_files_per_scan))
    keys = {_cache_key(w.sha, cfg, cfg.analyze_images) for w in works if not w.duplicate_of}
    gone = 0
    for row in session.scalars(select(AnalysisCache).where(AnalysisCache.key.in_(keys))).all():
        session.delete(row)
        gone += 1
    for row in session.scalars(select(AnalysisCache).where(AnalysisCache.key.like("consolidate:%"))).all():
        session.delete(row)
    for row in session.scalars(select(SearchCache)).all():
        session.delete(row)
    session.commit()
    return gone


def prefetch(session: Session, root: Path, cfg: AppSettings, paths: list[Path], progress=None) -> dict[str, str]:
    """감시 데몬용: 새 파일을 미리 Gemini로 분석해 저장만 한다 (계획은 만들지 않음).

    돌려주는 값: {상대 경로: "ai"(AI 결과 저장됨) | "local"(중복·민감 → AI 불필요) | "failed"(나중에 다시)}
    """
    root = root.resolve()
    if not (settings.use_gemini and settings.llm_cache) or not paths:
        return {}
    works = _collect(session, root, paths)
    want_image = cfg.analyze_images
    keys = {w.rel: _cache_key(w.sha, cfg, want_image) for w in works if not w.duplicate_of}
    have = set(session.scalars(select(AnalysisCache.key).where(AnalysisCache.key.in_(keys.values()))))
    session.commit()
    todo = [w for w in works if not w.duplicate_of and keys[w.rel] not in have]
    _extract_all(todo, cfg, want_image)
    insights = _analyze_with_cache(session, _make_inputs(works, want_image), works, cfg, want_image,
                                   known_courses(root, cfg), progress, topic_folders(root))
    outcome: dict[str, str] = {}
    for i, w in enumerate(works):
        if w.duplicate_of or w.sensitive:
            outcome[w.rel] = "local"
        elif keys[w.rel] in have or (insights.get(i) and insights[i].source == "gemini"):
            outcome[w.rel] = "ai"
        else:
            outcome[w.rel] = "failed"
    return outcome


def _consolidate(session, works, insights: dict, known: list[str], topics: list[str]) -> None:
    """마지막 정리 (Gemini 1번): 묶음마다 따로 지은 과목·주제 폴더 이름을 전체를 보고 맞춘다.
    같은 목록이면 저장해 둔 답을 다시 쓰고, 실패하면 묶음별 결과를 그대로 둔다."""
    if not (settings.use_gemini and settings.llm_consolidate):
        return
    items = []
    for i, w in enumerate(works):
        ins = insights.get(i)
        if ins is None or w.duplicate_of or w.sensitive or ins.category in analyzer.FIXED_FOLDER_CATEGORIES:
            continue
        items.append(analyzer.FolderItem(index=i, name=w.path.name, category=ins.category, course=ins.course,
                                         topic=ins.topic, title=ins.title, summary=ins.summary))
    if len(items) < 2:
        return
    basis = json.dumps([analyzer.CACHE_VERSION, known, topics, settings.gemini_model,
                        [dataclasses.astuple(it) for it in items]], ensure_ascii=False)
    key = "consolidate:" + hashlib.sha256(basis.encode()).hexdigest()
    row = session.get(AnalysisCache, key) if settings.llm_cache else None
    session.commit()
    if row:
        choices = {int(k): tuple(v) for k, v in row.insight.get("files", {}).items()}
    else:
        try:
            choices = analyzer.consolidate(items, known, topics)
        except Exception as exc:  # noqa: BLE001 — 정리 호출이 실패해도 묶음별 결과로 계획은 만든다
            log.warning("폴더 이름 맞추기 실패 → 묶음별 결과 그대로 사용: %s", str(exc)[:160])
            return
        if settings.llm_cache:
            try:
                session.merge(AnalysisCache(key=key, insight={"files": {str(k): list(v) for k, v in choices.items()}}))
                session.commit()
            except IntegrityError:
                session.rollback()
    course_map = analyzer.parse_courses(known)
    topic_map = analyzer.parse_courses(topics)
    changed = 0
    for it in items:
        course, topic = choices.get(it.index, ("", ""))
        ins = insights[it.index]
        if ins.category == "수업" and course:
            course = analyzer.normalize_course(course, course_map)
            changed += course != ins.course
            ins.course = course
        elif ins.category != "수업" and topic:
            topic = analyzer.normalize_course(topic, topic_map)
            changed += topic != ins.topic
            ins.topic = topic
    log.info("폴더 이름 맞추기: %d개 중 %d개 바뀜%s", len(items), changed, " (저장된 결과)" if row else "")


def _prepare(session: Session, root: Path, cfg: AppSettings, limit: int | None = None):
    """정리 계획에 필요한 분석을 모두 끝낸다: 파일 정보 → 내용 읽기 → AI 분석(저장 결과 우선) → 폴더 이름 맞추기."""
    limit = min(limit or settings.max_files_per_scan, settings.max_files_per_scan)
    analyzer.set_reanalyze_window(cfg.reanalyze_at)
    works = _collect(session, root, list_candidates(root, limit))
    want_image = settings.use_gemini and cfg.analyze_images
    _extract_all([w for w in works if not w.duplicate_of], cfg, want_image)
    inputs = _make_inputs(works, want_image)
    known = known_courses(root, cfg)
    topics = topic_folders(root)
    insights = _analyze_with_cache(session, inputs, works, cfg, want_image, known, topics=topics)
    course_map = analyzer.parse_courses(known)
    topic_map = analyzer.parse_courses(topics)
    for ins in insights.values():
        # 저장해 둔 결과의 과목·주제도 지금 있는 폴더 이름에 맞춘다 (같은 것이 폴더 두 개로 갈라지지 않게)
        ins.course = analyzer.normalize_course(ins.course, course_map) if ins.category == "수업" else ""
        ins.topic = analyzer.normalize_course(ins.topic, topic_map) if ins.topic else ""
    _consolidate(session, works, insights, known, topics)
    return works, insights


def warm_plan(session: Session, root: Path, cfg: AppSettings) -> None:
    """감시 데몬용: 폴더 이름 맞추기까지 미리 해 두어 '폴더 살펴보기'가 Gemini를 기다리지 않게 한다."""
    _prepare(session, root.resolve(), cfg)


def build_plan(session: Session, root: Path, cfg: AppSettings, limit: int | None = None) -> Plan:
    root = root.resolve()
    prune_missing(session, root)
    works, insights = _prepare(session, root, cfg, limit)

    # ⑤ 새 이름·폴더 (민감 파일은 다른 파일의 폴더가 정해진 뒤에 자리를 찾는다)
    plan = Plan(status="draft", total=len(works), root=str(root))
    taken: set[str] = set()
    sources: set[str] = set()
    decided: dict[int, tuple[analyzer.Insight, str]] = {}
    for i, w in enumerate(works):
        if w.duplicate_of or w.sensitive:
            continue
        ins = insights.get(i) or analyzer.Insight(category="기타", title=w.path.stem)
        decided[i] = (ins, dest_dir_for(ins.category, ins.course, ins.topic))
    others = [(f"{works[i].path.stem} {ins.title} {' '.join(ins.keywords)}", dest)
              for i, (ins, dest) in decided.items()]

    for i, w in enumerate(works):
        ex = w.extracted
        if w.duplicate_of:
            ins = analyzer.Insight(category=DUPLICATE_DIR, title=w.path.stem, source="rule",
                                   summary="중복 파일이라 분석하지 않았습니다.")
            dest, new_name = DUPLICATE_DIR, w.path.name
        else:
            if w.sensitive:
                local_text = f"{ex.text}\n{ex.ocr_text}" if ex else ""
                ins = analyzer.sensitive_insight(
                    analyzer.AnalysisInput(index=i, name=w.path.name, ext=w.ext, kind=w.kind, size=w.size,
                                           date_hint=""),
                    sensitive_title(w.path.name, local_text, cfg.extra_sensitive_keywords))
                dest = personal_dir_for(w.path.name, others)
            else:
                ins, dest = decided[i]
                if ins.topic and ins.topic not in ins.keywords:   # 주제 이름으로도 찾을 수 있게
                    ins.keywords = [*ins.keywords, ins.topic][:7]
            text_for_date = "" if (w.sensitive or w.ext in SPREADSHEET_EXT) else (ex.text if ex else "")
            day = (ins.date or date_from_text(text_for_date) or date_from_name(w.path.name)
                   or (ex.exif_date if ex else "") or mtime_date(w.mtime))
            ins.date = day
            if keep_original_name(w.kind, ins.source):
                new_name = w.path.name
            elif cfg.keep_good_names is not False and ins.name_ok and not w.sensitive:
                new_name = w.path.name
                w.flags = [*w.flags, "이름이 이미 알아보기 쉬워 그대로 둠"]
            else:
                new_name = build_name(cfg.name_pattern, day, ins.course, ins.title, w.ext)
        new_name = unique_name(safe_join(root, dest), new_name, taken)
        sources.add(ins.source)
        errors = [e for e in ((ex.error if ex else None), ins.error) if e]
        preview = ""
        if ex and not w.sensitive:
            preview = (w.masked_text or ex.ocr_text)[:300]
        plan.items.append(PlanItem(
            src_rel=w.rel, size=w.size, mtime=w.mtime, sha256=w.sha, ext=w.ext, kind=w.kind,
            category=ins.category, course=ins.course, title=ins.title, date=ins.date,
            summary=ins.summary, keywords=ins.keywords, new_name=new_name, dest_dir=dest,
            include=True, sensitive=w.sensitive, sensitive_reason=w.sensitive_reason,
            flags=w.flags, source=ins.source, error="; ".join(errors) or None, preview=preview))
        _upsert_record(session, str(root), w.rel, w, ins, preview)

    plan.llm_source = "gemini" if "gemini" in sources else ("fallback" if "fallback" in sources else "mock")
    session.add(plan)
    session.commit()
    session.refresh(plan)
    return plan


def _upsert_record(session: Session, root_key: str, rel_path: str, w: _Work, ins: analyzer.Insight, excerpt: str) -> None:
    """정리 전에도 검색할 수 있도록 지금 위치로 색인해 둔다 (정리 폴더별로 따로)."""
    rec = session.scalars(select(FileRecord).where(FileRecord.root == root_key, FileRecord.path_rel == rel_path)).first()
    if rec is None:
        rec = FileRecord(root=root_key, path_rel=rel_path)
        session.add(rec)
    rec.original_name = w.path.name
    rec.title, rec.category, rec.course, rec.date = ins.title, ins.category, ins.course, ins.date
    rec.summary, rec.keywords = ins.summary, ins.keywords
    rec.excerpt = excerpt
    rec.sensitive, rec.sha256, rec.size, rec.ext = w.sensitive, w.sha, w.size, w.ext


REINDEX_DEPTH = 4


def prune_missing(session: Session, root: Path, grace_seconds: float = 0,
                  pending: dict | None = None, now: float | None = None) -> int:
    """탐색기에서 지우거나 옮겨서 실제로 없어진 파일을 목록에서 뺀다. 뺀 개수를 돌려준다.
    폴더 자체가 안 보이거나 텅 비어 있으면(연결이 끊긴 경우일 수 있으므로) 아무것도 지우지 않는다.
    grace_seconds·pending(감시 데몬용): 처음 없어진 것을 본 뒤 그 시간이 지나도 계속 없을 때만 뺀다.
    → 정리·되돌리기가 파일을 옮기는 도중(목록 고치기 전)에 지워 버리는 일을 막는다."""
    root = root.resolve()
    try:
        if not root.is_dir() or not any(root.iterdir()):
            return 0
    except OSError:
        return 0
    now = time.monotonic() if now is None else now
    gone, still_missing = [], set()
    for rec in session.scalars(select(FileRecord).where(FileRecord.root == str(root))):
        try:
            missing = not safe_join(root, rec.path_rel).is_file()
        except (ValueError, OSError):
            missing = True
        if not missing:
            continue
        if grace_seconds and pending is not None:
            key = (rec.id, rec.path_rel)
            still_missing.add(key)
            if now - pending.setdefault(key, now) < grace_seconds:
                continue
        gone.append(rec)
    if pending is not None:   # 다시 생겼거나 위치가 바뀐 파일은 기다리는 목록에서 뺀다
        for key in list(pending):
            if key not in still_missing:
                pending.pop(key, None)
    for rec in gone:
        session.delete(rec)
        if pending is not None:
            pending.pop((rec.id, rec.path_rel), None)
    if gone:
        session.commit()
        log.info("없어진 파일 %d개를 목록에서 뺐습니다", len(gone))
    return len(gone)


def reindex_existing(session: Session, root: Path, cfg: AppSettings, limit: int = 400) -> int:
    """정리 폴더를 바꿨을 때, 하위 폴더에 이미 정리돼 있는 파일을 검색 색인에 넣는다 (Gemini 호출 없음).
    저장된 AI 분석이 있으면 그 결과를, 없으면 파일 이름과 폴더 이름으로 색인한다. 새로 색인한 파일 수를 돌려준다."""
    import os

    root = root.resolve()
    key = str(root)
    prune_missing(session, root)
    have = set(session.scalars(select(FileRecord.path_rel).where(FileRecord.root == key)))
    want_image = settings.use_gemini and cfg.analyze_images
    count = 0
    for dirpath, dirnames, filenames in os.walk(root):
        here = Path(dirpath)
        depth = len(here.relative_to(root).parts)
        dirnames[:] = sorted(n for n in dirnames if not n.startswith(".") and depth < REINDEX_DEPTH)
        if here == root:
            continue  # 맨 위의 흩어진 파일은 '폴더 살펴보기'가 색인한다
        for fn in sorted(filenames):
            if fn.startswith("."):
                continue
            p = here / fn
            r = rel(root, p)
            if r in have:
                continue
            if count >= limit:
                session.commit()
                return count
            try:
                st = p.stat()
                w = _Work(path=p, rel=r, size=st.st_size, mtime=st.st_mtime, sha=file_hash(p),
                          ext=p.suffix.lower(), kind=kind_of(p.suffix))
            except OSError:
                continue
            folders = list(Path(r).parts[:-1])
            row = session.get(AnalysisCache, _cache_key(w.sha, cfg, want_image))
            if row:
                ins = analyzer.Insight(**row.insight)
            else:
                in_class = folders[0] == "수업"
                ins = analyzer.Insight(category="수업" if in_class else "기타",
                                       course=folders[1] if in_class and len(folders) > 1 else "",
                                       title=p.stem, source="rule")
            ins.keywords = list(dict.fromkeys([*ins.keywords, *[f for f in folders if f != "수업"]]))[:8]
            w.sensitive = PERSONAL_DIR in folders or ins.category == "개인서류"
            _upsert_record(session, key, r, w, ins, "")
            count += 1
    session.commit()
    return count
