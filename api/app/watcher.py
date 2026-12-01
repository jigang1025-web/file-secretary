"""폴더 감시 데몬 — 정리 폴더에 새 파일이 들어오면 미리 Gemini로 분석해 저장해 둔다.

리눅스 강의의 daemon(항상 실행되는 프로그램)처럼 따로 떠서 계속 돈다:
    python -m app.watcher          (docker compose의 watcher 서비스)

왜 필요한가
- Gemini 무료 등급은 응답이 느리고(요청당 십수 초) 하루 요청 수가 정해져 있다.
- 파일이 들어올 때마다 조금씩 미리 분석해 두면, 사용자가 '폴더 살펴보기'를 누를 때는
  저장된 결과(analysis_cache)를 바로 쓰므로 기다리지 않는다.

동작
1. WATCH_INTERVAL_SECONDS마다 정리 폴더 맨 위의 파일 목록을 본다 (Windows 폴더 연결에서는
   변경 알림이 오지 않을 수 있어 주기적으로 확인하는 polling 방식).
2. 크기·수정 시각이 한 번 더 확인해도 같으면(다운로드가 끝난 파일) 분석 대상으로 삼는다.
3. planner.prefetch()로 분석해 저장한다. 묶음이 끝날 때마다 바로 저장하고 진행률(n/m)을 갱신한다.
4. 실패한 파일은 Gemini 한도가 풀리는 시각에 맞춰(모르면 WATCH_RETRY_SECONDS 뒤) 다시 시도한다.
5. 상태를 watcher_status 표에 적어 설정 화면이 "n/m 준비됨"을 보여 준다.
"""
from __future__ import annotations

import logging
import os
import signal
import time
from dataclasses import dataclass, field
from pathlib import Path


from .config import settings
from . import analyzer, db, search
from .db import WatcherStatus, get_app_settings, init_db
from .folders import current_root
from .planner import list_candidates, prefetch, prune_missing, warm_plan

log = logging.getLogger("app.watcher")
HEARTBEAT = Path(os.getenv("WATCH_HEARTBEAT", "/tmp/watcher.heartbeat"))


@dataclass
class WatchState:
    pending: dict[str, tuple[int, float]] = field(default_factory=dict)   # 처음 본 파일 (안정 확인 대기)
    done: dict[str, tuple[int, float]] = field(default_factory=dict)      # 분석 끝 (ai | local)
    failed: dict[str, tuple[tuple[int, float], float]] = field(default_factory=dict)  # 서명, 다시 시도할 시각
    warm_retry: dict[str, float] = field(default_factory=dict)   # 미리 검색해 둘 질문 → 다시 시도할 시각
    root: Path | None = None           # 지켜보는 정리 폴더 (설정에서 바뀌면 처음부터 다시)
    folders_for: tuple | None = None   # 폴더 이름 맞추기를 미리 해 둔 파일 목록 (바뀌면 다시)


def scan_once(state: WatchState, root: Path, now: float | None = None) -> dict:
    """한 번 둘러보고 상태 요약을 돌려준다 (테스트에서 직접 부른다)."""
    now = time.time() if now is None else now
    files = list_candidates(root, settings.max_files_per_scan)
    current: dict[str, tuple[Path, tuple[int, float]]] = {}
    for p in files:
        try:
            st = p.stat()
        except FileNotFoundError:
            continue
        current[p.name] = (p, (st.st_size, st.st_mtime))
    # 사라진 파일(정리됨·삭제됨)은 잊는다
    for book in (state.pending, state.done, state.failed):
        for name in list(book):
            if name not in current:
                del book[name]

    ready_to_run: list[Path] = []
    for name, (p, sig) in current.items():
        if state.done.get(name) == sig:
            continue
        if name in state.failed:
            old_sig, retry_at = state.failed[name]
            if old_sig == sig:
                if now >= retry_at:          # 다시 시도할 시각이 됨 (이미 다운로드가 끝난 파일)
                    ready_to_run.append(p)
                continue
        if state.pending.get(name) == sig:   # 두 번 연속 같은 크기·시각 → 다운로드 완료로 본다
            ready_to_run.append(p)
        else:
            state.pending[name] = sig

    outcome: dict[str, str] = {}
    if ready_to_run:
        _write_status("analyzing", len(current), len(state.done), len(state.failed),
                      f"새 파일 {len(ready_to_run)}개를 미리 읽는 중")
        base_ready = len(state.done)

        def progress(n: int) -> None:   # 묶음이 끝날 때마다 화면의 숫자를 올린다
            _write_status("analyzing", len(current), base_ready + n, len(state.failed),
                          f"새 파일을 읽는 중 ({base_ready + n}/{len(current)})")

        with db.SessionLocal() as session:
            cfg = get_app_settings(session)
            outcome = prefetch(session, root, cfg, ready_to_run, progress)
        # 한도에 걸려 실패했으면 한도가 풀리는 시각에, 다른 이유면 WATCH_RETRY_SECONDS 뒤에 다시 시도
        rest = analyzer.next_available_in() if settings.use_gemini else 0.0
        retry_after = max(15.0, rest) if rest > 0 else settings.watch_retry_seconds
        for p in ready_to_run:
            sig = current[p.name][1]
            state.pending.pop(p.name, None)
            if outcome.get(p.name, "failed") == "failed":
                state.failed[p.name] = (sig, now + retry_after)
                state.done.pop(p.name, None)
            else:
                state.done[p.name] = sig
                state.failed.pop(p.name, None)

    summary = {"loose": len(current), "ready": len(state.done), "failed": len(state.failed),
               "analyzed_now": sum(1 for v in outcome.values() if v != "failed")}
    if summary["loose"] == 0:
        msg = "정리할 새 파일이 없습니다"
    elif summary["ready"] >= summary["loose"]:
        msg = "새 파일을 모두 미리 읽었습니다"
    elif summary["failed"]:
        wait_min = max(1, round((min(at for _sig, at in state.failed.values()) - now) / 60))
        msg = f"{summary['failed']}개는 AI 응답을 못 받아 약 {wait_min}분 뒤 다시 읽습니다"
    else:
        msg = "새 파일을 확인하는 중입니다"
    _write_status("idle", summary["loose"], summary["ready"], summary["failed"], msg)
    return summary


def warm_once(state: WatchState, summary: dict, now: float | None = None) -> int:
    """파일을 모두 미리 읽은 뒤, 자주 쓰는 검색 질문의 AI 답을 미리 받아 저장해 둔다.
    화면에서 같은 질문을 하면 Gemini를 기다리지 않고 바로 나온다. 새로 저장한 질문 수를 돌려준다.
    Gemini가 실패하면 그 질문만 WATCH_RETRY_SECONDS 뒤에 다시 시도한다."""
    if not (settings.use_gemini and settings.llm_cache and settings.warm_queries):
        return 0
    now = time.time() if now is None else now
    saved = 0
    with db.SessionLocal() as session:
        records = search.current_records(session)
        if not any(not r.sensitive for r in records):   # 아직 '살펴보기'로 색인된 파일이 없음
            return 0
        for q in settings.warm_queries:
            if state.warm_retry.get(q, 0) > now or search.is_cached(session, q, records):
                continue
            _write_status("analyzing", summary["loose"], summary["ready"], summary["failed"],
                          f"자주 쓰는 검색을 미리 준비하는 중 ('{q}')")
            _answer, _hits, source = search.search(session, q, timeout=settings.warm_timeout_seconds)
            if source == "gemini":
                saved += 1
                state.warm_retry.pop(q, None)
                log.info("검색 미리 준비 완료: %s", q)
            else:
                state.warm_retry[q] = time.time() + settings.watch_retry_seconds
                log.info("검색 미리 준비 실패 (%d초 뒤 다시 시도): %s", settings.watch_retry_seconds, q)
    return saved


def warm_folders(state: WatchState, root: Path | None = None) -> bool:
    """파일을 모두 읽었으면 폴더 이름 맞추기(Gemini 1번)도 미리 해 둔다. 파일 목록이 그대로면 다시 하지 않는다."""
    if not (settings.use_gemini and settings.llm_consolidate):
        return False
    snapshot = tuple(sorted(state.done.items()))
    if not snapshot or snapshot == state.folders_for:
        return False
    with db.SessionLocal() as session:
        warm_plan(session, root or current_root(session), get_app_settings(session))
    state.folders_for = snapshot
    log.info("폴더 이름 맞추기 미리 준비 완료 (%d개)", len(snapshot))
    return True


def _write_status(state: str, loose: int, ready: int, failed: int, message: str) -> None:
    try:
        with db.SessionLocal() as session:
            row = session.get(WatcherStatus, 1) or WatcherStatus(id=1)
            row.state, row.loose, row.ready, row.failed, row.message = state, loose, ready, failed, message
            row.updated_at = db.utcnow()
            session.merge(row)
            session.commit()
    except Exception as exc:  # noqa: BLE001 — 상태 기록 실패가 감시를 멈추게 하지 않도록
        log.warning("상태 기록 실패: %s", exc)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    init_db()
    if not settings.use_gemini:
        log.info("Gemini를 쓰지 않는 설정(규칙 기반)이라 미리 분석할 일이 없습니다. 대기만 합니다.")
        _write_status("off", 0, 0, 0, "규칙 기반 모드라 미리 분석을 쓰지 않습니다")
    stopping = False

    def _stop(*_):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, _stop)  # docker compose stop → 깔끔하게 종료
    signal.signal(signal.SIGINT, _stop)
    log.info("폴더 감시 시작 (%d초마다)", settings.watch_interval_seconds)
    state = WatchState()
    missing_since: dict = {}   # 없어진 파일을 처음 본 시각 (prune_missing의 기다림용)
    reanalyze_seen = None      # '기본 모델로 다시 분석'을 누른 시각 (바뀌면 처음부터 다시 읽는다)
    first_cycle = True
    while not stopping:
        HEARTBEAT.touch()  # 컨테이너 healthcheck가 이 파일이 최근에 바뀌었는지 본다
        try:
            with db.SessionLocal() as session:
                root = current_root(session)   # 설정 화면에서 정리 폴더를 바꾸면 다음 주기부터 그 폴더를 본다
        except Exception:  # noqa: BLE001
            root = settings.target_dir.resolve()
        try:
            with db.SessionLocal() as session:
                reanalyze_at = get_app_settings(session).reanalyze_at
        except Exception:  # noqa: BLE001
            reanalyze_at = reanalyze_seen
        analyzer.set_reanalyze_window(reanalyze_at)
        if reanalyze_at != reanalyze_seen:
            if not first_cycle:
                log.info("기본 모델로 다시 분석 요청 → 흩어진 파일을 처음부터 다시 읽습니다")
                state = WatchState(root=root)
            reanalyze_seen = reanalyze_at
        first_cycle = False
        if root != state.root:
            log.info("정리 폴더: %s", root)
            state = WatchState(root=root)
        try:
            with db.SessionLocal() as session:
                # 탐색기에서 지운 파일은 '폴더 안 파일' 수와 찾기 결과에서 뺀다 (정리·되돌리기 도중에 지우지 않게 잠깐 기다림)
                prune_missing(session, root, settings.prune_grace_seconds, missing_since)
        except Exception:  # noqa: BLE001
            log.exception("없어진 파일 정리 중 오류 (다음 주기에 다시 시도)")
        if settings.use_gemini and root.is_dir():
            try:
                summary = scan_once(state, root)
                if summary["analyzed_now"]:
                    log.info("미리 분석: %(analyzed_now)d개 (준비 %(ready)d/%(loose)d)", summary)
                if summary["ready"] >= summary["loose"]:
                    if summary["loose"]:
                        warm_folders(state, root)   # 파일을 다 읽었으면 폴더 이름 맞추기와
                    warm_once(state, summary)       # 자주 쓰는 검색도 미리 준비 (이미 정리된 폴더도)
            except Exception:  # noqa: BLE001 — 한 번 실패해도 데몬은 계속 돈다
                log.exception("감시 중 오류 (다음 주기에 다시 시도)")
        for _ in range(settings.watch_interval_seconds):
            if stopping:
                break
            time.sleep(1)
    log.info("폴더 감시 종료")


if __name__ == "__main__":
    main()
