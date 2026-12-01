"""정리 폴더 고르기 — 내 사용자 폴더 안에서 탐색·검색해 바꾸고, 폴더마다 기록·색인이 섞이지 않는다."""
import pytest

from app import folders, planner
from app.config import settings
from app.db import FileRecord, get_app_settings


@pytest.fixture()
def home(app_env, tmp_path, monkeypatch):
    """가짜 사용자 폴더: Downloads(파일 2개), 문서/학교, 숨김·프로그램 폴더."""
    h = tmp_path / "home"
    (h / "Downloads").mkdir(parents=True)
    (h / "Downloads" / "memo.txt").write_text("오픈소스 과제 메모", encoding="utf-8")
    (h / "Downloads" / "notice.txt").write_text("기말 프로젝트 공지", encoding="utf-8")
    (h / "Documents" / "학교").mkdir(parents=True)
    (h / "AppData" / "Local").mkdir(parents=True)
    (h / ".ssh").mkdir()
    monkeypatch.setattr(settings, "browse_root", str(h))
    monkeypatch.setattr(settings, "host_home_label", "C:/Users/me")
    return h


def test_list_and_search_hide_program_folders(home):
    top = folders.list_dirs("")
    names = [d["name"] for d in top["dirs"]]
    assert names == ["Documents", "Downloads"]                 # AppData·숨김 폴더는 안 보임
    assert [d["files"] for d in top["dirs"]] == [0, 2]
    assert [d["folders"] for d in top["dirs"]] == [1, 0]           # Documents 안에 '학교' 폴더 1개
    assert top["folders"] == 2
    assert folders.list_dirs("Documents")["dirs"][0]["rel"] == "Documents/학교"
    assert [f["rel"] for f in folders.search_dirs("학교")] == ["Documents/학교"]
    assert folders.search_dirs("local") == []                  # AppData 안은 찾지도 않음


@pytest.mark.parametrize("bad", ["", "..", "../etc", "AppData", "AppData/Local", ".ssh", "없는폴더"])
def test_cannot_choose_unsafe_folders(home, bad):
    with pytest.raises(folders.FolderError):
        folders.resolve_rel(bad)


def test_choose_folder_switches_everything(client, home, app_env):
    cfg = client.get("/api/v1/settings").json()
    assert cfg["browse_enabled"] and cfg["is_default_folder"]
    r = client.put("/api/v1/folder", json={"rel": "Downloads"})
    assert r.status_code == 200
    out = r.json()
    assert out["target_dir"] == "C:/Users/me/Downloads" and out["target_rel"] == "Downloads"
    assert not out["is_default_folder"] and not out["demo_reset_available"]   # 진짜 폴더에선 연습 초기화 없음
    assert client.get("/api/v1/stats").json()["loose_files"] == 2
    plan = client.post("/api/v1/plans").json()
    assert {i["src_rel"] for i in plan["items"]} == {"memo.txt", "notice.txt"}
    # 연습 폴더 초기화는 연습 폴더를 쓸 때만
    assert client.post("/api/v1/demo/reset").status_code == 409
    # 다시 기본 폴더로
    back = client.put("/api/v1/folder", json={"rel": ""}).json()
    assert back["is_default_folder"] and back["target_rel"] == ""


def test_bad_folder_is_rejected(client, home):
    assert client.put("/api/v1/folder", json={"rel": "AppData"}).status_code == 400
    assert client.get("/api/v1/folders", params={"rel": "../.."}).status_code == 400


def test_undo_uses_the_folder_where_it_was_applied(client, home, app_env):
    """정리한 뒤 다른 폴더로 바꿔도, 되돌리기는 정리했던 폴더에서 한다."""
    client.put("/api/v1/folder", json={"rel": "Downloads"})
    plan = client.post("/api/v1/plans").json()
    batch = client.post(f"/api/v1/plans/{plan['id']}/apply").json()
    assert batch["moved"] == 2
    assert not (home / "Downloads" / "memo.txt").exists()
    client.put("/api/v1/folder", json={"rel": ""})            # 연습 폴더로 바꾼 뒤
    r = client.post(f"/api/v1/batches/{batch['id']}/undo")
    assert r.status_code == 200
    assert (home / "Downloads" / "memo.txt").exists() and (home / "Downloads" / "notice.txt").exists()


def test_search_index_is_per_folder(client, session, home, app_env):
    """폴더를 바꾸면 그 폴더의 파일만 찾고, 이미 정리돼 있던 파일도 색인된다 (Gemini 호출 없이)."""
    (app_env / "wifi.txt").write_text("카페 와이파이 비밀번호 1234", encoding="utf-8")
    client.post("/api/v1/plans")                               # 기본 폴더 파일 색인
    (home / "Downloads" / "수업" / "자료구조").mkdir(parents=True)
    (home / "Downloads" / "수업" / "자료구조" / "중간고사 범위.txt").write_text("자료구조 중간고사 범위", encoding="utf-8")
    client.put("/api/v1/folder", json={"rel": "Downloads"})
    root = str((home / "Downloads").resolve())
    rec = session.query(FileRecord).filter(FileRecord.root == root, FileRecord.path_rel == "수업/자료구조/중간고사 범위.txt").first()
    assert rec is not None and rec.course == "자료구조"
    res = client.get("/api/v1/search", params={"q": "와이파이 비밀번호"}).json()
    assert all("wifi" not in h["file"]["path_rel"] for h in res["results"])   # 다른 폴더 파일은 안 나옴
    res = client.get("/api/v1/search", params={"q": "자료구조 중간고사"}).json()
    assert res["results"] and res["results"][0]["file"]["path_rel"].startswith("수업/자료구조/")


def test_folder_picker_off_without_home(client):
    cfg = client.get("/api/v1/settings").json()
    assert not cfg["browse_enabled"]
    assert client.put("/api/v1/folder", json={"rel": "Downloads"}).status_code == 400


def test_settings_show_examples_and_model_used(client, session, app_env, fake_gemini):
    """찾기 예시 질문은 서버 설정에서 오고, '지금 쓰는 AI'는 실제로 답한 모델로 바뀐다."""
    cfg = client.get("/api/v1/settings").json()
    assert cfg["examples"] == settings.warm_queries and "기말 프로젝트 공지" not in cfg["examples"]
    assert cfg["ai_model"] == ""
    settings.gemini_fallback_models = ["backup-lite"]
    fake_gemini.fail_models = {settings.gemini_model: 503}
    (app_env / "memo.txt").write_text("메모 내용", encoding="utf-8")
    planner.build_plan(session, app_env, get_app_settings(session))
    cfg = client.get("/api/v1/settings").json()
    assert cfg["ai_model"] == "backup-lite" and cfg["gemini_model"] != "backup-lite"
    assert cfg["ai_model_at"]


def test_deleted_files_leave_the_list(client, session, app_env):
    """탐색기에서 지운 파일은 '폴더 안 파일' 수와 찾기 목록에서 빠진다. 폴더가 안 보이면 아무것도 안 지운다."""
    (app_env / "학사").mkdir()
    (app_env / "학사" / "공지.txt").write_text("수강신청 공지", encoding="utf-8")
    (app_env / "학사" / "성적.txt").write_text("성적 확인", encoding="utf-8")
    (app_env / "메모.txt").write_text("흩어진 파일", encoding="utf-8")
    planner.reindex_existing(session, app_env, get_app_settings(session))
    assert client.get("/api/v1/stats").json()["organized_files"] == 2

    (app_env / "학사" / "성적.txt").unlink()
    assert planner.prune_missing(session, app_env) == 1
    assert client.get("/api/v1/stats").json()["organized_files"] == 1
    assert session.query(FileRecord).filter(FileRecord.path_rel == "학사/성적.txt").count() == 0

    assert planner.prune_missing(session, app_env / "없는폴더") == 0      # 연결이 끊긴 폴더는 건드리지 않음
    assert session.query(FileRecord).count() == 1


def test_prune_waits_while_files_are_moving(session, app_env):
    """감시 데몬은 없어진 파일을 바로 빼지 않고 잠깐 기다린다 (정리·되돌리기가 옮기는 도중 지우지 않게)."""
    (app_env / "학사").mkdir()
    (app_env / "학사" / "공지.txt").write_text("수강신청 공지", encoding="utf-8")
    planner.reindex_existing(session, app_env, get_app_settings(session))
    rec = session.query(FileRecord).one()
    pending: dict = {}
    (app_env / "학사" / "공지.txt").rename(app_env / "공지.txt")          # 되돌리기가 파일을 옮김 (목록은 아직)
    assert planner.prune_missing(session, app_env, 180, pending, now=0) == 0
    rec.path_rel = "공지.txt"; session.commit()                           # 되돌리기가 목록을 고침
    assert planner.prune_missing(session, app_env, 180, pending, now=500) == 0
    assert session.query(FileRecord).count() == 1 and pending == {}
    (app_env / "공지.txt").unlink()                                        # 정말 지움
    assert planner.prune_missing(session, app_env, 180, pending, now=600) == 0
    assert planner.prune_missing(session, app_env, 180, pending, now=800) == 1


def test_model_chain_returns_to_primary_after_sticky_time(app_env, monkeypatch):
    """예비 모델이 한 번 답했어도 일정 시간이 지나면 다시 기본 모델부터 시도한다 (한도가 풀렸을 수 있음)."""
    from app import analyzer
    monkeypatch.setattr(settings, "gemini_fallback_models", ["lite"])
    monkeypatch.setattr(analyzer, "_active_model", "lite")
    monkeypatch.setattr(analyzer, "_active_since", analyzer.time.monotonic())
    assert analyzer.model_chain()[0] == "lite"
    monkeypatch.setattr(analyzer, "_active_since", analyzer.time.monotonic() - settings.llm_sticky_seconds - 1)
    assert analyzer.model_chain()[0] == settings.gemini_model
