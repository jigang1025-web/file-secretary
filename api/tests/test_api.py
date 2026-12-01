from fastapi.testclient import TestClient

from app import planner
from app.db import FileRecord, get_app_settings


def test_health_without_key_and_auth_required(client):
    from app.main import app

    bare = TestClient(app)
    assert bare.get("/health").json()["status"] == "ok"
    assert bare.get("/api/v1/settings").status_code == 401
    assert bare.get("/api/v1/settings", headers={"X-API-Key": "wrong"}).status_code == 401


def test_settings_put_replaces(client):
    got = client.get("/api/v1/settings").json()
    assert "오픈소스프로그래밍" in got["courses"] and got["llm_mode"] == "mock"
    body = {"courses": ["캡스톤디자인", " "], "name_pattern": "title_date", "analyze_images": False,
            "extra_sensitive_keywords": ["성적증명서"]}
    first = client.put("/api/v1/settings", json=body).json()
    second = client.put("/api/v1/settings", json=body).json()
    assert first == second and first["courses"] == ["캡스톤디자인"] and first["name_pattern"] == "title_date"
    assert client.put("/api/v1/settings", json={**body, "name_pattern": "bad"}).status_code == 422


def test_full_flow(client, app_env):
    assert client.post("/api/v1/demo/reset").json()["copied"] == 26
    plan = client.post("/api/v1/plans", json={}).json()
    assert plan["status"] == "draft" and plan["total"] == 26
    items = {i["src_rel"]: i for i in plan["items"]}

    memo = items["새 텍스트 문서.txt"]
    r = client.patch(f"/api/v1/plans/{plan['id']}/items/{memo['id']}",
                     json={"new_name": "카페 와이파이", "dest_dir": "문서/메모/../메모"})
    assert r.status_code == 200
    assert r.json()["new_name"] == "카페 와이파이.txt" and r.json()["dest_dir"] == "문서/메모/메모"
    photo = items["IMG_4821.JPG"]
    client.patch(f"/api/v1/plans/{plan['id']}/items/{photo['id']}", json={"include": False})

    batch = client.post(f"/api/v1/plans/{plan['id']}/apply").json()
    assert batch["moved"] == 25
    assert (app_env / "문서" / "메모" / "메모" / "카페 와이파이.txt").exists()
    assert (app_env / "IMG_4821.JPG").exists()
    assert client.patch(f"/api/v1/plans/{plan['id']}/items/{memo['id']}", json={"include": False}).status_code == 409

    hits = client.get("/api/v1/search", params={"q": "기말 프로젝트 공지"}).json()["results"]
    top = hits[0]["file"]
    assert top["path_rel"].startswith("수업/오픈소스프로그래밍/")
    content = client.get(f"/api/v1/files/{top['id']}/content")
    assert content.status_code == 200 and content.content[:4] == b"%PDF"

    tree = client.get("/api/v1/tree").json()
    assert "수업" in [c["name"] for c in tree["children"]]
    stats = client.get("/api/v1/stats").json()
    assert stats["loose_files"] == 1 and stats["organized_files"] == 25

    undone = client.post(f"/api/v1/batches/{batch['id']}/undo").json()
    assert undone["undone_at"] and (app_env / "새 텍스트 문서.txt").exists()
    assert client.post(f"/api/v1/batches/{batch['id']}/undo").status_code == 409


def test_new_plan_cancels_old_draft(client, app_env):
    (app_env / "a.txt").write_text("메모", encoding="utf-8")
    first = client.post("/api/v1/plans").json()
    client.post("/api/v1/plans")
    assert client.get(f"/api/v1/plans/{first['id']}").json()["status"] == "cancelled"
    assert client.post(f"/api/v1/plans/{first['id']}/apply").status_code == 409


def test_download_blocks_path_traversal(client, session):
    rec = FileRecord(path_rel="../../etc/passwd", original_name="passwd")
    session.add(rec)
    session.commit()
    assert client.get(f"/api/v1/files/{rec.id}/content").status_code == 400


def test_demo_reset_protects_real_folder(client, app_env):
    (app_env / "내 소중한 파일.docx").write_text("진짜 파일", encoding="utf-8")
    assert client.post("/api/v1/demo/reset").status_code == 409
    assert (app_env / "내 소중한 파일.docx").exists()
    assert client.get("/api/v1/settings").json()["demo_reset_available"] is False


def test_open_file_with_signed_link(client, app_env):
    import time

    from app.main import app
    from app.security import file_link_signature

    client.post("/api/v1/demo/reset")
    client.post("/api/v1/plans", json={})
    rec = next(f for f in client.get("/api/v1/files").json() if f["path_rel"].endswith(".txt"))
    bare = TestClient(app)  # 브라우저처럼 X-API-Key 헤더 없이
    exp = int(time.time()) + 600
    ok = bare.get(f"/api/v1/files/{rec['id']}/open", params={"exp": exp, "sig": file_link_signature(rec["id"], exp)})
    assert ok.status_code == 200
    assert ok.headers["content-disposition"].startswith("inline")
    assert "charset=" in ok.headers["content-type"]
    charset = ok.headers["content-type"].split("charset=")[1]
    assert "STUDY" in ok.content.decode("cp949" if charset == "euc-kr" else charset)
    wrong = bare.get(f"/api/v1/files/{rec['id']}/open", params={"exp": exp, "sig": "0" * 64})
    assert wrong.status_code == 403
    other = bare.get(f"/api/v1/files/{rec['id'] + 1}/open", params={"exp": exp, "sig": file_link_signature(rec["id"], exp)})
    assert other.status_code == 403
    old = int(time.time()) - 10
    expired = bare.get(f"/api/v1/files/{rec['id']}/open", params={"exp": old, "sig": file_link_signature(rec["id"], old)})
    assert expired.status_code == 403


def test_settings_keep_good_names_roundtrip(client):
    got = client.get("/api/v1/settings").json()
    assert got["keep_good_names"] is True
    body = {k: got[k] for k in ("courses", "name_pattern", "analyze_images", "extra_sensitive_keywords")}
    off = client.put("/api/v1/settings", json={**body, "keep_good_names": False}).json()
    assert off["keep_good_names"] is False


def test_init_db_adds_missing_column(tmp_path, monkeypatch):
    from sqlalchemy import create_engine, inspect, text

    from app import db

    engine = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    with engine.begin() as conn:  # 예전 버전의 표 (keep_good_names 열 없음)
        conn.execute(text("CREATE TABLE app_settings (id INTEGER PRIMARY KEY, courses JSON, name_pattern VARCHAR(32), "
                          "analyze_images BOOLEAN, extra_sensitive_keywords JSON, updated_at DATETIME)"))
        conn.execute(text("INSERT INTO app_settings (id, courses, name_pattern, analyze_images, extra_sensitive_keywords) "
                          "VALUES (1, '[]', 'date_course_title', 1, '[]')"))
    monkeypatch.setattr(db, "engine", engine)
    db.init_db()
    assert "keep_good_names" in {c["name"] for c in inspect(engine).get_columns("app_settings")}
    with engine.connect() as conn:
        assert conn.execute(text("SELECT keep_good_names FROM app_settings WHERE id = 1")).scalar() in (1, True)


def test_init_db_upgrades_old_file_records(tmp_path, monkeypatch):
    """예전 DB: 경로 하나만으로 유일했던 색인 → '정리 폴더 + 경로'로 유일하게 바꾸고, 예전 기록엔 기본 폴더를 적는다."""
    from sqlalchemy import create_engine, inspect, text

    from app import db

    engine = create_engine(f"sqlite:///{tmp_path / 'old2.db'}")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE file_records (id INTEGER PRIMARY KEY, path_rel VARCHAR(1024), original_name VARCHAR(255), "
                          "title VARCHAR(200), category VARCHAR(32), course VARCHAR(100), date VARCHAR(10), summary TEXT, "
                          "keywords JSON, excerpt TEXT, sensitive BOOLEAN, sha256 VARCHAR(80), size BIGINT, ext VARCHAR(16), "
                          "updated_at DATETIME)"))
        conn.execute(text("CREATE UNIQUE INDEX ix_file_records_path_rel ON file_records (path_rel)"))
        conn.execute(text("INSERT INTO file_records (id, path_rel, title) VALUES (1, '수업/a.pdf', '예전 기록')"))
    monkeypatch.setattr(db, "engine", engine)
    db.init_db()
    idx = {i["name"]: i for i in inspect(engine).get_indexes("file_records")}
    assert not idx["ix_file_records_path_rel"]["unique"] and idx["ux_file_records_root_path"]["unique"]
    with engine.begin() as conn:
        root = conn.execute(text("SELECT root FROM file_records WHERE id = 1")).scalar()
        assert root == str(db.settings.target_dir.resolve())
        # 다른 폴더라면 같은 경로도 저장할 수 있다
        conn.execute(text("INSERT INTO file_records (id, root, path_rel, title) VALUES (2, '/other', '수업/a.pdf', '다른 폴더')"))


def test_reanalyze_forgets_cache_and_skips_lite(client, session, demo_target, fake_gemini, monkeypatch):
    """'기본 모델로 다시 분석': 흩어진 파일의 저장된 분석을 지우고, 정해진 시간 동안 분석에 Flash-Lite를 쓰지 않는다."""
    from app import analyzer
    from app.config import settings
    from app.db import AnalysisCache
    monkeypatch.setattr(settings, "llm_cache", True)
    monkeypatch.setattr(settings, "gemini_fallback_models", ["gemini-x-flash-lite"])
    files = planner.list_candidates(demo_target, 100)
    planner.prefetch(session, demo_target, get_app_settings(session), files)
    assert session.query(AnalysisCache).count() > 0
    r = client.post("/api/v1/reanalyze")
    assert r.status_code == 200 and r.json()["files"] > 0
    session.expire_all()
    left = [r.key for r in session.query(AnalysisCache).all()]
    assert left == [], left
    assert get_app_settings(session).reanalyze_at is not None
    analyzer.set_reanalyze_window(get_app_settings(session).reanalyze_at)
    assert all(not analyzer.is_lite(m) for m in analyzer.model_chain())
    analyzer.set_reanalyze_window(None)
    assert "gemini-x-flash-lite" in analyzer.model_chain()


def test_loose_count_skips_system_files(client, app_env):
    """'정리할 파일' 숫자는 감시 데몬과 같은 기준: Windows의 desktop.ini, 다운로드 중인 파일은 세지 않는다."""
    (app_env / "메모.txt").write_text("메모", encoding="utf-8")
    (app_env / "desktop.ini").write_text("[.ShellClassInfo]", encoding="utf-8")
    (app_env / "받는중.pdf.crdownload").write_bytes(b"x")
    assert client.get("/api/v1/stats").json()["loose_files"] == 1
