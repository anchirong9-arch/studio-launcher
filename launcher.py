#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
통합 스튜디오 런처 (studio-launcher)
-----------------------------------
`tools/` 안의 네 로컬 서버를 한 번에 켜고, 통합 허브를 브라우저로 열어 줍니다.

    tts-studio      http://127.0.0.1:8765   대본 -> AI 음성(.mp3) + 자막(.srt)
    shorts-maker    http://127.0.0.1:8766   짤 + 음성 + 자막 -> 9:16 mp4
    coupas-hunter   http://127.0.0.1:8767   쿠팡 가성비 상품 + 4채널 링크
    video-cutter    http://127.0.0.1:8768   영상 최대 5개 구간 자르기 + 합치기
    허브(이 파일)    http://127.0.0.1:8770   네 서버 상태 확인 + 바로가기 + 서버별 재시작·로그 + 링크 사진 불러오기

동작 방식
  * 이미 켜져 있는 서버는 그대로 씁니다. (같은 서버를 두 번 켜지 않음)
  * 포트가 다른 프로그램에 잡혀 있으면 그 사실을 알려 줍니다.
  * 각 서버의 화면은 이 창(숨김)에서 돌아가고, 로그는 logs/<도구>.log 에 쌓입니다.
  * 실행할 때 GitHub 의 version.json 을 3초만 확인해 새 버전이 있으면 ZIP 을 받아
    이 폴더를 덮어쓰고 새 코드로 다시 시작합니다. (.venv·logs·키 파일은 그대로 둡니다)
  * 브라우저는 Edge/Chrome 의 --app 모드(주소창 없는 앱 창)로 열고, 없으면 기본 브라우저.
  * 이 창을 닫거나 Ctrl+C 를 누르면 같이 켠 서버도 정리합니다.

실행
  python launcher.py               서버 4개 + 허브를 켜고 앱 창을 엽니다
  python launcher.py --no-open     창은 열지 않습니다
  python launcher.py --stop        이 런처가 켠 서버와 허브를 끕니다
  python launcher.py --update      새 버전을 확인하고 지금 업데이트합니다
  python launcher.py --no-update   이번 실행에서는 업데이트를 확인하지 않습니다
  python launcher.py --version     버전만 출력합니다

Python 3.9 이상, 표준 라이브러리만 사용합니다. (도구별 패키지는 실행하기.bat 이 설치)
"""

from __future__ import annotations

import argparse
import base64
import json
import math
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
import zipfile
from concurrent.futures import ThreadPoolExecutor
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
TOOLS_DIR = BASE_DIR / "tools"
LOG_DIR = BASE_DIR / "logs"
PID_FILE = LOG_DIR / "launcher.json"
VERSION_FILE = BASE_DIR / "version.json"
LAUNCHER_LOG = LOG_DIR / "launcher.log"
UPDATE_RECORD = LOG_DIR / "update.json"

HUB_HOST = "127.0.0.1"
HUB_PORT = 8770
HEALTH_TIMEOUT = 1.2
START_WAIT = 25.0

# ── 앱 정보 · 업데이트 ──
APP_NAME = "백수톡 스튜디오"
REPO = "anchirong9-arch/studio-launcher"
DEFAULT_VERSION_URL = "https://anchirong9-arch.github.io/studio-launcher/version.json"
RAW_VERSION_URL = "https://raw.githubusercontent.com/%s/main/version.json" % REPO
DEFAULT_ZIP_URL = "https://github.com/%s/releases/latest/download/studio-launcher.zip" % REPO
UPDATE_TIMEOUT = 3.0        # 버전 확인 — 느리면 그냥 넘어갑니다
DOWNLOAD_TIMEOUT = 30.0     # ZIP 내려받기
UPDATE_CACHE_SECONDS = 600
USER_AGENT = "StudioLauncher"

# 업데이트할 때 절대 건드리지 않는 것들
PRESERVE_DIRS = {".venv", ".git", "logs", "updates", "__pycache__", "node_modules", "jobs", "output", "dev_test"}
PRESERVE_SUFFIXES = {".env", ".pyc", ".log"}
PRESERVE_NAMES = {"coupas-api-key.env", "launcher.json"}


def _load_version() -> str:
    """version.json 이 있으면 그 값을, 없으면 코드에 박힌 값을 씁니다."""
    try:
        data = json.loads(VERSION_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("version"):
            return str(data["version"])
    except Exception:  # noqa: BLE001
        pass
    return "1.2.0"


SERVER_VERSION = _load_version()

# 서버 4종 정의 — 포트와 브라우저 자동 열기 끄기 옵션은 각 도구 사양 그대로
TOOLS = [
    {
        "id": "tts-studio",
        "name": "TTS 스튜디오",
        "port": 8765,
        "args": ["--no-open"],
        "modules": ["edge_tts"],
        "hint": "edge-tts",
    },
    {
        "id": "shorts-maker",
        "name": "쇼츠 메이커",
        "port": 8766,
        "args": ["--no-open"],
        "modules": ["imageio_ffmpeg", "PIL"],
        "hint": "imageio-ffmpeg · Pillow",
    },
    {
        "id": "coupas-hunter",
        "name": "쿠파스 헌터",
        "port": 8767,
        "args": ["--no-browser"],
        "modules": [],
        "hint": "",
    },
    {
        "id": "video-cutter",
        "name": "영상 컷 편집기",
        "port": 8768,
        "args": ["--no-open"],
        "modules": ["imageio_ffmpeg"],
        "hint": "imageio-ffmpeg",
    },
]
TOOL_BY_ID = {t["id"]: t for t in TOOLS}

_STATE_LOCK = threading.Lock()
_STATE = {
    "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    "hub": {"port": HUB_PORT, "pid": os.getpid()},
    "tools": {},          # id -> {"pid": int|None, "owned": bool, "note": str, "error": str}
    "shutting_down": False,
    "notes": [],
}
_PROC: dict[str, subprocess.Popen] = {}
_STOP_EVENT = threading.Event()
_HUB_SERVER: ThreadingHTTPServer | None = None


# ───────────────────────────── 공용 도우미 ─────────────────────────────

def _append_log(line: str) -> None:
    """pythonw(콘솔 없음)에서도 남도록 파일에도 씁니다. 400KB 넘으면 한 번 비웁니다."""
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        if LAUNCHER_LOG.exists() and LAUNCHER_LOG.stat().st_size > 400_000:
            try:
                LAUNCHER_LOG.replace(LAUNCHER_LOG.with_suffix(".log.1"))
            except OSError:
                LAUNCHER_LOG.unlink(missing_ok=True)
        with LAUNCHER_LOG.open("a", encoding="utf-8") as fp:
            fp.write("%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), line))
    except Exception:  # noqa: BLE001
        pass


def log(msg: str) -> None:
    line = "[런처] " + str(msg)
    _append_log(line)
    if sys.stdout is not None:
        try:
            print(line, flush=True)
        except Exception:  # noqa: BLE001
            pass


def warn(msg: str) -> None:
    line = "[런처] ! " + str(msg)
    _append_log(line)
    if sys.stdout is not None:
        try:
            print(line, flush=True)
        except Exception:  # noqa: BLE001
            pass


def http_json(url: str, timeout: float = HEALTH_TIMEOUT) -> dict | None:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as res:
            if getattr(res, "status", 200) != 200:
                return None
            data = res.read().decode("utf-8", "replace")
        obj = json.loads(data)
        return obj if isinstance(obj, dict) else None
    except Exception:  # noqa: BLE001
        return None


def health(port: int, timeout: float = HEALTH_TIMEOUT) -> dict | None:
    return http_json("http://%s:%d/health" % (HUB_HOST, port), timeout)


def port_busy(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.4)
        return s.connect_ex((HUB_HOST, port)) == 0


def tail_log(tool_id: str, limit: int = 600) -> str:
    path = LOG_DIR / (tool_id + ".log")
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    text = text.strip()
    return text[-limit:] if text else ""


def which_python() -> str:
    return sys.executable or "python"


def modules_ok(tool: dict) -> bool:
    """이 파이썬(가상환경)에 도구 패키지가 들어 있는지."""
    if not tool["modules"]:
        return True
    code = "import " + ", ".join(tool["modules"])
    try:
        return subprocess.run([which_python(), "-c", code],
                              capture_output=True, timeout=30).returncode == 0
    except Exception:  # noqa: BLE001
        return False


def kill_pid(pid: int | None) -> None:
    if not pid:
        return
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                           capture_output=True, timeout=15)
        except Exception:  # noqa: BLE001
            pass
        return
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        pass


def pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    if os.name == "nt":
        try:
            out = subprocess.run(["tasklist", "/FI", "PID eq %d" % pid],
                                 capture_output=True, timeout=10).stdout
            return str(pid).encode() in out
        except Exception:  # noqa: BLE001
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def write_pid_file() -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    with _STATE_LOCK:
        snapshot = {
            "hub": {"pid": os.getpid(), "port": HUB_PORT},
            "started_at": _STATE["started_at"],
            "tools": {
                tid: {"pid": info.get("pid"), "port": TOOL_BY_ID[tid]["port"],
                      "owned": bool(info.get("owned"))}
                for tid, info in _STATE["tools"].items()
            },
        }
    try:
        PID_FILE.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


def read_pid_file() -> dict:
    try:
        return json.loads(PID_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def set_tool_state(tool_id: str, **kw) -> None:
    with _STATE_LOCK:
        info = _STATE["tools"].setdefault(tool_id, {"pid": None, "owned": False, "note": "", "error": ""})
        info.update(kw)


# ───────────────────────────── 자동 업데이트 ─────────────────────────────

_UPDATE_LOCK = threading.Lock()
_UPDATE = {
    "latest": None,        # GitHub version.json 내용
    "checked_at": None,    # 마지막 확인 시각(epoch)
    "error": "",
    "applied": None,       # 이번 실행에서 적용한 버전
}


def _parse_version(text) -> tuple:
    """'v1.0.10' → (1, 0, 10) 처럼 숫자만 비교합니다."""
    nums = [int(n) for n in re.findall(r"\d+", str(text or ""))][:4]
    while len(nums) < 3:
        nums.append(0)
    return tuple(nums)


def _version_urls() -> list[str]:
    """버전 확인 주소 — version.json 의 version_url → 페이지 → raw 순서."""
    urls: list[str] = []
    try:
        local = json.loads(VERSION_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        local = {}
    for candidate in (local.get("version_url"), DEFAULT_VERSION_URL, RAW_VERSION_URL):
        if candidate and str(candidate) not in urls:
            urls.append(str(candidate))
    return urls


def fetch_remote_version(timeout: float = UPDATE_TIMEOUT) -> dict | None:
    """GitHub 의 version.json 을 짧게 확인합니다. 실패(오프라인·타임아웃)하면 None."""
    deadline = time.time() + max(1.0, timeout)
    for url in _version_urls():
        remaining = deadline - time.time()
        if remaining <= 0.3:
            break
        sep = "&" if "?" in url else "?"
        req_url = "%s%st=%d" % (url, sep, int(time.time() * 1000))
        try:
            req = urllib.request.Request(req_url, headers={
                "Cache-Control": "no-cache",
                "User-Agent": "%s/%s" % (USER_AGENT, SERVER_VERSION),
            })
            with urllib.request.urlopen(req, timeout=remaining) as res:
                data = json.loads(res.read().decode("utf-8", "replace"))
            if isinstance(data, dict) and data.get("version"):
                return data
        except Exception:  # noqa: BLE001
            continue
    return None


def update_status() -> dict:
    """허브에 보여 줄 현재/최신 버전 정보."""
    with _UPDATE_LOCK:
        latest = _UPDATE["latest"] or {}
        checked_at = _UPDATE["checked_at"]
        error = _UPDATE["error"] or ""
        applied = _UPDATE["applied"]
    latest_version = str(latest.get("version") or "")
    return {
        "version": SERVER_VERSION,
        "latest": latest_version,
        "updateAvailable": bool(latest_version) and _parse_version(latest_version) > _parse_version(SERVER_VERSION),
        "checked": checked_at is not None,
        "checkedAt": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(checked_at)) if checked_at else "",
        "notes": latest.get("notes") or [],
        "zip": latest.get("zip") or DEFAULT_ZIP_URL,
        "error": error,
        "applied": applied,
    }


def _skip_in_update(rel: Path) -> bool:
    """업데이트로 덮어쓰면 안 되는 파일인가?"""
    if any(part in PRESERVE_DIRS for part in rel.parts[:-1]):
        return True
    if rel.name in PRESERVE_NAMES or rel.suffix.lower() in PRESERVE_SUFFIXES:
        return True
    if rel.name.endswith(".env"):
        return True
    return False


def _extract_zip(zip_path: Path, dest: Path) -> None:
    """경로 탈출(../) 을 막으면서 풉니다."""
    with zipfile.ZipFile(zip_path) as zf:
        for info in zf.infolist():
            name = info.filename.replace("\\", "/")
            if not name or name.endswith("/"):
                continue
            parts = Path(name).parts
            if name.startswith("/") or ".." in parts or re.match(r"^[A-Za-z]:", name):
                raise ValueError("압축 파일에 이상한 경로가 있어요: %s" % name)
            target = dest.joinpath(*parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as src, target.open("wb") as out:
                shutil.copyfileobj(src, out, 1 << 20)


def _zip_candidates(remote: dict) -> list[str]:
    """업데이트 ZIP 주소 — version.json 의 zip → zip_fallback → 기본 릴리스."""
    urls: list[str] = []
    for candidate in (remote.get("zip"), remote.get("zip_fallback"), DEFAULT_ZIP_URL):
        if candidate and str(candidate) not in urls:
            urls.append(str(candidate))
    return urls


def _stage_zip(url: str, tmpdir: Path, target_version: str) -> Path:
    """ZIP 하나를 받아 풀고 검증합니다. 이상하면 예외."""
    zip_path = tmpdir / "update.zip"
    log("v%s 내려받는 중... (%s)" % (target_version, url.split("//")[-1][:60]))
    req = urllib.request.Request(url, headers={
        "User-Agent": "%s/%s" % (USER_AGENT, SERVER_VERSION),
        "Accept": "application/zip, application/octet-stream",
    })
    with urllib.request.urlopen(req, timeout=DOWNLOAD_TIMEOUT) as res, zip_path.open("wb") as out:
        shutil.copyfileobj(res, out, 1 << 20)

    stage = tmpdir / ("x%d" % int(time.time() * 1000))
    _extract_zip(zip_path, stage)

    root = stage
    if not (root / "launcher.py").is_file():          # ZIP 안에 폴더 하나만 있는 경우
        dirs = [p for p in stage.iterdir() if p.is_dir()]
        if len(dirs) == 1:
            root = dirs[0]
    if not (root / "launcher.py").is_file() or not (root / "version.json").is_file():
        raise ValueError("받은 ZIP 이 런처 파일이 아니에요.")

    packed = json.loads((root / "version.json").read_text(encoding="utf-8"))
    if _parse_version(packed.get("version")) < _parse_version(target_version):
        raise ValueError("ZIP 안의 버전(%s)이 안내된 버전(%s)보다 낮아요." % (packed.get("version"), target_version))
    return root


def apply_update(remote: dict | None = None, reason: str = "startup") -> dict:
    """최신 ZIP 을 받아 이 폴더를 덮어씁니다. .venv·logs·키·작업물은 보존."""
    remote = remote or fetch_remote_version()
    if not remote:
        with _UPDATE_LOCK:
            _UPDATE["error"] = "최신 버전 정보를 받지 못했어요."
            _UPDATE["checked_at"] = time.time()
        return {"ok": False, "error": "최신 버전 정보를 받지 못했어요. (오프라인일 수 있어요)"}

    target_version = str(remote.get("version") or "")
    with _UPDATE_LOCK:
        _UPDATE["latest"] = remote
        _UPDATE["checked_at"] = time.time()
        _UPDATE["error"] = ""

    if _parse_version(target_version) <= _parse_version(SERVER_VERSION):
        return {"ok": True, "uptodate": True, "version": SERVER_VERSION}

    tmpdir = Path(tempfile.mkdtemp(prefix="studio-launcher-update-"))
    try:
        root = None
        errors: list[str] = []
        for url in _zip_candidates(remote):
            try:
                root = _stage_zip(url, tmpdir, target_version)
                break
            except Exception as exc:  # noqa: BLE001
                errors.append("%s: %s" % (url.rsplit("/", 1)[-1], exc))
                log("이 주소로는 받지 못했습니다 — %s" % exc)
        if root is None:
            raise ValueError("업데이트 파일을 받지 못했어요. " + " / ".join(errors[:2]))

        backup = LOG_DIR / "backup"
        backup.mkdir(parents=True, exist_ok=True)
        copied = 0
        for path in root.rglob("*"):
            if not path.is_file():
                continue
            rel = path.relative_to(root)
            if _skip_in_update(rel):
                continue
            dest = BASE_DIR.joinpath(*rel.parts)
            if len(rel.parts) == 1 and dest.is_file():      # 최상위 파일은 백업해 둠
                try:
                    shutil.copy2(dest, backup / rel.name)
                except OSError:
                    pass
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, dest)
            copied += 1

        with _UPDATE_LOCK:
            _UPDATE["applied"] = target_version
        try:
            UPDATE_RECORD.write_text(json.dumps({
                "version": target_version,
                "previous": SERVER_VERSION,
                "applied_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "reason": reason,
                "files": copied,
            }, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass
        log("업데이트 완료: v%s → v%s (%d개 파일)" % (SERVER_VERSION, target_version, copied))
        return {"ok": True, "version": target_version, "previous": SERVER_VERSION, "files": copied}
    except Exception as exc:  # noqa: BLE001
        with _UPDATE_LOCK:
            _UPDATE["error"] = str(exc)
        log("업데이트를 건너뛰었습니다: %s" % exc)
        return {"ok": False, "error": str(exc)}
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def auto_update_at_start() -> None:
    """실행 직전에 한 번만. 실패하면 조용히 현재 버전으로 진행합니다."""
    if os.environ.get("STUDIO_LAUNCHER_UPDATED") == "1":
        return
    remote = fetch_remote_version()
    with _UPDATE_LOCK:
        _UPDATE["checked_at"] = time.time()
        if remote:
            _UPDATE["latest"] = remote
            _UPDATE["error"] = ""
        else:
            _UPDATE["error"] = "버전 확인 실패 (오프라인?)"
    if not remote:
        log("새 버전 확인을 건너뜁니다. v%s 로 실행합니다." % SERVER_VERSION)
        return
    if _parse_version(remote["version"]) <= _parse_version(SERVER_VERSION):
        log("최신 버전입니다. (v%s)" % SERVER_VERSION)
        return

    result = apply_update(remote, "startup")
    if not result.get("ok"):
        log("지금은 v%s 로 계속 실행합니다." % SERVER_VERSION)
        return

    os.environ["STUDIO_LAUNCHER_UPDATED"] = "1"
    log("새 버전 v%s 로 다시 시작합니다..." % result.get("version"))
    try:
        os.execv(sys.executable, [sys.executable, str(BASE_DIR / "launcher.py")] + sys.argv[1:])
    except Exception as exc:  # noqa: BLE001
        log("다시 시작하지 못했습니다(%s). 이번에는 v%s 로 실행하고, 다음 실행부터 새 버전입니다."
            % (exc, SERVER_VERSION))


# ───────────────── 인스타 · 쓰레드 게시물 사진 불러오기 (photo-editor 연동) ─────────────────
#
# 웹(HTTPS)에 있는 사진 편집기(photo-editor)는 인스타그램·쓰레드 페이지를 직접 열 수 없습니다.
# (CORS 로 막히고, 로그인도 필요합니다) 그래서 집 PC의 이 런처가 대신 링크를 열어
# 원본 사진을 받아 data URL 로 넘겨 줍니다.
#
#   GET  /api/health          -> 200 {"ok": true}
#   POST /api/extract-media   {"url": "<게시물 링크>"}
#        -> {"images": [{"dataUrl": "data:image/jpeg;base64,...", "name": "인스타 1"}]}
#
# 인스타그램 · 쓰레드 · X(트위터) 게시물 링크를 받습니다. X 는 로그인 없이 페이지에서 사진 주소를
# 주지 않아서, 공개 미러 API(fxtwitter → vxtwitter) 를 먼저 쓰고 안 되면 X 임베드 JSON 을 씁니다.

MEDIA_PAGE_TIMEOUT = 7.0        # 게시물 페이지 한 장
MEDIA_IMAGE_TIMEOUT = 10.0      # 사진 한 장
MEDIA_DEADLINE = 10.0           # 사진 묶음 전체 (사진 편집기가 12초에 끊습니다)
MEDIA_WORKERS = 6               # 사진은 여러 장을 동시에 받습니다
MEDIA_MAX_IMAGES = 30           # 한 게시물에서 넘기는 사진 상한
MEDIA_MAX_IMAGE_BYTES = 6 << 20   # 사진 한 장 상한
MEDIA_MAX_TOTAL_BYTES = 24 << 20  # 한 번에 넘기는 원본 합계 상한
MEDIA_FETCH_ALL_TIMEOUT = 25.0    # 위 상한이 있어도 이 시간을 넘기지 않습니다

# 인스타그램·쓰레드는 그냥 열면 앱 껍데기만 주고, 크롤러로 열면 내용이 든 HTML 을 줍니다.
MEDIA_UA = "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)"
# X(트위터) 게시물 사진 — 공개 미러 API → vx → X 임베드(syndication) JSON 순서로 시도합니다.
X_API_TIMEOUT = 8.0
X_FX_API = "https://api.fxtwitter.com/status/%s"
X_VX_API = "https://api.vxtwitter.com/status/%s"
X_SYNDICATION = "https://cdn.syndication.twimg.com/tweet-result?id=%s&lang=%s&token=%s"

MEDIA_UA_FALLBACKS = (
    "facebookexternalhit/1.1 (+http://www.facebook.com/externalhit_uatext.php)",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
)

_JSON_SCRIPT_RE = re.compile(r'<script type="application/json"[^>]*>(.*?)</script>', re.S)
_OG_IMAGE_RE = re.compile(r'<meta[^>]+property="og:image"[^>]+content="([^"]+)"', re.I)
_EMBED_IMAGE_RE = re.compile(r'<img[^>]+class="EmbeddedMediaImage"[^>]+src="([^"]+)"', re.I)
_IMG_SRC_RE = re.compile(r'<img[^>]+src="(https://[^"]+?\.(?:jpg|jpeg|png|webp))[^"]*"', re.I)


def _sns_parse_url(url: str) -> dict:
    """인스타그램·쓰레드·X 게시물 링크 → 플랫폼 · 게시물 코드 · 정규 주소."""
    raw = str(url or "").strip()
    if not raw:
        return {"ok": False, "error": "게시물 링크를 넣어 주세요."}
    if not re.match(r"^https?://", raw, re.I):
        return {"ok": False, "error": "http 로 시작하는 링크를 넣어 주세요."}
    try:
        parts = urllib.parse.urlsplit(raw)
        host = (parts.hostname or "").lower()
    except Exception:  # noqa: BLE001
        return {"ok": False, "error": "링크를 읽지 못했어요."}
    path = urllib.parse.unquote(parts.path or "/")

    if host.endswith("instagram.com"):
        m = re.search(r"/(p|reels|reel|tv)/([A-Za-z0-9_-]{5,})", path)
        if not m:
            return {"ok": False, "error": "인스타그램 게시물 링크가 아니에요. (/p/… · /reel/…)"}
        kind = "reel" if m.group(1).startswith("reel") else m.group(1)
        code = m.group(2)
        return {"ok": True, "platform": "instagram", "code": code,
                "url": "https://www.instagram.com/%s/%s/" % (kind, code)}

    if host.endswith("threads.net") or host.endswith("threads.com"):
        m = re.search(r"/@[^/]+/post/([A-Za-z0-9_-]{5,})", path)
        if m:
            code = m.group(1)
            return {"ok": True, "platform": "threads", "code": code,
                    "url": "https://www.threads.com/@%s/post/%s" % (m.group(0).split("/")[1][1:], code)}
        m = re.search(r"/t/([A-Za-z0-9_-]{5,})", path)
        if m:
            code = m.group(1)
            return {"ok": True, "platform": "threads", "code": code,
                    "url": "https://www.threads.com/t/%s" % code}
        m = re.search(r"/share/([A-Za-z0-9_-]{5,})", path)
        if m:
            # 짧은 공유 링크는 302 로 게시물 주소를 알려 줍니다.
            return {"ok": True, "platform": "threads", "code": "", "share": raw, "url": raw}
        return {"ok": False, "error": "쓰레드 게시물 링크가 아니에요. (/@아이디/post/…)"}

    if host in ("x.com", "www.x.com", "mobile.x.com", "twitter.com", "www.twitter.com",
                "mobile.twitter.com", "m.twitter.com"):
        m = re.search(r"/status(?:es)?/(\d{5,})", path)
        if not m:
            return {"ok": False, "error": "X 게시물 링크가 아니에요. (/아이디/status/숫자)"}
        code = m.group(1)
        return {"ok": True, "platform": "x", "code": code,
                "url": "https://x.com/i/status/%s" % code}

    if host in ("t.co", "www.t.co"):
        # 짧은 공유 링크는 열어 보면 게시물 주소로 넘어갑니다.
        if re.search(r"/[A-Za-z0-9_-]{3,}", path):
            return {"ok": True, "platform": "x", "code": "", "share": raw, "url": raw}
        return {"ok": False, "error": "짧은 링크를 읽지 못했어요."}

    return {"ok": False, "error": "인스타그램·쓰레드·X 게시물 링크만 지원합니다."}


def _media_get(url: str, timeout: float, ua: str = MEDIA_UA, referer: str = ""):
    headers = {
        "User-Agent": ua,
        "Accept": "text/html,application/xhtml+xml,image/avif,image/webp,image/*,*/*;q=0.8",
        "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.8",
        "Cache-Control": "no-cache",
    }
    if referer:
        headers["Referer"] = referer
    req = urllib.request.Request(url, headers=headers)
    return urllib.request.urlopen(req, timeout=timeout)


def _media_html(url: str) -> tuple:
    """게시물 페이지를 엽니다. 크롤러 UA → 대체 UA 순서로 시도합니다. (최종 주소, HTML)"""
    last = None
    for ua in (MEDIA_UA,) + MEDIA_UA_FALLBACKS:
        try:
            with _media_get(url, MEDIA_PAGE_TIMEOUT, ua) as res:
                html = res.read().decode("utf-8", "replace")
                final = res.geturl() or url
            if html and len(html) > 2000:
                return final, html
            last = "빈 응답"
        except Exception as exc:  # noqa: BLE001
            last = exc
    raise RuntimeError(last or "응답 없음")


def _json_blocks(html: str) -> list:
    """페이지 안의 <script type="application/json"> 블록을 모두 꺼냅니다."""
    blocks = []
    for m in _JSON_SCRIPT_RE.finditer(html):
        text = m.group(1).strip()
        if not text.startswith("{"):
            continue
        try:
            blocks.append(json.loads(text))
        except Exception:  # noqa: BLE001
            continue
    return blocks


def _walk_dicts(obj, keys, depth: int = 0):
    """keys 중 하나를 가진 dict 를 깊이 순서대로 찾습니다."""
    if depth > 14:
        return
    if isinstance(obj, dict):
        if any(k in obj for k in keys):
            yield obj
        for value in obj.values():
            yield from _walk_dicts(value, keys, depth + 1)
    elif isinstance(obj, list):
        for value in obj[:80]:
            yield from _walk_dicts(value, keys, depth + 1)


def _upgrade_image_url(url: str) -> str:
    """잘린 미리보기 주소를 원본 크기 주소로 바꿉니다. (stp=c…_s640x640 → 원본)"""
    if not url:
        return url
    url = url.replace("\\/", "/").replace("&amp;", "&")
    if "stp=" in url and re.search(r"stp=[^&]*(?:_s\d+x\d+|c\d+\.\d+\.\d+\.\d+a)", url):
        url = re.sub(r"stp=[^&]*", "stp=dst-jpg_e35_tt6", url, count=1)
    return url


def _best_image(media: dict) -> tuple:
    """미디어 하나에서 가장 큰 사진 주소와 크기. (url, width, height)"""
    versions = media.get("image_versions2") or {}
    cands = [c for c in (versions.get("candidates") or []) if isinstance(c, dict) and c.get("url")]
    if cands and any(c.get("width") for c in cands):
        best = max(cands, key=lambda c: c.get("width") or 0)
    elif cands:
        best = cands[0]          # 인스타그램은 큰 것부터 들어 있습니다
    else:
        lone = media.get("display_uri") or media.get("display_url") or media.get("thumbnail_src")
        if not lone:
            return "", 0, 0
        return (_upgrade_image_url(lone),
                int(media.get("original_width") or 0), int(media.get("original_height") or 0))
    width = int(best.get("width") or media.get("original_width") or 0)
    height = int(best.get("height") or media.get("original_height") or 0)
    return _upgrade_image_url(best["url"]), width, height


def _media_items(media: dict) -> list:
    """게시물 미디어 객체 → 사진 목록. 캐러셀이면 전체 장수."""
    if not isinstance(media, dict) or not media:
        return []
    children = media.get("carousel_media")
    group = [c for c in children if isinstance(c, dict)] if isinstance(children, list) and children else [media]
    items = []
    for child in group:
        url, width, height = _best_image(child)
        if not url:
            continue
        items.append({
            "url": url,
            "width": width,
            "height": height,
            "video": child.get("media_type") == 2 or bool(child.get("video_versions")),
        })
    return items


def _pick_media_object(blocks: list, code: str):
    """페이지 JSON 에서 이 게시물의 미디어 객체를 고릅니다. (다른 게시물 사진을 섞지 않도록)"""
    loose = None                     # 코드를 모를 때(짧은 공유 링크) 쓰는 후보
    for block in blocks:
        for obj in _walk_dicts(block, ("xig_polaris_media",)):
            media = obj.get("xig_polaris_media")
            if isinstance(media, dict):
                media = media.get("if_not_gated_logged_out") or media
            if not isinstance(media, dict):
                continue
            if not (media.get("image_versions2") or media.get("carousel_media")):
                continue
            media_code = str(media.get("code") or "")
            if code and media_code == code:
                return media
            if not code:
                loose = loose or media
    if loose and not code:
        return loose
    for block in blocks:
        for obj in _walk_dicts(block, ("image_versions2", "carousel_media")):
            if not (obj.get("image_versions2") or obj.get("carousel_media")):
                continue
            obj_code = str(obj.get("code") or "")
            if code and obj_code == code:
                return obj
            if not code and obj_code:
                loose = loose or obj
    return loose if not code else None


def _profile_pic_urls(blocks: list) -> set:
    """페이지 안의 프로필 사진 주소 — 글만 있는 게시물에서 이걸 사진으로 착각하지 않도록."""
    found = set()
    for block in blocks:
        for obj in _walk_dicts(block, ("profile_pic_url", "profile_pic_url_hd")):
            for key in ("profile_pic_url", "profile_pic_url_hd"):
                value = obj.get(key)
                if isinstance(value, str) and value.startswith("http"):
                    found.add(_upgrade_image_url(value))
                    found.add(value.replace("\\/", "/"))
    return found


def _fallback_items(html: str) -> list:
    """페이지 JSON 을 못 읽었을 때 — 임베드 이미지 · og:image 한 장이라도."""
    found = []
    for pattern in (_EMBED_IMAGE_RE, _OG_IMAGE_RE):
        for match in pattern.finditer(html):
            url = _upgrade_image_url(match.group(1))
            if url and url not in found:
                found.append(url)
        if found:
            break
    if not found:
        for match in _IMG_SRC_RE.finditer(html):
            url = _upgrade_image_url(match.group(1))
            if "scontent" in url and "s150x150" not in url and url not in found:
                found.append(url)
    return [{"url": u, "width": 0, "height": 0, "video": False} for u in found]


def _is_profile_pic(url: str) -> bool:
    """주소가 프로필 사진(og:image 로만 보이는)인가?"""
    if not url:
        return False
    try:
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        for key in ("efg", "stp"):
            for value in query.get(key) or []:
                if "profile_pic" in urllib.parse.unquote(value):
                    return True
                try:
                    pad = value + "=" * (-len(value) % 4)
                    if "profile_pic" in base64.b64decode(pad).decode("utf-8", "replace"):
                        return True
                except Exception:  # noqa: BLE001
                    pass
    except Exception:  # noqa: BLE001
        pass
    return "profile_pic" in url


def _sniff_mime(data: bytes) -> str:
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    return "image/jpeg"


def _download_images(items: list, referer: str) -> list:
    """사진들을 동시에 받아 옵니다. 순서는 그대로 유지합니다."""
    deadline = time.time() + min(MEDIA_DEADLINE, MEDIA_FETCH_ALL_TIMEOUT)

    def fetch(pair):
        index, item = pair
        left = deadline - time.time()
        if left <= 0.5:
            return index, b""
        try:
            timeout = max(1.0, min(MEDIA_IMAGE_TIMEOUT, left))
            with _media_get(item["url"], timeout, MEDIA_UA, referer) as res:
                data = res.read(MEDIA_MAX_IMAGE_BYTES + 1)
            if not data or len(data) > MEDIA_MAX_IMAGE_BYTES:
                return index, b""
            if len(data) < 512:          # 오류 페이지·빈 파일
                return index, b""
            return index, data
        except Exception:  # noqa: BLE001
            return index, b""

    pairs = list(enumerate(items))[:MEDIA_MAX_IMAGES]
    if not pairs:
        return []
    with ThreadPoolExecutor(max_workers=MEDIA_WORKERS) as pool:
        results = list(pool.map(fetch, pairs))

    out = []
    total = 0
    for index, data in sorted(results, key=lambda r: r[0]):
        if not data:
            continue
        if total + len(data) > MEDIA_MAX_TOTAL_BYTES:
            break
        total += len(data)
        out.append((index, data))
    return out


def extract_media(raw_url) -> dict:
    """게시물 링크 → 원본 사진 전체를 data URL 로. (허브 /api/extract-media)"""
    target = _sns_parse_url(raw_url)
    if not target.get("ok"):
        return {"ok": False, "invalid": True, "error": target.get("error"), "images": []}

    platform = target["platform"]
    code = target.get("code") or ""

    if platform == "x":
        return _extract_x_media(code, target.get("share") or "")

    try:
        final_url, html = _media_html(target["url"])
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": "게시물 페이지를 열지 못했어요. (%s)" % exc, "images": []}

    if not code:
        found = re.search(r"/(?:post|p|reel|t)/([A-Za-z0-9_-]{5,})", final_url or "")
        code = found.group(1) if found else ""

    blocks = _json_blocks(html)
    media = _pick_media_object(blocks, code)
    items = _media_items(media) if media else []
    if not items and not media:
        # 페이지 JSON 을 못 읽었을 때만 og:image 로 한 장이라도 (프로필 사진은 제외)
        profile_pics = _profile_pic_urls(blocks)
        items = [it for it in _fallback_items(html)
                 if it["url"] not in profile_pics and not _is_profile_pic(it["url"])]

    photos = [it for it in items if not it.get("video")]
    skipped_video = len(items) - len(photos)
    if not photos:                       # 사진이 없으면 영상 썸네일이라도
        photos = items
        skipped_video = 0

    if not photos:
        reason = ("이 게시물에는 사진이 없어요. (글만 있거나 영상만 있는 게시물)")
        if not media:
            reason = "이 링크에서 사진을 찾지 못했어요. 다른 게시물 링크로 시도해 보세요."
        return {"ok": False, "error": reason, "platform": platform, "code": code, "images": []}

    label = "인스타" if platform == "instagram" else "쓰레드"
    referer = target["url"]
    downloaded = _download_images(photos, referer)
    images = []
    for index, data in downloaded:
        item = photos[index]
        images.append({
            "dataUrl": "data:%s;base64,%s" % (_sniff_mime(data), base64.b64encode(data).decode("ascii")),
            "name": "%s %d" % (label, index + 1),
            "width": item.get("width") or 0,
            "height": item.get("height") or 0,
        })
    if not images:
        return {"ok": False, "error": "사진 주소는 찾았지만 내려받지 못했어요. 잠시 뒤 다시 시도해 주세요.",
                "platform": platform, "code": code, "images": []}

    result = {
        "ok": True,
        "platform": platform,
        "code": code,
        "count": len(images),
        "images": images,
    }
    if len(photos) > len(images):
        result["note"] = "사진 %d장 중 %d장만 옮겼어요." % (len(photos), len(images))
    elif skipped_video:
        result["note"] = "영상 %d개는 빼고 사진만 옮겼어요." % skipped_video
    log("링크 사진 불러오기: %s %s → %d장" % (platform, code, len(images)))
    return result


# ───────────────── X(트위터) 게시물 사진 불러오기 ─────────────────
#
# X 는 게시물 페이지를 그냥 열면 사진 주소를 주지 않습니다(로그인·자바스크립트). 그래서
# 공개 미러 API(fxtwitter → vxtwitter)를 먼저 쓰고, 둘 다 안 되면 X 공개 임베드 JSON
# (cdn.syndication.twimg.com)을 씁니다. 셋 다 실패하면 이유를 그대로 알려 줍니다.

def _json_get(url: str, timeout: float, ua: str = MEDIA_UA) -> dict | None:
    """JSON 하나를 짧게 받아 옵니다. 실패하면 None."""
    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": ua,
            "Accept": "application/json, text/plain, */*",
            "Cache-Control": "no-cache",
        })
        with urllib.request.urlopen(req, timeout=timeout) as res:
            data = json.loads(res.read().decode("utf-8", "replace"))
        return data if isinstance(data, dict) else None
    except Exception:  # noqa: BLE001
        return None


def _x_syndication_token(tweet_id: str) -> str:
    """X 임베드 JSON 이 요구하는 token — (id/1e15*π) 를 36진수로 바꾸고 0 과 . 을 지웁니다."""
    try:
        num = int(tweet_id) / 1e15 * math.pi
    except Exception:  # noqa: BLE001
        return "0"
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    whole = int(num)
    frac = num - whole
    if whole:
        chars = []
        left = whole
        while left:
            chars.append(digits[left % 36])
            left //= 36
        head = "".join(reversed(chars))
    else:
        head = "0"
    tail = ""
    for _ in range(14):
        frac *= 36
        step = int(frac)
        step = min(max(step, 0), 35)
        tail += digits[step]
        frac -= step
    return re.sub(r"0+|\.", "", head + "." + tail)


def _x_original_url(url: str) -> str:
    """pbs.twimg.com 사진 주소를 원본(?name=orig)으로 바꿉니다."""
    url = (url or "").replace("\\/", "/")
    if not url or "pbs.twimg.com" not in url:
        return url
    if re.search(r"[?&]name=", url):
        return re.sub(r"([?&])name=[^&]*", r"\1name=orig", url, count=1)
    return url + ("&name=orig" if "?" in url else "?name=orig")


def _x_items(media) -> list:
    """fxtwitter/vxtwitter 의 media → 사진 목록. 영상·GIF 는 빼고 썸네일도 섞지 않습니다."""
    if not isinstance(media, dict):
        return []
    items = []
    photos = media.get("photos")
    if not isinstance(photos, list):
        photos = []
    for photo in photos:
        if not isinstance(photo, dict):
            continue
        url = _x_original_url(photo.get("url") or "")
        if not url:
            continue
        items.append({"url": url, "width": int(photo.get("width") or 0),
                      "height": int(photo.get("height") or 0), "video": False})
    return items


def _x_items_from_embed(data: dict) -> list:
    """X 임베드 JSON 의 mediaDetails → 사진 목록."""
    items = []
    for media in data.get("mediaDetails") or []:
        if not isinstance(media, dict) or media.get("type") != "photo":
            continue
        url = _x_original_url(media.get("media_url_https") or "")
        if not url:
            continue
        large = ((media.get("sizes") or {}).get("large") or {})
        items.append({"url": url, "width": int(large.get("w") or 0),
                      "height": int(large.get("h") or 0), "video": False})
    return items


def _x_lookup(code: str) -> tuple:
    """X 게시물 번호 → (사진 목록, 안내문). 못 찾으면 빈 목록과 이유."""
    saw_tweet = False
    saw_video = False

    data = _json_get(X_FX_API % code, X_API_TIMEOUT)
    tweet = (data or {}).get("tweet") or {}
    if tweet:
        saw_tweet = True
        media = tweet.get("media") or {}
        items = _x_items(media)
        if items:
            return items, ""
        if (media.get("videos") or media.get("gifs")):
            saw_video = True
        quoted = (tweet.get("quote") or {})
        quoted_items = _x_items(quoted.get("media") or {})
        if quoted_items:
            return quoted_items, "이 게시물이 인용한 글의 사진이에요."

    data = _json_get(X_VX_API % code, X_API_TIMEOUT)
    if data:
        saw_tweet = saw_tweet or bool(data.get("tweetID"))
        items = []
        for media in data.get("media_extended") or []:
            if not isinstance(media, dict):
                continue
            if media.get("type") != "image":
                saw_video = True
                continue
            size = media.get("size") or {}
            url = _x_original_url(media.get("url") or "")
            if url:
                items.append({"url": url, "width": int(size.get("width") or 0),
                              "height": int(size.get("height") or 0), "video": False})
        if items:
            return items, ""

    data = _json_get(X_SYNDICATION % (code, "ko", _x_syndication_token(code)), X_API_TIMEOUT)
    if data:
        saw_tweet = saw_tweet or bool(data.get("id_str"))
        items = _x_items_from_embed(data)
        if items:
            return items, ""

    if saw_video:
        return [], "이 게시물에는 사진이 없어요. (영상·GIF 만 있는 게시물)"
    if saw_tweet:
        return [], "이 게시물에는 사진이 없어요. (글만 있는 게시물)"
    return [], ("이 게시물의 사진 주소를 X 에서 받아 오지 못했어요. "
                "비공개·삭제된 게시물인지 확인하거나 잠시 뒤 다시 시도해 주세요.")


def _resolve_x_share(url: str) -> str:
    """t.co 같은 짧은 링크를 열어 게시물 번호를 찾습니다."""
    final = url
    try:
        with _media_get(url, MEDIA_PAGE_TIMEOUT) as res:
            final = res.geturl() or url
    except Exception:  # noqa: BLE001
        pass
    found = re.search(r"/status(?:es)?/(\d{5,})", final or "")
    return found.group(1) if found else ""


def _extract_x_media(code: str, share: str = "") -> dict:
    """X 게시물 링크 → 원본 사진 전체를 data URL 로. (허브 /api/extract-media)"""
    if not code and share:
        code = _resolve_x_share(share)
    if not code:
        return {"ok": False, "platform": "x", "error":
                "X 게시물 번호를 찾지 못했어요. 주소창의 /status/ 뒤 숫자가 들어간 링크를 넣어 주세요.",
                "images": []}

    items, note = _x_lookup(code)
    if not items:
        return {"ok": False, "platform": "x", "code": code,
                "error": note or "이 게시물에서 사진을 찾지 못했어요.", "images": []}

    referer = "https://x.com/i/status/%s" % code
    downloaded = _download_images(items, referer)
    images = []
    for index, data in downloaded:
        item = items[index]
        images.append({
            "dataUrl": "data:%s;base64,%s" % (_sniff_mime(data), base64.b64encode(data).decode("ascii")),
            "name": "X %d" % (index + 1),
            "width": item.get("width") or 0,
            "height": item.get("height") or 0,
        })
    if not images:
        return {"ok": False, "platform": "x", "code": code,
                "error": "사진 주소는 찾았지만 내려받지 못했어요. 잠시 뒤 다시 시도해 주세요.", "images": []}

    result = {
        "ok": True,
        "platform": "x",
        "code": code,
        "count": len(images),
        "images": images,
    }
    if note:
        result["note"] = note
    elif len(items) > len(images):
        result["note"] = "사진 %d장 중 %d장만 옮겼어요." % (len(items), len(images))
    log("링크 사진 불러오기: x %s → %d장" % (code, len(images)))
    return result


# ───────────────────────────── 앱 창으로 열기 ─────────────────────────────

def _browser_exe() -> list[Path]:
    """Edge → Chrome 순서로 설치된 실행 파일을 찾습니다."""
    if os.name != "nt":
        return []
    found: list[Path] = []
    envs = [os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles"), os.environ.get("LOCALAPPDATA")]
    rels = [
        r"Microsoft\Edge\Application\msedge.exe",
        r"Google\Chrome\Application\chrome.exe",
        r"Microsoft\Edge Beta\Application\msedge.exe",
    ]
    for base in envs:
        if not base:
            continue
        for rel in rels:
            cand = Path(base) / rel
            if cand.is_file() and cand not in found:
                found.append(cand)
    return found


def open_app_window(url: str) -> bool:
    """주소창 없는 앱 창(Edge/Chrome --app)으로 엽니다. 없으면 기본 브라우저."""
    for exe in _browser_exe():
        try:
            kwargs = {}
            if os.name == "nt":
                kwargs["creationflags"] = 0x00000008  # DETACHED_PROCESS
            subprocess.Popen(
                [str(exe), "--app=" + url, "--window-size=1200,900",
                 "--no-first-run", "--no-default-browser-check"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                close_fds=True, **kwargs,
            )
            log("앱 창으로 열었습니다 (%s)" % exe.name)
            return True
        except Exception:  # noqa: BLE001
            continue
    try:
        webbrowser.open(url)
        log("기본 브라우저로 열었습니다: %s" % url)
        return True
    except Exception:  # noqa: BLE001
        return False


# ───────────────────────────── 서버 켜기 ─────────────────────────────

def spawn_tool(tool: dict) -> dict:
    """도구 서버 하나를 켭니다. 반환: 이 도구의 상태."""
    tid = tool["id"]
    port = tool["port"]
    server = TOOLS_DIR / tid / "server.py"

    existing = health(port)
    if existing:
        set_tool_state(tid, pid=None, owned=False, note="이미 실행 중이던 서버를 그대로 씁니다.", error="")
        pid = None
        info = read_pid_file().get("tools", {}).get(tid, {})
        if info.get("pid") and pid_alive(info.get("pid")):
            set_tool_state(tid, pid=info["pid"])
        return {"ok": True, "reused": True}

    if port_busy(port):
        msg = "포트 %d 는 다른 프로그램이 쓰고 있어요." % port
        set_tool_state(tid, pid=None, owned=False, note="", error=msg)
        warn("%s — %s" % (tool["name"], msg))
        return {"ok": False, "error": msg, "conflict": True}

    if not server.is_file():
        msg = "tools/%s/server.py 가 없습니다. ZIP 압축을 제대로 풀었는지 확인해 주세요." % tid
        set_tool_state(tid, pid=None, owned=False, note="", error=msg)
        warn("%s — %s" % (tool["name"], msg))
        return {"ok": False, "error": msg, "conflict": False}

    if not modules_ok(tool):
        warn("%s — %s 패키지가 아직 없어요. 실행하기.bat 을 다시 실행하면 설치됩니다." % (tool["name"], tool["hint"]))

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_path = LOG_DIR / (tid + ".log")
    log_handle = open(log_path, "ab", buffering=0)
    cmd = [which_python(), "-u", str(server), "--port", str(port), *tool["args"]]
    kwargs = {}
    if os.name == "nt":
        kwargs["creationflags"] = 0x08000000  # CREATE_NO_WINDOW
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(server.parent),
            stdin=subprocess.DEVNULL,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            **kwargs,
        )
    except Exception as exc:  # noqa: BLE001
        msg = "서버를 시작하지 못했습니다: %s" % exc
        set_tool_state(tid, pid=None, owned=False, note="", error=msg)
        warn("%s — %s" % (tool["name"], msg))
        return {"ok": False, "error": msg, "conflict": False}

    _PROC[tid] = proc
    set_tool_state(tid, pid=proc.pid, owned=True, note="", error="")
    return {"ok": True, "reused": False, "pid": proc.pid}


def wait_until_ready(tool: dict) -> bool:
    port = tool["port"]
    deadline = time.time() + START_WAIT
    while time.time() < deadline:
        if health(port):
            return True
        proc = _PROC.get(tool["id"])
        if proc is not None and proc.poll() is not None:
            err = tail_log(tool["id"])
            set_tool_state(tool["id"], error=(err or "서버가 바로 종료되었습니다."))
            return False
        time.sleep(0.35)
    return False


# ───────────────────────────── 상태 ─────────────────────────────

def tool_status(tool: dict) -> dict:
    tid = tool["id"]
    data = health(tool["port"])
    with _STATE_LOCK:
        info = dict(_STATE["tools"].get(tid, {}))
    proc = _PROC.get(tid)
    running = bool(proc and proc.poll() is None)
    detail = ""
    if data:
        if tid == "tts-studio":
            eng = data.get("edge_tts")
            if eng:
                detail = "edge-tts %s · 목소리 %d종" % (eng, len(data.get("voices") or []))
                if data.get("gtts"):
                    detail += " · 번역기 포함"
            else:
                detail = "edge-tts 미설치 — 실행하기.bat 을 다시 실행해 주세요"
        elif tid == "shorts-maker":
            detail = ("ffmpeg %s · 1080×1920" % data.get("ffmpeg")) if data.get("ffmpeg") \
                else "ffmpeg 준비 안 됨 — 실행하기.bat 을 다시 실행해 주세요"
        elif tid == "coupas-hunter":
            if data.get("keySet"):
                detail = "쿠팡 키 등록됨 · %s" % (data.get("keyHint") or "")
            else:
                detail = "쿠팡 파트너스 키 등록 필요"
        elif tid == "video-cutter":
            detail = ("ffmpeg %s · 최대 %d개" % (data.get("ffmpeg"), data.get("maxClips") or 5)) \
                if data.get("ffmpegReady") else "ffmpeg 준비 안 됨 — 실행하기.bat 을 다시 실행해 주세요"
    return {
        "id": tid,
        "name": tool["name"],
        "port": tool["port"],
        "url": "http://%s:%d/" % (HUB_HOST, tool["port"]),
        "online": bool(data),
        "health": data,
        "detail": detail,
        "pid": info.get("pid") if (running or info.get("owned")) else info.get("pid"),
        "managed": bool(running),
        "restartable": bool(running) or bool(info.get("pid") and info.get("owned")) or not bool(data),
        "note": info.get("note", ""),
        "error": info.get("error", ""),
    }


def snapshot() -> dict:
    return {
        "ok": True,
        "app": "studio-launcher",
        "version": SERVER_VERSION,
        "hub": {"port": HUB_PORT, "pid": os.getpid(), "started_at": _STATE["started_at"]},
        "tools": [tool_status(t) for t in TOOLS],
    }


# ────────────────── 서버 하나 다시 켜기 · 로그 보기 ──────────────────
#
#   POST /api/server/<도구>/restart   -> 그 서버만 꺼다 다시 켜기 (러처가 켜둔 것만)
#   GET  /api/logs/<도구>?lines=150   -> logs/<도구>.log 마지막 줄 (launcher 는 launcher.log)

RESTART_PORT_WAIT = 8.0          # 이전 서버가 포트를 놓을 때까지
LOG_TAIL_DEFAULT = 150
LOG_TAIL_MAX = 400
LOG_READ_BYTES = 128 * 1024      # 파일 끝에서 이만큼만 읽습니다


def _managed_pid(tid: str) -> tuple:
    """이 러처가 켜둔 서버의 pid 와 그 출처. ('live' = 이번 실행, 'file' = 지난 실행 기록)"""
    proc = _PROC.get(tid)
    if proc is not None and proc.poll() is None:
        return proc.pid, "live"
    with _STATE_LOCK:
        info = dict(_STATE["tools"].get(tid, {}))
    if info.get("pid") and info.get("owned") and pid_alive(info["pid"]):
        return info["pid"], "live"
    saved = (read_pid_file().get("tools") or {}).get(tid) or {}
    if saved.get("pid") and saved.get("owned") and pid_alive(saved["pid"]):
        return saved["pid"], "file"
    return None, ""


def _start_and_wait(tool: dict) -> dict:
    result = spawn_tool(tool)
    if not result.get("ok"):
        return {"ok": False, "started": False,
                "error": result.get("error") or "서버를 켜지 못했어요."}
    ready = wait_until_ready(tool)
    if ready:
        return {"ok": True, "started": True, "ready": True, "pid": result.get("pid")}
    return {"ok": False, "started": True, "ready": False,
            "error": "서버는 켰지만 응답하지 않아요. 로그를 열어 확인해 주세요."}


def restart_tool(tool: dict) -> dict:
    """서버 하나만 꺼다가 다시 켜기. 꺼져 있으면 켜기만 합니다."""
    tid, port = tool["id"], tool["port"]
    pid, source = _managed_pid(tid)

    # 지난 실행에서 남은 기록은, 그 포트의 서버가 지금도 응답할 때만 믿고 건드립니다.
    # (pid 가 다른 프로그램에 다시 쓰였을 수 있어서)
    if pid and source == "file" and not health(port, 0.8):
        pid = None

    if not pid and health(port, 0.8):
        return {"ok": False, "foreign": True,
                "error": "이 서버는 러처가 켜지 않아 그대로는 다시 시작할 수 없어요. "
                         "종료하기.bat 으로 한 번에 정리한 뒤 실행하기.bat 을 다시 켜 주세요."}

    if pid:
        log("%s 를 다시 시작합니다... (pid %s)" % (tool["name"], pid))
        kill_pid(pid)
        deadline = time.time() + RESTART_PORT_WAIT
        while time.time() < deadline and port_busy(port):
            time.sleep(0.2)
        proc = _PROC.pop(tid, None)
        if proc is not None:
            try:
                proc.wait(timeout=1.5)
            except Exception:  # noqa: BLE001
                pass
        set_tool_state(tid, pid=None, owned=False, note="", error="")
        if port_busy(port):
            msg = "이전 서버가 아직 포트 %d 를 놓지 않았어요. 잠시 뒤 다시 시도해 주세요." % port
            set_tool_state(tid, error=msg)
            warn("%s — %s" % (tool["name"], msg))
            return {"ok": False, "error": msg}

    result = _start_and_wait(tool)
    write_pid_file()
    if result.get("ok"):
        log("%s 다시 켰습니다 → http://127.0.0.1:%d/" % (tool["name"], port))
    else:
        warn("%s 를 다시 켜지 못했습니다 — %s" % (tool["name"], result.get("error", "")))
    return result


def log_tail(tool_id: str, lines=LOG_TAIL_DEFAULT) -> dict:
    """logs/<도구>.log 마지막 줄들. 파일이 없으면 빈 로그로 알립니다."""
    tid = str(tool_id or "").strip()
    if tid not in TOOL_BY_ID and tid != "launcher":
        return {"ok": False, "error": "알 수 없는 로그예요."}
    try:
        want = int(str(lines).strip() or LOG_TAIL_DEFAULT)
    except Exception:  # noqa: BLE001
        want = LOG_TAIL_DEFAULT
    want = max(20, min(want, LOG_TAIL_MAX))

    path = LAUNCHER_LOG if tid == "launcher" else LOG_DIR / (tid + ".log")
    name = "러처" if tid == "launcher" else TOOL_BY_ID[tid]["name"]
    try:
        size = path.stat().st_size
    except OSError:
        return {"ok": True, "tool": tid, "name": name, "file": path.name,
                "lines": [], "text": "", "size": 0, "missing": True}

    try:
        with path.open("rb") as fp:
            fp.seek(max(0, size - LOG_READ_BYTES))
            data = fp.read()
        text = data.decode("utf-8", "replace")
    except OSError as exc:
        return {"ok": False, "error": "로그 파일을 읽지 못했어요. (%s)" % exc}

    rows = [row.rstrip("\r") for row in text.split("\n")]
    if size > LOG_READ_BYTES and rows:
        rows.pop(0)                     # 파일 중간에서 잘린 첫 줄은 반쪽이라 버립니다
    while rows and rows[-1] == "":
        rows.pop()
    tail = rows[-want:]
    return {"ok": True, "tool": tid, "name": name, "file": path.name,
            "lines": tail, "text": "\n".join(tail), "size": size,
            "shown": len(tail), "truncated": len(rows) > len(tail)}


# ───────────────────────────── 허브 서버 ─────────────────────────────

class HubHandler(SimpleHTTPRequestHandler):
    server_version = "StudioLauncher/%s" % SERVER_VERSION

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(BASE_DIR), **kwargs)

    def log_message(self, fmt, *args):  # 콘솔을 조용하게
        pass

    def cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.send_header("Access-Control-Max-Age", "86400")

    def json_out(self, obj, status: int = 200) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):  # noqa: N802
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def end_headers(self):
        # 허브 파일은 항상 새로 받도록 (수정 뒤에도 바로 반영)
        self.send_header("Cache-Control", "no-store")
        self.cors()
        super().end_headers()

    def do_GET(self):  # noqa: N802
        path = self.path.split("?")[0]
        if path == "/api/health":
            # 사진 편집기(photo-editor)가 스튜디오 연결을 확인할 때 씁니다.
            return self.json_out({"ok": True, "app": "studio-launcher", "version": SERVER_VERSION})
        if path in ("/api/status", "/health"):
            return self.json_out(snapshot())
        if path == "/api/version":
            return self.json_out(dict({"ok": True, "app": "studio-launcher"}, **update_status()))
        m = re.match(r"^/api/logs/([A-Za-z0-9_.-]+)$", path)
        if m:
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            want = (query.get("lines") or [str(LOG_TAIL_DEFAULT)])[0]
            result = log_tail(m.group(1), want)
            return self.json_out(result, 200 if result.get("ok") else 404)
        return super().do_GET()

    def do_POST(self):  # noqa: N802
        path = self.path.split("?")[0]
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            payload = json.loads(raw.decode("utf-8", "replace") or "{}")
        except Exception:  # noqa: BLE001
            payload = {}

        if path == "/api/start":
            tid = str(payload.get("tool") or "")
            tool = TOOL_BY_ID.get(tid)
            if not tool:
                return self.json_out({"ok": False, "error": "알 수 없는 도구입니다."}, 400)
            result = spawn_tool(tool)
            if result.get("ok"):
                wait_until_ready(tool)
            return self.json_out({"ok": bool(result.get("ok")), "result": result,
                                  "status": tool_status(tool)}, 200 if result.get("ok") else 409)

        if path == "/api/shutdown":
            result = stop_managed()
            names = [TOOL_BY_ID[t]["name"] for t in result["stopped"] if t in TOOL_BY_ID]
            self.json_out({
                "ok": True,
                "stopped": names,
                "remaining": result["remaining"],
                "message": ("%s를 정리했습니다." % ", ".join(names)) if names else "이 런처가 켠 서버가 없습니다.",
            })
            threading.Thread(target=finish_shutdown, name="shutdown", daemon=True).start()
            return

        if path == "/api/extract-media":
            # 인스타그램·쓰레드·X 게시물 링크 → 원본 사진 전체(data URL). photo-editor 연동
            result = extract_media(payload.get("url"))
            if result.get("invalid"):
                return self.json_out(result, 400)
            return self.json_out(result)

        m = re.match(r"^/api/server/([A-Za-z0-9_.-]+)/restart$", path)
        if m:
            tool = TOOL_BY_ID.get(m.group(1))
            if not tool:
                return self.json_out({"ok": False, "error": "알 수 없는 서버입니다."}, 404)
            result = restart_tool(tool)
            return self.json_out({"ok": bool(result.get("ok")), "result": result,
                                  "status": tool_status(tool)},
                                 200 if result.get("ok") else 409)

        if path == "/api/update/check":
            remote = fetch_remote_version()
            with _UPDATE_LOCK:
                _UPDATE["checked_at"] = time.time()
                if remote:
                    _UPDATE["latest"] = remote
                    _UPDATE["error"] = ""
                else:
                    _UPDATE["error"] = "버전 정보를 받지 못했어요 (오프라인?)"
            return self.json_out({"ok": True, **update_status()})

        if path == "/api/update/apply":
            result = apply_update(reason="hub")
            return self.json_out({**result, "status": update_status()}, 200 if result.get("ok") else 502)

        return self.json_out({"ok": False, "error": "알 수 없는 요청입니다."}, 404)


def start_hub() -> bool:
    global _HUB_SERVER
    # 이미 런처가 떠 있으면 그 허브를 그대로 사용
    existing = http_json("http://%s:%d/api/status" % (HUB_HOST, HUB_PORT), 0.8)
    if existing and existing.get("app") == "studio-launcher":
        log("이미 실행 중인 런처를 찾았습니다. (http://%s:%d/)" % (HUB_HOST, HUB_PORT))
        return False
    try:
        _HUB_SERVER = ThreadingHTTPServer((HUB_HOST, HUB_PORT), HubHandler)
    except OSError as exc:
        warn("허브 포트 %d 를 열지 못했습니다: %s" % (HUB_PORT, exc))
        return False
    _HUB_SERVER.daemon_threads = True
    threading.Thread(target=_HUB_SERVER.serve_forever, name="hub", daemon=True).start()
    return True


# ───────────────────────────── 종료 ─────────────────────────────

def stop_managed() -> dict:
    """이 런처가 켠 서버만 정리하고, 그래도 남아 있는 서버를 알려 줍니다."""
    stopped: list[str] = []
    for tid, proc in list(_PROC.items()):
        if proc.poll() is None:
            kill_pid(proc.pid)
            stopped.append(tid)
    # 이 런처가 관리하던 것으로 pid 파일에 적힌 것도 정리
    data = read_pid_file()
    for tid, info in (data.get("tools") or {}).items():
        if info.get("owned") and info.get("pid") and tid not in stopped:
            kill_pid(info.get("pid"))
            stopped.append(tid)
    try:
        PID_FILE.unlink(missing_ok=True)
    except Exception:  # noqa: BLE001
        pass
    time.sleep(0.5)
    remaining = [t["name"] for t in TOOLS if health(t["port"], 0.4)]
    return {"stopped": stopped, "remaining": remaining}


def finish_shutdown() -> None:
    _STOP_EVENT.set()
    if _HUB_SERVER is not None:
        threading.Timer(0.2, _HUB_SERVER.shutdown).start()


def shutdown_all(reason: str = "") -> None:
    with _STATE_LOCK:
        if _STATE["shutting_down"]:
            return
        _STATE["shutting_down"] = True
    if reason:
        log(reason)
    result = stop_managed()
    if result["remaining"]:
        log("이 런처가 켜지 않은 서버는 그대로 둡니다: " + ", ".join(result["remaining"]))
    finish_shutdown()


def install_console_handlers() -> None:
    def _graceful(signum, frame):  # noqa: ARG001
        shutdown_all("종료 신호를 받았습니다. 서버를 정리하는 중...")

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _graceful)
        except Exception:  # noqa: BLE001
            pass
    if os.name == "nt":
        try:
            import ctypes
            prototype = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_ulong)

            def _console_event(ctrl_type):
                shutdown_all("창이 닫혀 서버를 정리하는 중...")
                time.sleep(0.4)
                return True

            handler = prototype(_console_event)
            ctypes.windll.kernel32.SetConsoleCtrlHandler(handler, True)
            globals()["_console_handler_ref"] = handler  # 콜백이 GC 되지 않도록 유지
        except Exception:  # noqa: BLE001
            pass


# ───────────────────────────── --stop ─────────────────────────────

def stop_everything() -> int:
    data = read_pid_file()
    stopped = []
    for tid, info in (data.get("tools") or {}).items():
        pid = info.get("pid")
        if pid and info.get("owned") and pid_alive(pid):
            kill_pid(pid)
            stopped.append("%s (pid %s)" % (tid, pid))
    hub = (data.get("hub") or {})
    if hub.get("pid") and pid_alive(hub["pid"]) and hub["pid"] != os.getpid():
        kill_pid(hub["pid"])
        stopped.append("허브 (pid %s)" % hub["pid"])
    try:
        PID_FILE.unlink(missing_ok=True)
    except Exception:  # noqa: BLE001
        pass
    if stopped:
        log("정리했습니다: " + ", ".join(stopped))
    else:
        running = [t["name"] for t in TOOLS if health(t["port"], 0.6)]
        if running:
            log("이 런처가 켠 서버는 없습니다. 이미 켜져 있는 서버: " + ", ".join(running))
            log("그 서버들은 각 도구의 창에서 직접 끄거나 작업 관리자에서 종료해 주세요.")
        else:
            log("켜져 있는 서버가 없습니다.")
    return 0


# ───────────────────────────── main ─────────────────────────────

def print_banner() -> None:
    log("=" * 58)
    log("   %s v%s — TTS · 쇼츠 · 쿠파스 · 컷편집 한 번에" % (APP_NAME, SERVER_VERSION))
    log("=" * 58)


def print_status_table() -> None:
    log("")
    for tool in TOOLS:
        st = tool_status(tool)
        mark = "ON " if st["online"] else "OFF"
        line = "  [%s] %-10s http://127.0.0.1:%d/" % (mark, tool["name"], tool["port"])
        if st["detail"]:
            line += "  — " + st["detail"]
        log(line)
        if st["error"]:
            log("        ! " + st["error"].replace("\n", " ")[:180])
    log("  허브: http://127.0.0.1:%d/   (%s 창은 종료하기.bat 으로 정리)" % (HUB_PORT, APP_NAME))
    log("  로그: logs/launcher.log · 도구별 로그: logs/<도구>.log")


def monitor() -> None:
    """서버가 도중에 죽으면 알려 주고, 상태 변화만 조용히 출력합니다."""
    last: dict[str, bool] = {}
    while not _STOP_EVENT.is_set():
        for tool in TOOLS:
            st = tool_status(tool)
            prev = last.get(tool["id"])
            if prev is not None and prev != st["online"]:
                if st["online"]:
                    log("%s 가 다시 켜졌습니다. (포트 %d)" % (tool["name"], tool["port"]))
                else:
                    tail = tail_log(tool["id"], 300).replace("\n", " ")
                    log("%s 가 꺼졌습니다. 로그: logs/%s.log %s" % (tool["name"], tool["id"], tail[-160:]))
            last[tool["id"]] = st["online"]
        time.sleep(4)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="%s 런처" % APP_NAME)
    parser.add_argument("--no-open", dest="open_browser", action="store_false", help="창을 열지 않습니다")
    parser.add_argument("--stop", action="store_true", help="이 런처가 켠 서버를 모두 끕니다")
    parser.add_argument("--update", action="store_true", help="새 버전을 확인하고 지금 업데이트합니다")
    parser.add_argument("--no-update", dest="auto_update", action="store_false", help="업데이트를 확인하지 않습니다")
    parser.add_argument("--version", action="store_true", help="버전만 출력합니다")
    parser.add_argument("--hub-port", type=int, default=HUB_PORT)
    parser.set_defaults(open_browser=True, auto_update=True)
    args = parser.parse_args(argv)

    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass

    if args.version:
        log("v%s" % SERVER_VERSION)
        return 0

    if args.stop:
        return stop_everything()

    LOG_DIR.mkdir(parents=True, exist_ok=True)

    if args.update:
        result = apply_update(reason="cli")
        if result.get("ok") and not result.get("uptodate"):
            log("업데이트했습니다. v%s → v%s. 실행하기.bat 을 다시 더블클릭하면 새 버전으로 켜집니다."
                % (result.get("previous"), result.get("version")))
        elif result.get("uptodate"):
            log("이미 최신 버전입니다. (v%s)" % SERVER_VERSION)
        else:
            warn("업데이트하지 못했습니다: %s" % result.get("error"))
        return 0 if result.get("ok") else 1

    if args.auto_update:
        auto_update_at_start()

    print_banner()
    install_console_handlers()

    url = "http://%s:%d/" % (HUB_HOST, args.hub_port)
    already = http_json("http://%s:%d/api/status" % (HUB_HOST, args.hub_port), 0.8)
    if already and already.get("app") == "studio-launcher":
        log("이미 켜져 있는 런처가 있습니다 → " + url)
        log("상태 확인과 꺼진 서버 다시 켜기는 허브 화면에서 하세요.")
        if args.open_browser:
            threading.Timer(0.4, lambda: open_app_window(url)).start()
        time.sleep(1.2)
        return 0

    with _STATE_LOCK:
        for tool in TOOLS:
            _STATE["tools"][tool["id"]] = {"pid": None, "owned": False, "note": "", "error": ""}

    log("서버 4종을 확인합니다... (이미 켜져 있으면 그대로 씁니다)")
    for tool in TOOLS:
        spawn_tool(tool)

    pending = [t for t in TOOLS if not health(t["port"], 0.6)]
    if pending:
        log("새로 켜는 서버를 기다리는 중... (%s)" % ", ".join(t["name"] for t in pending))
    for tool in _PROC.keys():
        t = TOOL_BY_ID[tool]
        ok = wait_until_ready(t)
        if ok:
            log("%s 준비 완료 → http://127.0.0.1:%d/" % (t["name"], t["port"]))
        else:
            warn("%s 가 응답하지 않습니다. logs/%s.log 를 확인해 주세요." % (t["name"], t["id"]))

    hub_ours = start_hub()
    if not hub_ours and not http_json("http://%s:%d/api/status" % (HUB_HOST, args.hub_port), 0.8):
        warn("허브 페이지 없이 서버만 켭니다.")

    write_pid_file()
    print_status_table()

    if args.open_browser:
        threading.Timer(1.0, lambda: open_app_window(url)).start()

    threading.Thread(target=monitor, name="monitor", daemon=True).start()
    try:
        while not _STOP_EVENT.wait(1.0):
            pass
    except KeyboardInterrupt:
        shutdown_all("Ctrl+C — 서버를 정리하는 중...")
    return 0


if __name__ == "__main__":
    sys.exit(main())
