"""网易云音乐批量下载器（命令行版）

用法：
    python 2.4.py

依赖：
    pip install requests rich
"""

import atexit
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import NamedTuple
from urllib.parse import urljoin

import requests
from requests.adapters import HTTPAdapter
from rich.box import ROUNDED
from rich.cells import cell_len, set_cell_size
from rich.console import Console
from rich.panel import Panel
from rich.progress import (
    BarColumn,
    DownloadColumn,
    Progress,
    TextColumn,
    TimeRemainingColumn,
    TransferSpeedColumn,
)
from rich.prompt import Prompt
from rich.table import Table
from rich.text import Text

# Windows 控制台兼容（Win10 / Win11 通用）：
# 1) 打开虚拟终端开关，否则 ANSI 颜色序列会被当成普通文本，界面就没美化
# 2) 代码页设成 UTF-8（等价于 chcp 65001），但用 API 调用，不会弹子窗口
# 这两步只影响当前进程，不改注册表、不留系统设置
if sys.platform == "win32":
    try:
        import ctypes

        _k32 = ctypes.windll.kernel32
        _stdout = _k32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        _k32.SetConsoleOutputCP(65001)   # 等价于 chcp 65001，静默执行
        _VT = 0x0004                      # ENABLE_VIRTUAL_TERMINAL_PROCESSING
        _mode = ctypes.c_uint32()
        if _k32.GetConsoleMode(_stdout, ctypes.byref(_mode)):
            _k32.SetConsoleMode(_stdout, _mode.value | _VT)
    except Exception:
        pass  # 重定向到文件时没有控制台句柄，忽略即可

# Python 输出流统一 UTF-8，避免 emoji 和生僻字抛 UnicodeEncodeError
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass


# 只给强调色，正文交给终端自己的主题，这样浅色深色终端都读得清
ACCENT = "#FF8A65"
ACCENT_SOFT = "#FFC1A6"
OK = "#7FBE8C"
WARN = "#E3B04B"
ERR = "#E06C75"
MUTED = "#8A8F98"

# 强制配色：Win10 上 rich 探测颜色能力常返回 None，颜色标记会被整个丢掉。
# force_terminal 让它认这是终端，color_system 明确给出色系，两者缺一不可。
# 用的是真彩色，能保住下面那些 HEX 强调色；老控制台若显示异常，改成 "256"。
# 副作用：输出重定向到文件时日志会带 ANSI 码，交互式运行不受影响。
console = Console(force_terminal=True, color_system="truecolor")

CHUNK = 64 * 1024              # 8KB 太小，64KB 能少一半读写次数
SEGMENT_MIN = 2 * 1024 * 1024  # 不到 2MB 的歌不值得分段
SEGMENT_COUNT = 4

OUTER_URL = "https://music.163.com/song/media/outer/url?id={sid}.mp3"
SEARCH_URL = "https://music.163.com/api/search/get/web"
ARTIST_SONGS_URL = "https://music.163.com/api/artist/top/song"
ARTIST_ALBUMS_URL = "https://music.163.com/api/artist/albums/{id}"
ALBUM_URL = "https://music.163.com/api/album/{aid}"
REDIRECT_CODES = (301, 302, 303, 307, 308)

# 在线播放：系统播放器的候选位置，找到哪个用哪个
WMP_PATHS = (
    os.path.join(os.environ.get("ProgramFiles(x86)", ""), "Windows Media Player", "wmplayer.exe"),
    os.path.join(os.environ.get("ProgramFiles", ""), "Windows Media Player", "wmplayer.exe"),
)

BASE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Referer": "https://music.163.com/",
    "Origin": "https://music.163.com",
    "Accept-Language": "zh-CN,zh;q=0.9",
}


# ---------------------------------------------------------------------------
# 全局配置
# ---------------------------------------------------------------------------


class Config:
    """全局配置，菜单里随时改，改完立刻对后续下载生效。

    threads        下载线程数，取值 1-10
    display_limit  结果展示数量上限，默认 100，可以改成 1000 之类
    """

    def __init__(self) -> None:
        self.threads: int = 4
        self.display_limit: int = 100

    @property
    def max_threads(self) -> int:
        return 10


CONFIG = Config()


# ---------------------------------------------------------------------------
# ASCII 艺术字
# ---------------------------------------------------------------------------

# 启动大标题，斜体描边风格，跟 IP 查询工具是同一路子
TITLE_ART = (
    r"   _____ _                  __  ___         _     ",
    r"  / __(_|_)__ ____  ___ _  /  |/  /_ _____ (_)___",
    r" / _// / / _ `/ _ \/ _ `/ / /|_/ / // (_-</ / __/",
    r"/_/_/ /_/\__,_/_//_/\_, / /_/  /_/\__,_/___/_/\__/",
    r" |___/            /___/                          ",
)

TITLE_ART_2 = (
    r"   ___                  __             __       ",
    r"  / _ \___ _    _____  / /__  ___ ____/ /__ ____",
    r" / // / _ \ |/|/ / _ \/ / _ \/ _ `/ _  / -_) __/",
    r"/____/\___/__,__/_//_/_/\___/\_,_/\_,_/\__/_/   ",
)

# 吉祥物：小一号同风格字，每次开下之前先蹦出来
MASCOT_ART = (
    r"   _____ _               ",
    r"  / __(_|_)__ ____  ___ _",
    r" / _// / / _ `/ _ \/ _ `/",
    r"/_/_/ /_/\__,_/_//_/\_, / ",
    r" |___/            /___/  ",
)


def print_art(lines: tuple[str, ...], color: str = ACCENT) -> None:
    """居中打印 ASCII 艺术字。"""
    width = max(len(line) for line in lines)
    for line in lines:
        pad = max(0, (console.width - width) // 2)
        console.print(" " * pad + line, style=color, highlight=False)


def print_banner() -> None:
    """启动大标题 + 居中的作者行。"""
    console.print()
    print_art(TITLE_ART)
    print_art(TITLE_ART_2)
    console.print()
    author = "原作者 Fjiang"
    pad = max(0, (console.width - len(author)) // 2)
    console.print(" " * pad + author, style=ACCENT_SOFT, highlight=False)
    console.print()


# ---------------------------------------------------------------------------
# 网络
# ---------------------------------------------------------------------------


class RangeUnsupported(Exception):
    """服务器不认 Range 请求，重试也没用。"""


_tls = threading.local()


def session() -> requests.Session:
    """每个线程一份 Session。

    Session 自带连接池，复用 TCP 连接和 TLS 握手比每次新建快不少。
    但它不是线程安全的，所以按线程隔离，别共享。
    """
    s = getattr(_tls, "session", None)
    if s is None:
        s = requests.Session()
        s.headers.update(BASE_HEADERS)
        adapter = HTTPAdapter(pool_connections=4, pool_maxsize=4, max_retries=0)
        s.mount("https://", adapter)
        s.mount("http://", adapter)
        _tls.session = s
    return s


class Source(NamedTuple):
    url: str = ""      # 需要单独请求的地址
    resp: object = None  # 接口直接吐音频时，已经打开的响应
    error: str = ""


def resolve_source(sid: int) -> Source:
    """把歌曲 id 换成真正的音频地址。

    网易云的外链接口是 302 跳 CDN。requests 默认会跟着跳，于是整首歌先被
    读进内存再扔掉，然后重新下一遍，流量白白翻倍。这里把跳转拦下来，
    只读响应头里的 Location。
    """
    outer = OUTER_URL.format(sid=sid)
    try:
        resp = session().get(outer, allow_redirects=False, stream=True, timeout=12)
    except requests.RequestException as exc:
        return Source(error=f"请求失败：{exc}")

    if resp.status_code in REDIRECT_CODES:
        location = resp.headers.get("Location", "")
        resp.close()
        if not location:
            return Source(error="跳转里没有下载地址")
        url = urljoin(outer, location)
        low = url.lower()
        if "copyright" in low or "license" in low or "/404" in low:
            return Source(error="版权限制，下不了")
        return Source(url=url)

    content_type = resp.headers.get("Content-Type", "")
    if resp.status_code == 200 and ("audio" in content_type or "mpeg" in content_type):
        return Source(resp=resp)  # 接口直接给音频，省一次跳转

    resp.close()
    return Source(error=f"HTTP {resp.status_code}")


def probe(url: str) -> tuple[int, bool]:
    """探一下文件大小，顺便看服务器认不认 Range。

    用 Range 只取 1 个字节，不会白下整首歌。
    """
    try:
        with session().get(url, headers={"Range": "bytes=0-0"}, stream=True, timeout=12) as resp:
            if resp.status_code == 206:
                content_range = resp.headers.get("Content-Range", "")
                tail = content_range.rsplit("/", 1)[-1]
                total = int(tail) if tail.isdigit() else 0
                return total, True
            length = resp.headers.get("Content-Length", "")
            total = int(length) if length.isdigit() else 0
            return total, "bytes" in resp.headers.get("Accept-Ranges", "").lower()
    except (requests.RequestException, ValueError):
        return 0, False


def save_stream(resp, dest: str, report) -> None:
    """边下边写，顺手把字节数报给进度条。"""
    with open(dest, "wb") as fh:
        for chunk in resp.iter_content(CHUNK):
            if chunk:
                fh.write(chunk)
                report(len(chunk))


def download_segmented(url: str, dest: str, total: int, report) -> bool:
    """把文件切成几段同时下。

    单条连接基本跑不满带宽，多开几条 Range 请求通常能快一倍以上。
    服务器要是无视 Range 直接回 200，这招就作废，交给调用方回落单流。
    """
    size = math.ceil(total / SEGMENT_COUNT)
    parts = [f"{dest}.part{i}" for i in range(SEGMENT_COUNT)]

    def grab(index: int) -> None:
        start = index * size
        end = min(total - 1, start + size - 1)
        if start > end:
            return
        for attempt in range(3):
            try:
                with session().get(
                    url, headers={"Range": f"bytes={start}-{end}"}, stream=True, timeout=30
                ) as resp:
                    if resp.status_code != 206:
                        raise RangeUnsupported(f"HTTP {resp.status_code}")
                    with open(parts[index], "wb") as fh:
                        for chunk in resp.iter_content(CHUNK):
                            if chunk:
                                fh.write(chunk)
                                report(len(chunk))
                return
            except RangeUnsupported:
                raise
            except (requests.RequestException, OSError):
                if attempt == 2:
                    raise
                time.sleep(0.6 * (attempt + 1))

    try:
        with ThreadPoolExecutor(max_workers=SEGMENT_COUNT) as pool:
            for _ in pool.map(grab, range(SEGMENT_COUNT)):
                pass
    except Exception:
        for part in parts:
            if os.path.exists(part):
                os.remove(part)
        return False

    with open(dest, "wb") as out:
        for part in parts:
            if not os.path.exists(part):
                return False
            with open(part, "rb") as src:
                shutil.copyfileobj(src, out, CHUNK)
            os.remove(part)
    return True


def download_song(song: dict, folder: str, report, reset, on_total) -> tuple[bool, str]:
    """下一首歌。返回 (是否成功, 说明)。

    report  收已下载字节数，用来推进度条
    reset   清零进度，用于分段失败后回落重下
    on_total 拿到文件大小后回调，好让进度条从不确定切成百分比
    """
    src = resolve_source(song["id"])
    if src.error:
        return False, src.error

    label = f"{song['name']}-{song['artists']}"
    dest = unique_path(folder, label)

    def pull(url: str) -> None:
        total, ranged = probe(url)
        on_total(total)
        if ranged and total >= SEGMENT_MIN:
            if download_segmented(url, dest, total, report):
                return
            # 分段失败多半是服务器耍脾气，退回单流重下一次
            reset()
        with session().get(url, stream=True, timeout=30) as resp:
            if resp.status_code != 200:
                raise requests.RequestException(f"HTTP {resp.status_code}")
            save_stream(resp, dest, report)

    if src.resp is not None:
        try:
            with src.resp as resp:
                on_total(int(resp.headers.get("Content-Length") or 0))
                save_stream(resp, dest, report)
        except (requests.RequestException, OSError) as exc:
            return False, str(exc)
        return True, os.path.basename(dest)

    last_error = ""
    for attempt in range(2):
        try:
            pull(src.url)
            return True, os.path.basename(dest)
        except (requests.RequestException, OSError) as exc:
            last_error = str(exc)
            reset()
            if attempt == 0:
                time.sleep(0.8)
    return False, last_error or "下载失败"


# ---------------------------------------------------------------------------
# 文件名
# ---------------------------------------------------------------------------

ILLEGAL = '\\/:*?"<>|\r\n\t'
RESERVED = (
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)

_path_lock = threading.Lock()
_taken: set[str] = set()


def safe_name(text: str) -> str:
    """去掉 Windows 不让用的字符，顺便避开保留设备名。"""
    for ch in ILLEGAL:
        text = text.replace(ch, "_")
    text = re.sub(r"\s+", " ", text).strip(" .")
    if text.split(".")[0].upper() in RESERVED:
        text = "_" + text
    return text[:100] or "未命名"


def unique_path(folder: str, base: str, ext: str = ".mp3") -> str:
    """重名不覆盖，编号成 xxx(1).mp3。

    多线程同时下同名歌，光判断 os.path.exists 会撞车，所以另外记一份已占用的路径。
    """
    name = safe_name(base)
    with _path_lock:
        path = os.path.join(folder, name + ext)
        idx = 1
        while os.path.exists(path) or path in _taken:
            path = os.path.join(folder, f"{name}({idx}){ext}")
            idx += 1
        _taken.add(path)
    return path


# ---------------------------------------------------------------------------
# 搜索
# ---------------------------------------------------------------------------


def _normalize(song: dict) -> dict:
    """接口的字段名换过几轮（ar/artists、dt/duration、privilege/fee），都兼容一下。"""
    raw_artists = song.get("ar") or song.get("artists") or []
    names = [a.get("name", "").strip() for a in raw_artists if isinstance(a, dict)]
    privilege = song.get("privilege") or {}
    fee = song.get("fee") or privilege.get("fee") or 0
    return {
        "id": song.get("id"),
        "name": song.get("name") or "未知歌曲",
        "artists": " / ".join(n for n in names if n) or "未知歌手",
        "duration": song.get("dt") or song.get("duration") or 0,
        "vip": bool(fee),
    }


SEARCH_PAGE_MAX = 100   # 搜索接口单页最多 100 条，超过就 400


class SearchError(Exception):
    """接口挂了，不该跟"没搜到"混为一谈。"""


def _check_api(payload: dict, what: str) -> dict:
    """检查网易云返回的业务码。

    HTTP 200 不代表成功：限流会回 {"code":405, "msg":"操作频繁，请稍候再试"}，
    参数超限会回 {"code":400}。这两种都得当成故障，不能说成"没搜到"。
    """
    code = payload.get("code")
    if code == 200:
        return payload.get("result") or {}

    msg = payload.get("msg") or payload.get("message") or f"错误码 {code}"
    if code == 405:
        raise SearchError(f"请求太频繁了，{msg}")
    raise SearchError(msg)


def search_songs(keyword: str, limit: int) -> list[dict]:
    """搜歌。

    搜索接口这几年改过几次，单个入口不一定还能用，所以几个入口轮着试，
    哪个先出结果就用哪个。

    两个坑：
    1. 接口单页最多给 100 条，limit 超过 100 会直接回 400，
       所以要多少条就分几页去取，不能一把梭。
    2. 接口不一定老实给到 limit 条（碰上冷门词甚至会凑一堆无关结果），
       所以这里自己按 limit 截一刀，跟取歌手歌单的 artist_songs 一个口径：
       要多少给多少，超出就截掉，不多给也不少给。

    三个入口全部异常时抛 SearchError，免得把接口故障说成"没搜到"。
    """
    attempts = [
        ("get", SEARCH_URL),
        ("post", SEARCH_URL),
        ("get", "https://music.163.com/api/search/get"),
    ]
    failed = 0

    for method, url in attempts:
        try:
            songs = _search_songs_paged(method, url, keyword, limit)
        except SearchError:
            failed += 1
            continue
        if songs:
            return songs

    if failed == len(attempts):
        raise SearchError("网易云接口没响应，等会儿再试")
    return []


def _search_songs_paged(method: str, url: str, keyword: str, limit: int) -> list[dict]:
    """用某个入口分页搜歌，凑够 limit 或者翻完为止。"""
    out: list[dict] = []
    seen: set[int] = set()
    offset = 0

    while len(out) < limit:
        # 单页最多 100 条，剩下的一次要多翻几页
        page = min(SEARCH_PAGE_MAX, limit - len(out))
        params = {
            "s": keyword,
            "type": 1,
            "offset": offset,
            "total": True,
            "limit": page,
            "csrf_token": "",
            "hlpretag": "",
            "hlposttag": "",
        }
        try:
            if method == "post":
                resp = session().post(url, data=params, timeout=12)
            else:
                resp = session().get(url, params=params, timeout=12)
        except requests.RequestException as exc:
            raise SearchError(str(exc)) from exc

        # 状态码不对（400 参数错、404 接口没了、429 被限流）都算这个入口废了
        if resp.status_code != 200:
            raise SearchError(f"HTTP {resp.status_code}")

        try:
            result = _check_api(resp.json(), "搜歌")
        except ValueError as exc:
            raise SearchError("返回的不是 JSON") from exc

        batch = result.get("songs") or []
        if not batch:
            break

        for item in batch:
            sid = item.get("id")
            if not sid or sid in seen:
                continue
            seen.add(sid)
            out.append(_normalize(item))
            if len(out) >= limit:
                break

        if len(batch) < page:
            break          # 这页没填满，后面也没了
        offset += page

    return out[:limit]


def search_artists(keyword: str, limit: int = 10) -> list[dict]:
    """按名字搜歌手。

    type=100 是歌手维度，返回的是艺人列表而不是歌曲。
    接口出问题时抛 SearchError，别把故障说成"没找到"。
    """
    params = {
        "s": keyword,
        "type": 100,
        "offset": 0,
        "total": True,
        "limit": limit,
        "csrf_token": "",
    }
    try:
        resp = session().get(SEARCH_URL, params=params, timeout=12)
    except requests.RequestException as exc:
        raise SearchError(str(exc)) from exc

    if resp.status_code != 200:
        raise SearchError(f"HTTP {resp.status_code}")

    try:
        artists = _check_api(resp.json(), "搜歌手").get("artists") or []
    except ValueError as exc:
        raise SearchError("返回的不是 JSON") from exc

    out = []
    for artist in artists:
        if not artist.get("id"):
            continue
        alias = artist.get("alias") or []
        alias_text = " / ".join(a for a in alias if a)
        out.append({
            "id": artist["id"],
            "name": artist.get("name") or "未知歌手",
            "alias": alias_text,
            "songs": artist.get("musicSize") or artist.get("albumSize") or 0,
        })
    return out[:limit]


def artist_songs(artist_id: int, limit: int) -> list[dict]:
    """取某个歌手的歌单列表。

    网易云现在把匿名用户的歌单接口收紧了：
    /api/artist/top/song 最多给 50 首热门，而且 offset 翻页已经失效（翻页返回同一批）。
    所以这里先拿热门那部分，再按专辑补齐剩下的，拿不到就按实际数量返回。
    """
    songs: list[dict] = []
    seen: set[int] = set()

    def absorb(items: list[dict]) -> None:
        """把一批原始歌曲并进结果，去重并受 limit 约束。"""
        for item in items:
            sid = item.get("id")
            if not sid or sid in seen:
                continue
            seen.add(sid)
            songs.append(_normalize(item))
            if len(songs) >= limit:
                return

    # 第一步：热门歌曲
    try:
        resp = session().get(
            ARTIST_SONGS_URL,
            params={"id": artist_id, "limit": 50, "offset": 0},
            timeout=12,
        )
        if resp.status_code == 200:
            payload = resp.json()
            if payload.get("code") == 200:
                absorb(payload.get("songs") or [])
            elif payload.get("code") == 405:
                raise SearchError("请求太频繁了，请稍后再试")
        elif resp.status_code == 404:
            # 接口临时抽风（限流或改版），不是"这位歌手没歌"
            raise SearchError("网易云接口暂时不可用，等会儿再试")
    except requests.RequestException as exc:
        raise SearchError(str(exc)) from exc
    except ValueError as exc:
        raise SearchError("返回的不是 JSON") from exc

    # 第二步：热门不够就按专辑补
    if len(songs) < limit:
        absorb(artist_album_songs(artist_id, limit - len(songs), seen))

    return songs[:limit]


def artist_album_songs(artist_id: int, limit: int, exclude: set[int]) -> list[dict]:
    """按专辑列表把歌补齐。

    exclude 是已经收下的歌，这里只拿来避重，不会往里写，
    去重和记账统一交给调用方的 absorb 处理，避免两处都维护 seen 打架。

    不少专辑会被版权系统拦下来（返回 -462），这种直接跳过，不影响其他专辑。
    """
    out: list[dict] = []
    local: set[int] = set()
    try:
        resp = session().get(
            ARTIST_ALBUMS_URL.format(id=artist_id),
            params={"id": artist_id, "limit": 100, "offset": 0},
            timeout=12,
        )
        if resp.status_code != 200:
            return out
        payload = resp.json()
        if payload.get("code") == 405:
            raise SearchError("请求太频繁了，请稍后再试")
        albums = payload.get("hotAlbums") or []
    except requests.RequestException as exc:
        raise SearchError(str(exc)) from exc
    except ValueError as exc:
        raise SearchError("返回的不是 JSON") from exc

    for album in albums:
        if len(out) >= limit:
            break
        aid = album.get("id")
        if not aid:
            continue
        try:
            resp = session().get(ALBUM_URL.format(aid=aid), timeout=12)
            if resp.status_code != 200:
                continue
            raw = (resp.json().get("album") or {}).get("songs") or []
        except (requests.RequestException, ValueError):
            continue

        for item in raw:
            sid = item.get("id")
            if not sid or sid in local or sid in exclude:
                continue
            local.add(sid)
            out.append(_normalize(item))
            if len(out) >= limit:
                break

    return out


# ---------------------------------------------------------------------------
# 界面
# ---------------------------------------------------------------------------


def fmt_duration(ms: int) -> str:
    if not ms:
        return "--:--"
    seconds = ms // 1000
    return f"{seconds // 60}:{seconds % 60:02d}"


def pick_folder() -> str:
    """弹目录选择框。拿不到图形界面就用默认目录，不跟用户死磕。"""
    default = os.path.join(os.getcwd(), "music_download")

    try:
        import tkinter as tk
        from tkinter import filedialog
    except ImportError:
        return default

    root = None
    picked = ""
    try:
        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        picked = filedialog.askdirectory(title="选择保存目录")
    except Exception:
        picked = ""
    finally:
        if root is not None:
            try:
                root.destroy()
            except Exception:
                pass

    if not picked:
        console.print(f"[{MUTED}]没选目录，用默认的 {default}[/]")
        return default
    return picked


def clip(text: str, limit: int) -> str:
    """按显示宽度截断，超出部分用三个点收尾。

    中文在终端里占两格，所以不能按 len() 算，得用 cell_len。
    """
    limit = max(3, limit)
    if cell_len(text) <= limit:
        return text
    out = ""
    used = 0
    for ch in text:
        w = cell_len(ch)
        if used + w > limit - 3:
            break
        out += ch
        used += w
    return out + "···"


def table_budget(columns: int) -> int:
    """算表格正文一共能占多少格。

    rich 画一列要额外花 3 格（左右各 1 格空白 + 1 格竖线），
    两端因为 pad_edge=False 少 2 格，所以总开销是 3 * 列数 - 1。
    """
    return max(20, console.width - (3 * columns - 1))


def fit_pair(need_a: int, need_b: int, budget: int, min_a: int, min_b: int) -> tuple[int, int]:
    """在总宽度预算内分配两列宽度。

    先按内容算出理想宽度，超出预算就按两列各自的余量等比例缩，
    但每列都不低于自己的下限（表头也得放得下）。
    """
    a = max(min_a, need_a)
    b = max(min_b, need_b)

    if a + b <= budget:
        return a, b

    # 两边一起按比例缩，谁的余量多谁多让一点
    slack_a = a - min_a
    slack_b = b - min_b
    slack_total = slack_a + slack_b
    over = a + b - budget

    if slack_total > 0:
        cut_a = int(over * slack_a / slack_total)
        cut_b = over - cut_a
        a -= cut_a
        b -= cut_b

    return max(min_a, a), max(min_b, b)


def show_table(songs: list[dict]) -> None:
    """画歌曲表格。

    列宽按实际内容算：名字短的表就窄一点，名字长的把列撑宽，
    实在离谱的（比如上百字）才截成三个点。
    总宽度还会卡在终端宽度以内，所以横竖都对齐，不会被顶歪。
    """
    if not songs:
        return

    # 预算 = 终端宽度 - 固定列（# / 时长 / ID）占的份
    budget = table_budget(5) - (4 + 6 + 12)
    title_w, artist_w = fit_pair(
        min(46, max(cell_len(s["name"]) for s in songs)),
        min(26, max(cell_len(s["artists"]) for s in songs)),
        budget,
        12,
        8,
    )

    table = Table(
        box=ROUNDED,
        expand=False,
        border_style=ACCENT_SOFT,
        header_style=f"bold {ACCENT}",
        pad_edge=False,
    )
    table.add_column("#", justify="right", style=MUTED, width=4)
    table.add_column("歌曲", width=title_w, overflow="crop", no_wrap=True)
    table.add_column("歌手", width=artist_w, overflow="crop", no_wrap=True, style=ACCENT_SOFT)
    table.add_column("时长", justify="right", style=MUTED, width=6)
    table.add_column("ID", justify="right", style=MUTED, width=12)

    for idx, song in enumerate(songs, 1):
        # VIP 标记占 5 格，给它留出来，不然会被裁掉
        room = title_w - 5 if song["vip"] else title_w
        title = Text(clip(song["name"], room))
        if song["vip"]:
            title.append("  VIP", style=WARN)
        table.add_row(
            str(idx),
            title,
            clip(song["artists"], artist_w),
            fmt_duration(song["duration"]),
            str(song["id"]),
        )
    console.print(table)


def show_artists(artists: list[dict]) -> None:
    """画歌手列表，让人挑一个。"""
    if not artists:
        return

    budget = table_budget(4) - (4 + 8)
    name_w, alias_w = fit_pair(
        min(30, max(cell_len(a["name"]) for a in artists)),
        min(30, max(cell_len(a["alias"]) for a in artists)),
        budget,
        8,
        8,
    )

    table = Table(
        box=ROUNDED,
        expand=False,
        border_style=ACCENT_SOFT,
        header_style=f"bold {ACCENT}",
        pad_edge=False,
    )
    table.add_column("#", justify="right", style=MUTED, width=4)
    table.add_column("歌手", width=name_w, overflow="crop", no_wrap=True)
    table.add_column("别名", width=alias_w, overflow="crop", no_wrap=True, style=ACCENT_SOFT)
    table.add_column("歌曲数", justify="right", style=MUTED, width=8)

    for idx, artist in enumerate(artists, 1):
        table.add_row(
            str(idx),
            clip(artist["name"], name_w),
            clip(artist["alias"], alias_w),
            str(artist["songs"]),
        )
    console.print(table)


def parse_selection(raw: str, count: int) -> tuple[list[int], list[str]]:
    """解析编号输入。'all' 全选，空格分隔，去重但保持原来的顺序。"""
    if raw.strip().lower() == "all":
        return list(range(count)), []

    picked: list[int] = []
    problems: list[str] = []
    for token in raw.split():
        if not token.isdigit():
            problems.append(f"“{token}”不是编号")
            continue
        num = int(token)
        if 1 <= num <= count:
            picked.append(num - 1)
        else:
            problems.append(f"{num} 超出 1-{count}")

    seen: set[int] = set()
    unique = []
    for i in picked:
        if i not in seen:
            seen.add(i)
            unique.append(i)
    return unique, problems


def run_downloads(songs: list[dict], folder: str) -> list[tuple[dict, bool, str]]:
    """起进度条，把选中的歌一起下了。"""
    results: list[tuple[dict, bool, str]] = []

    # 每次开始下载之前，先蹦出小吉祥物
    print_art(MASCOT_ART, color=ACCENT_SOFT)
    console.print()

    with Progress(
        TextColumn("[bold]{task.description}"),
        BarColumn(bar_width=18, complete_style=ACCENT, finished_style=OK, pulse_style=ACCENT_SOFT),
        DownloadColumn(binary_units=True),
        TransferSpeedColumn(),
        TextColumn("{task.percentage:>3.0f}%"),
        TimeRemainingColumn(),
        console=console,
    ) as progress:
        tasks = []
        for song in songs:
            label = f"{song['name']}-{song['artists']}"
            # 中文占两列宽，按字符数截会把进度条撑到换行
            tasks.append(progress.add_task(set_cell_size(label, 20), total=None, start=False))

        def worker(index: int, song: dict):
            task = tasks[index]
            progress.start_task(task)
            state = {"bytes": 0, "total": None}

            def report(delta: int) -> None:
                state["bytes"] += delta
                progress.update(task, advance=delta)

            def reset() -> None:
                state["bytes"] = 0
                progress.reset(task, total=None, completed=0)
                progress.start_task(task)

            def on_total(total: int) -> None:
                state["total"] = total
                if total:
                    progress.update(task, total=total)

            ok, message = download_song(song, folder, report, reset, on_total)
            if ok:
                if state["total"] is None:
                    progress.update(task, total=state["bytes"] or 1)
                progress.update(task, completed=progress.tasks[index].total or state["bytes"])
            else:
                progress.stop_task(task)
            return song, ok, message

        def safe_worker(index: int, song: dict):
            """线程里出了预料之外的错，也不能把整个批次带崩。"""
            try:
                return worker(index, song)
            except Exception as exc:
                progress.stop_task(tasks[index])
                return song, False, f"意外错误：{exc}"

        workers = max(1, min(CONFIG.threads, len(songs)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(safe_worker, i, song) for i, song in enumerate(songs)]
            for future in as_completed(futures):
                results.append(future.result())

    return results


def report_results(results, folder: str) -> None:
    ok_count = sum(1 for _, ok, _ in results if ok)
    failures = [(song, msg) for song, ok, msg in results if not ok]

    line = Text()
    line.append("下载结束：", style="bold")
    line.append(f"成功 {ok_count}", style=OK)
    line.append(f" / 共 {len(results)}", style=MUTED)
    if failures:
        line.append(f"，失败 {len(failures)}", style=ERR)
    console.print(Panel(line, border_style=OK if not failures else ERR, padding=(0, 2)))

    if failures:
        # 失败表的歌曲列同样按内容算宽度，避免长短不一撑歪
        labels = [f"{song['name']}-{song['artists']}" for song, _ in failures]
        song_w = min(40, max(14, max(cell_len(x) for x in labels)))
        # 原因列剩下的宽度全给它，长错误信息可以折行
        reason_w = max(12, table_budget(2) - song_w)
        table = Table(
            box=ROUNDED,
            expand=False,
            border_style=ERR,
            header_style=f"bold {ERR}",
            pad_edge=False,
        )
        table.add_column("歌曲", width=song_w, overflow="crop", no_wrap=True)
        table.add_column("原因", width=reason_w, overflow="fold")
        for song, message in failures:
            table.add_row(clip(f"{song['name']}-{song['artists']}", song_w), message)
        console.print(table)

    console.print(f"[{MUTED}]文件都在：{folder}[/]\n")


# ---------------------------------------------------------------------------
# 菜单
# ---------------------------------------------------------------------------

MENU_ITEMS = (
    ("[1]", "按歌曲名称下载"),
    ("[2]", "按歌手名称下载"),
    ("[3]", "设置多线程下载数量"),
    ("[4]", "设置结果展示数量上限"),
    ("[5]", "在线播放"),
    ("[0]", "退出"),
)


def show_menu() -> None:
    """打印数字菜单，保持跟 IP 查询工具一样的对齐风格。"""
    pad = " " * 2
    for key, label in MENU_ITEMS:
        console.print(f"{pad}[{ACCENT}]{key}[/{ACCENT}] {label}")
    console.print()


def ask_int(prompt: str, low: int, high: int, current: int) -> int:
    """反复问，直到拿到范围内的整数。"""
    while True:
        raw = Prompt.ask(prompt, default=str(current)).strip()
        if not raw.isdigit():
            console.print(f"[{ERR}]得填整数[/]")
            continue
        value = int(raw)
        if not (low <= value <= high):
            console.print(f"[{ERR}]超出范围了，只能填 {low}-{high}[/]")
            continue
        return value


def set_threads() -> None:
    """菜单 [3]：设置多线程下载数量。"""
    console.print(f"[{MUTED}]当前线程数：{CONFIG.threads}[/]")
    value = ask_int(
        f"[{ACCENT}]要几个线程（1-{CONFIG.max_threads}）[/{ACCENT}]",
        1,
        CONFIG.max_threads,
        CONFIG.threads,
    )
    CONFIG.threads = value
    console.print(f"[{OK}]好了，线程数改成 {CONFIG.threads}[/]\n")


def set_display_limit() -> None:
    """菜单 [4]：设置结果展示数量上限。

    这个只管"最多展示多少条"，跟下载流程里那项"这次显示多少首"互不影响，
    两边各管各的。实际结果比上限少，就按实际数量展示，不报错。
    """
    console.print(f"[{MUTED}]当前展示上限：{CONFIG.display_limit}[/]")
    value = ask_int(
        f"[{ACCENT}]最多展示多少条[/{ACCENT}]",
        1,
        100000,
        CONFIG.display_limit,
    )
    CONFIG.display_limit = value
    console.print(f"[{OK}]好了，展示上限改成 {CONFIG.display_limit}[/]\n")


# ---------------------------------------------------------------------------
# 下载流程
# ---------------------------------------------------------------------------


def ask_limit() -> int:
    """下载流程里问"这次显示多少首"，跟全局展示上限各管各的。

    上限跟着 CONFIG.display_limit 走：默认 100 就是 1-100，
    在菜单 [4] 里把上限改成 1000，这里就变成 1-1000。
    不管怎样这一项都会单独问一次，跟菜单里的全局设置不冲突。
    """
    raw = Prompt.ask(f"显示多少首（1-{CONFIG.display_limit}）", default="20")
    try:
        return max(1, min(CONFIG.display_limit, int(raw)))
    except ValueError:
        return 20


def confirm_download() -> bool:
    choice = Prompt.ask(
        f"[{ACCENT}]下载吗？[/{ACCENT}]",
        choices=["y", "n"],
        default="y",
        case_sensitive=False,
    )
    return choice != "n"


def select_songs(songs: list[dict], folder: str) -> None:
    """选编号 -> 下载 -> 汇报结果。搜索和歌手两条路都走这里。"""
    raw = Prompt.ask("编号（空格分隔，all 全选）").strip()
    indexes, problems = parse_selection(raw, len(songs))
    for problem in problems:
        console.print(f"[{WARN}]{problem}，已跳过[/]")
    if not indexes:
        console.print(f"[{ERR}]没选中歌[/]\n")
        return

    picked = [songs[i] for i in indexes]
    results = run_downloads(picked, folder)
    report_results(results, folder)


def download_by_song(folder: str) -> None:
    """菜单 [1]：按歌曲名称下载。"""
    keyword = Prompt.ask(f"[{ACCENT}]歌名[/{ACCENT}]（输入 q 返回）").strip()
    if not keyword:
        console.print(f"[{ERR}]歌名不能空[/]\n")
        return
    if keyword.lower() in {"q", "quit", "exit"}:
        return

    limit = ask_limit()
    try:
        with console.status(f"[{ACCENT}]正在搜…", spinner="dots"):
            songs = search_songs(keyword, min(limit, CONFIG.display_limit))
    except SearchError as exc:
        console.print(f"[{ERR}]搜索失败：{exc}[/]\n")
        return

    if not songs:
        console.print(f"[{ERR}]没搜到，换个词再试[/]\n")
        return

    console.print(f"搜到 [bold]{len(songs)}[/bold] 首：")
    show_table(songs)

    if not confirm_download():
        console.print("")
        return

    select_songs(songs, folder)


def download_by_artist(folder: str) -> None:
    """菜单 [2]：按歌手名称下载。

    先搜出歌手让人挑一个，再拉这个歌手的歌单，剩下的走同一条下载流程。
    """
    keyword = Prompt.ask(f"[{ACCENT}]歌手名[/{ACCENT}]（输入 q 返回）").strip()
    if not keyword:
        console.print(f"[{ERR}]歌手名不能空[/]\n")
        return
    if keyword.lower() in {"q", "quit", "exit"}:
        return

    try:
        with console.status(f"[{ACCENT}]正在找歌手…", spinner="dots"):
            artists = search_artists(keyword)
    except SearchError as exc:
        console.print(f"[{ERR}]搜索失败：{exc}[/]\n")
        return

    if not artists:
        console.print(f"[{ERR}]没找到这个歌手，换个名字再试[/]\n")
        return

    console.print(f"找到 [bold]{len(artists)}[/bold] 位歌手：")
    show_artists(artists)

    raw = Prompt.ask("选哪位（序号，输入 q 返回）").strip()
    if raw.lower() in {"q", "quit", "exit"}:
        return
    if not raw.isdigit() or not (1 <= int(raw) <= len(artists)):
        console.print(f"[{ERR}]序号不对[/]\n")
        return

    artist = artists[int(raw) - 1]

    # 和歌名搜索一样，先问这次要多少首
    limit = ask_limit()

    try:
        with console.status(f"[{ACCENT}]正在拉歌单…", spinner="dots"):
            songs = artist_songs(artist["id"], min(limit, CONFIG.display_limit))
    except SearchError as exc:
        console.print(f"[{ERR}]拉歌单失败：{exc}[/]\n")
        return

    if not songs:
        console.print(f"[{ERR}]这位歌手没取到歌[/]\n")
        return

    console.print(f"[bold]{artist['name']}[/bold] 的歌，共 [bold]{len(songs)}[/bold] 首：")
    show_table(songs)

    if not confirm_download():
        console.print("")
        return

    select_songs(songs, folder)


# ---------------------------------------------------------------------------
# 在线播放
# ---------------------------------------------------------------------------

PLAY_MENU_ITEMS = (
    ("[1]", "按歌手搜索"),
    ("[2]", "按歌名搜索"),
    ("[0]", "退出"),
)


def show_play_menu() -> None:
    """在线播放的次级菜单，排版跟主菜单保持一致。"""
    pad = " " * 2
    for key, label in PLAY_MENU_ITEMS:
        console.print(f"{pad}[{ACCENT}]{key}[/{ACCENT}] {label}")
    console.print()


def ask_one_index(prompt: str, count: int) -> int | None:
    """播放只放一首，所以只收一个序号；输入 q 返回 None。"""
    while True:
        raw = Prompt.ask(prompt).strip()
        if raw.lower() in {"q", "quit", "exit"}:
            return None
        if not raw.isdigit():
            console.print(f"[{ERR}]得填数字，或者输入 q 返回[/]")
            continue
        num = int(raw)
        if not 1 <= num <= count:
            console.print(f"[{ERR}]超出范围了，只能填 1-{count}[/]")
            continue
        return num - 1


# 在线播放的临时目录，路径跟着 pick_folder() 走，不单独加配置项
PLAY_TMP_NAME = ".play_tmp"
PLAY_TMP_DIR = ""


def init_play_tmp(folder: str) -> None:
    """程序启动时建立临时目录。

    放在下载目录底下，用 pick_folder() 已经定好的 folder，路径规则不另起一套。
    顺手把上次异常退出留下的旧目录清掉，避免越攒越多。
    """
    global PLAY_TMP_DIR
    PLAY_TMP_DIR = os.path.join(folder, PLAY_TMP_NAME)
    if os.path.isdir(PLAY_TMP_DIR):
        shutil.rmtree(PLAY_TMP_DIR, ignore_errors=True)
    os.makedirs(PLAY_TMP_DIR, exist_ok=True)


def clear_play_tmp() -> None:
    """只清空临时目录里的文件，目录本身留着。"""
    if not PLAY_TMP_DIR or not os.path.isdir(PLAY_TMP_DIR):
        return
    for name in os.listdir(PLAY_TMP_DIR):
        path = os.path.join(PLAY_TMP_DIR, name)
        try:
            if os.path.isdir(path):
                shutil.rmtree(path, ignore_errors=True)
            else:
                os.remove(path)
        except OSError:
            pass


def close_play_tmp() -> None:
    """整个删掉临时目录，退出时和 atexit 都会调。"""
    global PLAY_TMP_DIR
    if PLAY_TMP_DIR and os.path.isdir(PLAY_TMP_DIR):
        shutil.rmtree(PLAY_TMP_DIR, ignore_errors=True)
    PLAY_TMP_DIR = ""


# 兜底：Ctrl+C、未捕获异常这类退出，解释器正常收尾时也会清理
atexit.register(close_play_tmp)

# 点控制台右上角的 X 属于 CTRL_CLOSE_EVENT，Windows 是直接杀进程，
# atexit 和 finally 都来不及跑。挂一个控制台事件钩子，关窗前先把目录删掉。
if sys.platform == "win32":
    try:
        import ctypes
        from ctypes import wintypes

        @ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.DWORD)
        def _on_console_ctrl(ctrl_type: int) -> bool:
            # 0 Ctrl+C / 1 Ctrl+Break / 2 点X关窗 / 5 注销 / 6 关机
            if ctrl_type in (0, 1, 2, 5, 6):
                close_play_tmp()
            return False  # 交回系统默认处理，该关还是得关

        ctypes.windll.kernel32.SetConsoleCtrlHandler(_on_console_ctrl, True)
    except Exception:
        pass


def download_for_play(song: dict) -> str | None:
    """把一首歌下到临时目录，返回文件路径。

    直接复用下载那套 resolve_source + 分段下载，风格和进度条都一致；
    只有落点换成临时目录，不写进用户的正式下载文件夹。
    """
    if not PLAY_TMP_DIR:
        console.print(f"[{ERR}]临时目录还没准备好[/]")
        return None
    os.makedirs(PLAY_TMP_DIR, exist_ok=True)

    # 只留当前这首，上一首的文件先删掉，省得临时目录越堆越大
    clear_play_tmp()

    label = f"{song['name']}-{song['artists']}"
    dest = unique_path(PLAY_TMP_DIR, label)

    with Progress(
        TextColumn("[bold]{task.description}"),
        BarColumn(bar_width=18, complete_style=ACCENT, finished_style=OK, pulse_style=ACCENT_SOFT),
        DownloadColumn(binary_units=True),
        TransferSpeedColumn(),
        TextColumn("{task.percentage:>3.0f}%"),
        TimeRemainingColumn(),
        console=console,
    ) as progress:
        task = progress.add_task(set_cell_size(label, 20), total=None, start=False)
        state = {"bytes": 0}

        def report(delta: int) -> None:
            state["bytes"] += delta
            progress.update(task, advance=delta)

        def reset() -> None:
            state["bytes"] = 0
            progress.reset(task, total=None, completed=0)
            progress.start_task(task)

        def on_total(total: int) -> None:
            if total:
                progress.update(task, total=total)

        ok, message = download_song(song, PLAY_TMP_DIR, report, reset, on_total)
        if not ok:
            console.print(f"[{ERR}]下载失败：{message}[/]\n")
            return None

    # download_song 成功时回的是文件名，拼回绝对路径交给播放器
    path = os.path.join(PLAY_TMP_DIR, message)
    if not os.path.isfile(path):
        console.print(f"[{ERR}]文件没找到：{path}[/]\n")
        return None
    return path


def launch_player(path: str) -> bool:
    """把本地文件路径交给系统播放器。

    优先显式调 wmplayer.exe；没装 WMP 就退回系统默认关联程序。
    返回是否成功把任务交出去。
    """
    wmp = next((p for p in WMP_PATHS if p and os.path.isfile(p)), "")
    if wmp:
        try:
            # 不用 shell=True，路径带空格或 & 都不会被拆
            subprocess.Popen([wmp, path])
            return True
        except OSError as exc:
            console.print(f"[{WARN}]WMP 没起来：{exc}，改用默认播放器[/]")
    try:
        if hasattr(os, "startfile"):
            os.startfile(path)  # type: ignore[attr-defined]
        else:
            webbrowser.open(path)
        return True
    except OSError as exc:
        console.print(f"[{ERR}]打不开播放器：{exc}[/]")
        return False


def play_song(song: dict) -> None:
    """先把歌下到临时目录，再从本地文件播放。"""
    path = download_for_play(song)
    if path is None:
        return

    label = f"{song['name']}-{song['artists']}"
    console.print(f"下载完成，正在播放：[bold]{clip(label, 50)}[/bold]")
    if song["vip"]:
        console.print(f"[{WARN}]这首标了 VIP，能不能放要看播放器那边的登录状态[/]")

    if launch_player(path):
        console.print(f"[{MUTED}]文件在临时目录，退出程序会自动删掉[/]\n")


def play_by_song() -> None:
    """在线播放菜单 [2]：按歌名搜，挑一首放。"""
    keyword = Prompt.ask(f"[{ACCENT}]歌名[/{ACCENT}]（输入 q 返回）").strip()
    if not keyword:
        console.print(f"[{ERR}]歌名不能空[/]\n")
        return
    if keyword.lower() in {"q", "quit", "exit"}:
        return

    limit = ask_limit()
    try:
        with console.status(f"[{ACCENT}]正在搜…", spinner="dots"):
            songs = search_songs(keyword, min(limit, CONFIG.display_limit))
    except SearchError as exc:
        console.print(f"[{ERR}]搜索失败：{exc}[/]\n")
        return
    if not songs:
        console.print(f"[{ERR}]没搜到，换个词再试[/]\n")
        return

    console.print(f"搜到 [bold]{len(songs)}[/bold] 首：")
    show_table(songs)
    idx = ask_one_index("放哪首（序号，输入 q 返回）", len(songs))
    if idx is not None:
        play_song(songs[idx])


def play_by_artist() -> None:
    """在线播放菜单 [1]：按歌手搜，先选歌手再挑歌。"""
    keyword = Prompt.ask(f"[{ACCENT}]歌手名[/{ACCENT}]（输入 q 返回）").strip()
    if not keyword:
        console.print(f"[{ERR}]歌手名不能空[/]\n")
        return
    if keyword.lower() in {"q", "quit", "exit"}:
        return

    try:
        with console.status(f"[{ACCENT}]正在找歌手…", spinner="dots"):
            artists = search_artists(keyword)
    except SearchError as exc:
        console.print(f"[{ERR}]搜索失败：{exc}[/]\n")
        return
    if not artists:
        console.print(f"[{ERR}]没找到这个歌手，换个名字再试[/]\n")
        return

    console.print(f"找到 [bold]{len(artists)}[/bold] 位歌手：")
    show_artists(artists)
    raw = Prompt.ask("选哪位（序号，输入 q 返回）").strip()
    if raw.lower() in {"q", "quit", "exit"}:
        return
    if not raw.isdigit() or not 1 <= int(raw) <= len(artists):
        console.print(f"[{ERR}]序号不对[/]\n")
        return
    artist = artists[int(raw) - 1]

    limit = ask_limit()
    try:
        with console.status(f"[{ACCENT}]正在拉歌单…", spinner="dots"):
            songs = artist_songs(artist["id"], min(limit, CONFIG.display_limit))
    except SearchError as exc:
        console.print(f"[{ERR}]拉歌单失败：{exc}[/]\n")
        return
    if not songs:
        console.print(f"[{ERR}]这位歌手没取到歌[/]\n")
        return

    console.print(f"[bold]{artist['name']}[/bold] 的歌，共 [bold]{len(songs)}[/bold] 首：")
    show_table(songs)
    idx = ask_one_index("放哪首（序号，输入 q 返回）", len(songs))
    if idx is not None:
        play_song(songs[idx])


def online_play() -> None:
    """菜单 [5]：进入在线播放的次级菜单，播完一首回到这里接着选。"""
    while True:
        show_play_menu()
        choice = Prompt.ask(f"[{ACCENT}]请选择[/{ACCENT}]").strip()
        if choice == "1":
            play_by_artist()
        elif choice == "2":
            play_by_song()
        elif choice == "0":
            return
        else:
            console.print(f"[{ERR}]没有 {choice} 这个选项[/]\n")


def main() -> None:
    print_banner()

    folder = pick_folder()
    os.makedirs(folder, exist_ok=True)
    init_play_tmp(folder)
    console.print(f"保存目录：[bold]{folder}[/bold]\n")

    while True:
        show_menu()
        # 提示语里别带冒号，Prompt.ask 自己会补一个，不然会变成"请选择功能：:"
        choice = Prompt.ask(f"[{ACCENT}]请选择功能[/{ACCENT}]").strip()

        if choice == "1":
            download_by_song(folder)
        elif choice == "2":
            download_by_artist(folder)
        elif choice == "3":
            set_threads()
        elif choice == "4":
            set_display_limit()
        elif choice == "5":
            online_play()
        elif choice == "0":
            close_play_tmp()
            console.print("再见。")
            break
        else:
            console.print(f"[{ERR}]没有 {choice} 这个选项[/]\n")


if __name__ == "__main__":
    main()
