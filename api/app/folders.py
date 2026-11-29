"""정리 폴더 고르기: 연결한 내 사용자 폴더(BROWSE_ROOT) 안에서 폴더를 탐색·검색해 정리 폴더로 정한다.

docker compose가 내 사용자 폴더(예: C:/Users/내아이디)를 컨테이너의 /data/home에 연결하고,
설정 화면에서 고른 폴더를 app_settings.target_rel(상대 경로)에 저장한다.
- 숨김 폴더, AppData 같은 프로그램 폴더는 보여 주지도, 고르지도 못하게 막는다.
- 사용자 폴더 맨 위(전체)는 정리 폴더로 고를 수 없다 (그 안의 파일을 한꺼번에 옮기지 않도록).
- 고른 폴더가 사라졌으면 기본 폴더(TARGET_DIR, 보통 연습 폴더)로 돌아간다.
"""
from __future__ import annotations

import os
import time
from pathlib import Path, PurePosixPath

from .config import settings

# 보여 주지 않는 폴더 (소문자로 비교). 프로그램·시스템이 쓰는 폴더라 정리 대상이 아니다
BLOCKED = {"appdata", "application data", "local settings", "$recycle.bin", "node_modules", "__pycache__",
           "venv", ".venv", "site-packages", "intelgraphicsprofiles", "ntuser.dat", "cookies", "recent",
           "sendto", "templates", "start menu", "nethood", "printhood", "my documents"}
MAX_FILES_SHOWN = 999


class FolderError(ValueError):
    pass


def browse_root() -> Path | None:
    if not settings.browse_root:
        return None
    p = Path(settings.browse_root)
    return p.resolve() if p.is_dir() else None


def _allowed(name: str) -> bool:
    return bool(name) and not name.startswith((".", "$", "~")) and name.lower() not in BLOCKED


def _clean_rel(rel: str) -> str:
    parts = [x for x in PurePosixPath((rel or "").replace("\\", "/")).parts if x not in ("", ".", "/")]
    if any(x == ".." for x in parts):
        raise FolderError("상위 폴더(..)는 쓸 수 없습니다.")
    for x in parts:
        if not _allowed(x):
            raise FolderError(f"'{x}' 폴더는 고를 수 없습니다.")
    return "/".join(parts)


def resolve_rel(rel: str, allow_base: bool = False) -> Path:
    """사용자 폴더 안의 상대 경로 → 실제 경로 (검사 포함)."""
    base = browse_root()
    if base is None:
        raise FolderError("폴더 고르기가 꺼져 있습니다 (.env의 HOST_HOME_DIR 확인).")
    clean = _clean_rel(rel)
    if not clean and not allow_base:
        raise FolderError("사용자 폴더 전체는 정리 폴더로 고를 수 없습니다. 안쪽 폴더를 골라 주세요.")
    path = (base / clean).resolve() if clean else base
    if not path.is_relative_to(base):
        raise FolderError("연결한 사용자 폴더 밖은 고를 수 없습니다.")
    if not path.is_dir():
        raise FolderError("폴더가 없습니다.")
    return path


def current_root(session) -> Path:
    """지금 정리 폴더. 설정에서 고른 폴더가 있으면 그 폴더, 없거나 사라졌으면 기본 폴더."""
    from .db import get_app_settings

    rel = (get_app_settings(session).target_rel or "").strip()
    if rel and browse_root() is not None:
        try:
            return resolve_rel(rel)
        except FolderError:
            pass
    return settings.target_dir.resolve()


def root_key(session) -> str:
    return str(current_root(session))


def label(session) -> str:
    """화면에 보여 줄 정리 폴더 경로 (내 컴퓨터 기준)."""
    from .db import get_app_settings

    rel = (get_app_settings(session).target_rel or "").strip()
    root = current_root(session)
    base = browse_root()
    if rel and base is not None and root != settings.target_dir.resolve():
        prefix = settings.host_home_label or "내 사용자 폴더"
        return f"{prefix}/{rel}"
    return settings.host_target_label or str(root)


def _count_files(path: Path) -> int:
    n = 0
    try:
        with os.scandir(path) as it:
            for e in it:
                if e.is_file(follow_symlinks=False) and not e.name.startswith("."):
                    n += 1
                    if n >= MAX_FILES_SHOWN:
                        break
    except OSError:
        return 0
    return n


def _count_dirs(path: Path) -> int:
    """보여 줄 수 있는 하위 폴더 수 (숨김·프로그램 폴더 제외)."""
    return len(_subdirs(path))


def _subdirs(path: Path) -> list[os.DirEntry]:
    try:
        with os.scandir(path) as it:
            return sorted((e for e in it if e.is_dir(follow_symlinks=False) and _allowed(e.name)),
                          key=lambda e: e.name.lower())
    except OSError:
        return []


def list_dirs(rel: str = "") -> dict:
    """한 폴더 안의 하위 폴더 목록 (폴더 탐색 화면용)."""
    base = browse_root()
    path = resolve_rel(rel, allow_base=True)
    clean = "/".join(path.relative_to(base).parts)
    parent = "/".join(PurePosixPath(clean).parts[:-1]) if clean else None
    dirs = [{"name": e.name, "rel": f"{clean}/{e.name}" if clean else e.name,
             "files": _count_files(Path(e.path)), "folders": _count_dirs(Path(e.path))} for e in _subdirs(path)]
    return {"rel": clean, "parent": parent, "files": _count_files(path), "folders": len(dirs), "dirs": dirs}


def search_dirs(q: str, limit: int = 30, max_depth: int = 5, time_limit: float = 4.0) -> list[dict]:
    """폴더 이름에 검색어가 들어간 폴더 (얕은 곳부터, 시간·개수 제한)."""
    base = browse_root()
    needle = (q or "").strip().lower()
    if base is None or not needle:
        return []
    found: list[dict] = []
    started = time.monotonic()
    queue: list[tuple[Path, int]] = [(base, 0)]
    while queue and len(found) < limit and time.monotonic() - started < time_limit:
        path, depth = queue.pop(0)
        for e in _subdirs(path):
            child = Path(e.path)
            if needle in e.name.lower():
                rel = "/".join(child.relative_to(base).parts)
                found.append({"name": e.name, "rel": rel, "files": _count_files(child), "folders": _count_dirs(child)})
                if len(found) >= limit:
                    break
            if depth + 1 < max_depth:
                queue.append((child, depth + 1))
    return found
