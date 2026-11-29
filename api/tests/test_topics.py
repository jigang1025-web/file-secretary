"""주제별 폴더(A) · 마지막 폴더 이름 맞추기(B) · 개인서류를 주제 폴더 안에(D)."""
import re

from app import planner
from app.config import settings
from app.db import get_app_settings


def by_name(body: dict) -> dict[int, str]:
    """요청에 담긴 [파일 index=N] 이름: X → {N: X}"""
    from tests.conftest import FakeGemini
    text = FakeGemini.texts(body)
    return {int(i): n for i, n in re.findall(r"\[파일 index=(\d+)\] 이름: ([^|]+?) \|", text)}


def responder(table: dict[str, dict]):
    """파일 이름 → AI 답(분류·과목·주제·제목)"""
    def respond(indexes, body):
        names = by_name(body)
        out = []
        for i in indexes:
            spec = table.get(names[i], {})
            out.append({"index": i, "category": spec.get("category", "문서"), "course": spec.get("course", ""),
                        "topic": spec.get("topic", ""), "title": spec.get("title", names[i].rsplit(".", 1)[0]),
                        "date": "", "summary": spec.get("summary", "요약"), "keywords": spec.get("keywords", []),
                        "name_ok": False})
        return {"files": out}
    return respond


def dests(plan) -> dict[str, str]:
    return {i.src_rel: i.dest_dir for i in plan.items}


def test_files_go_to_topic_folders(session, app_env, fake_gemini):
    """수업이 아닌 파일은 '문서'가 아니라 내용의 주제 폴더로, 막연한 주제는 분류 이름으로."""
    (app_env / "동방수칙.txt").write_text("강원대 CCC 동아리방 사용 수칙", encoding="utf-8")
    (app_env / "재적.txt").write_text("2학기 재적 확인", encoding="utf-8")
    (app_env / "메모.txt").write_text("아무 메모", encoding="utf-8")
    fake_gemini.file_responder = responder({
        "동방수칙.txt": {"topic": "CCC 동아리"},
        "재적.txt": {"topic": "학사"},
        "메모.txt": {"topic": "문서"},            # 막연한 이름은 쓰지 않음
    })
    plan = planner.build_plan(session, app_env, get_app_settings(session))
    d = dests(plan)
    assert d["동방수칙.txt"] == "CCC 동아리" and d["재적.txt"] == "학사"
    assert d["메모.txt"] == "문서"


def test_existing_topic_folder_is_reused(session, app_env, fake_gemini):
    (app_env / "CCC 동아리").mkdir()                     # 사용자가 이미 만든 주제 폴더
    (app_env / "이름표.txt").write_text("CCC 수련회 이름표", encoding="utf-8")
    fake_gemini.file_responder = responder({"이름표.txt": {"topic": "CCC"}})
    plan = planner.build_plan(session, app_env, get_app_settings(session))
    assert dests(plan)["이름표.txt"] == "CCC 동아리"
    prompt = fake_gemini.texts(fake_gemini.requests[0]["body"])
    assert "기존 주제 폴더: CCC 동아리" in prompt


def test_consolidation_fills_missing_course(session, app_env, fake_gemini, monkeypatch):
    """묶음끼리 서로 몰라 과목이 비었던 파일을 마지막 정리에서 같은 과목으로 맞춘다 (한 번만 호출, 다음엔 저장된 답)."""
    settings.llm_consolidate = True
    settings.llm_cache = True
    monkeypatch.setattr(settings, "llm_batch_size", 1)     # 파일마다 따로 분석 → 서로 모름
    (app_env / "연표.txt").write_text("한국근현대사 연표 과제", encoding="utf-8")
    (app_env / "개항과근대.txt").write_text("개항과 근대 강의", encoding="utf-8")
    fake_gemini.file_responder = responder({
        "연표.txt": {"category": "수업", "course": "한국근현대사"},
        "개항과근대.txt": {"category": "수업", "course": ""},
    })
    seen = {}

    def folders(indexes, body):
        text = fake_gemini.texts(body)
        seen["text"] = text
        idx = int(re.search(r"\[항목 index=(\d+)\] 파일: 개항과근대", text).group(1))
        return {"files": [{"index": idx, "course": "한국근현대사", "topic": ""}]}

    fake_gemini.folder_responder = folders
    plan = planner.build_plan(session, app_env, get_app_settings(session))
    assert dests(plan)["개항과근대.txt"] == "수업/한국근현대사"
    calls = len(fake_gemini.requests)
    assert calls == 3                                      # 파일 2개 + 정리 1번
    planner.build_plan(session, app_env, get_app_settings(session))
    assert len(fake_gemini.requests) == calls               # 같은 목록이면 저장된 답을 씀


def test_consolidation_failure_keeps_batch_results(session, app_env, fake_gemini):
    settings.llm_consolidate = True
    (app_env / "a.txt").write_text("CCC 수칙", encoding="utf-8")
    (app_env / "b.txt").write_text("CCC 점수", encoding="utf-8")
    fake_gemini.file_responder = responder({"a.txt": {"topic": "CCC 동아리"}, "b.txt": {"topic": "보물찾기"}})
    fake_gemini.folder_responder = lambda idx, body: {"files": "형식 오류"}
    plan = planner.build_plan(session, app_env, get_app_settings(session))
    assert dests(plan) == {"a.txt": "CCC 동아리", "b.txt": "보물찾기"}


def test_personal_file_goes_into_its_topic_folder(session, app_env, fake_gemini):
    """민감 파일은 AI에 보내지 않고, 이름이 비슷한 파일의 주제 폴더 안 '개인서류'로 간다."""
    settings.llm_consolidate = True
    (app_env / "따끌로반 단기선교 기도편지.txt").write_text("단기선교 기도편지 소식", encoding="utf-8")
    (app_env / "기도편지_후원.txt").write_text("후원 계좌번호 123-456-789012 예금주 홍길동", encoding="utf-8")
    (app_env / "통장사본.txt").write_text("예금주 홍길동 계좌번호 123-456-789012", encoding="utf-8")
    fake_gemini.file_responder = responder({"따끌로반 단기선교 기도편지.txt": {"topic": "따끌로반 선교"}})
    plan = planner.build_plan(session, app_env, get_app_settings(session))
    d = dests(plan)
    assert d["따끌로반 단기선교 기도편지.txt"] == "따끌로반 선교"
    assert d["기도편지_후원.txt"] == "따끌로반 선교/개인서류"
    assert d["통장사본.txt"] == "개인서류"                     # 비슷한 파일이 없으면 맨 위 개인서류
    sent = str([r["body"]["input"] for r in fake_gemini.requests])
    assert "기도편지_후원" not in sent and "123-456-789012" not in sent   # 정리 호출에도 민감 파일은 안 보냄


def test_personal_dir_needs_a_real_match():
    others = [("기도편지 앞면 선교 소식", "따끌로반 선교")]
    assert planner.personal_dir_for("기도편지_앞면_300dpi.png", others) == "따끌로반 선교/개인서류"
    assert planner.personal_dir_for("앞면.png", others) == "개인서류"        # 두 글자 한 단어로는 묶지 않음
    assert planner.personal_dir_for("주민등록등본.pdf", others) == "개인서류"


def test_watcher_prepares_folder_names(session, app_env, fake_gemini):
    """감시 데몬이 폴더 이름 맞추기까지 미리 해 두면 '폴더 살펴보기'는 Gemini를 부르지 않는다."""
    from app.watcher import WatchState, scan_once, warm_folders

    settings.llm_consolidate = True
    settings.llm_cache = True
    settings.target_dir = app_env
    (app_env / "a.txt").write_text("CCC 수칙", encoding="utf-8")
    (app_env / "b.txt").write_text("재적 확인", encoding="utf-8")
    state = WatchState()
    scan_once(state, app_env)
    scan_once(state, app_env)
    assert warm_folders(state) is True
    assert warm_folders(state) is False                    # 파일이 그대로면 다시 하지 않음
    calls = len(fake_gemini.requests)
    planner.build_plan(session, app_env, get_app_settings(session))
    assert len(fake_gemini.requests) == calls
