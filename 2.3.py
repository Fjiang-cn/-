"""网易云音乐批量下载器（命令行版）

用法：
    python 2.3.py

依赖：
    pip install requests rich
"""

import math
import os
import re
import shutil
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import NamedTuple
from urllib.parse import urljoin

import requests
from requests.adapters import HTTPAdapter
from rich.box import ROUNDED
from rich.cells import set_cell_size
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

# Windows 控制台默认 GBK，emoji 和生僻字会直接抛 UnicodeEncodeError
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

console = Console()

CHUNK = 64 * 1024              # 8KB 太小，64KB 能少一半读写次数
SEGMENT_MIN = 2 * 1024 * 1024  # 不到 2MB 的歌不值得分段
SEGMENT_COUNT = 4
MAX_WORKERS = 8

OUTER_URL = "https://music.163.com/song/media/outer/url?id={sid}.mp3"
SEARCH_URL = "https://music.163.com/api/search/get/web"
REDIRECT_CODES = (301, 302, 303, 307, 308)

BASE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Referer": "https://music.163.com/",
    "Origin": "https://music.163.com",
    "Accept-Language": "zh-CN,zh;q=0.9",
}


class RangeUnsupported(Exception):
    """服务器不认 Range 请求，重试也没用。"""


# ---------------------------------------------------------------------------
# 网络
# ---------------------------------------------------------------------------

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
    """接口的字段名换过一轮（ar/artists、dt/duration、privilege/fee），都兼容一下。"""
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


def search_songs(keyword: str, limit: int) -> list[dict]:
    """搜歌。

    搜索接口这几年改过几次，单个入口不一定还能用，所以几个入口轮着试，
    哪个先出结果就用哪个。
    """
    params = {
        "s": keyword,
        "type": 1,
        "offset": 0,
        "total": True,
        "limit": limit,
        "csrf_token": "",
        "hlpretag": "",
        "hlposttag": "",
    }
    attempts = [
        ("get", SEARCH_URL, params),
        ("post", SEARCH_URL, params),
        ("get", "https://music.163.com/api/search/get", params),
    ]
    for method, url, payload in attempts:
        try:
            if method == "post":
                resp = session().post(url, data=payload, timeout=12)
            else:
                resp = session().get(url, params=payload, timeout=12)
            if resp.status_code != 200:
                continue
            songs = (resp.json().get("result") or {}).get("songs") or []
        except (requests.RequestException, ValueError):
            continue
        if songs:
            return [_normalize(s) for s in songs]
    return []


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


def show_table(songs: list[dict]) -> None:
    table = Table(
        box=ROUNDED,
        expand=False,
        border_style=ACCENT_SOFT,
        header_style=f"bold {ACCENT}",
        pad_edge=False,
    )
    table.add_column("#", justify="right", style=MUTED, width=4)
    table.add_column("歌曲", width=28, overflow="ellipsis", no_wrap=True)
    table.add_column("歌手", width=20, overflow="ellipsis", no_wrap=True, style=ACCENT_SOFT)
    table.add_column("时长", justify="right", style=MUTED, width=6)
    table.add_column("ID", justify="right", style=MUTED, width=12)

    for idx, song in enumerate(songs, 1):
        title = Text(song["name"])
        if song["vip"]:
            title.append("  VIP", style=WARN)
        table.add_row(
            str(idx),
            title,
            song["artists"],
            fmt_duration(song["duration"]),
            str(song["id"]),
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

        with ThreadPoolExecutor(max_workers=min(MAX_WORKERS, max(1, len(songs)))) as pool:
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
        table = Table(
            box=ROUNDED,
            expand=False,
            border_style=ERR,
            header_style=f"bold {ERR}",
            pad_edge=False,
        )
        table.add_column("歌曲", width=26, overflow="ellipsis", no_wrap=True)
        table.add_column("原因", overflow="fold")
        for song, message in failures:
            table.add_row(f"{song['name']}-{song['artists']}", message)
        console.print(table)

    console.print(f"[{MUTED}]文件都在：{folder}[/]\n")


# ---------------------------------------------------------------------------


def ask_limit() -> int:
    raw = Prompt.ask("显示多少首（1-100）", default="20")
    try:
        return max(1, min(100, int(raw)))
    except ValueError:
        return 20


def main() -> None:
    console.print(
        Panel(
            "网易云音乐批量下载\n搜歌、挑编号、下文件",
            title="[bold]music downloader[/bold]",
            title_align="left",
            border_style=ACCENT,
            padding=(1, 2),
        )
    )

    folder = pick_folder()
    os.makedirs(folder, exist_ok=True)
    console.print(f"保存目录：[bold]{folder}[/bold]\n")

    while True:
        keyword = Prompt.ask(f"[{ACCENT}]歌名[/{ACCENT}]（输入 q 退出）").strip()
        if keyword.lower() in {"q", "quit", "exit"}:
            console.print("再见。")
            break
        if not keyword:
            console.print(f"[{ERR}]歌名不能空[/]")
            continue

        limit = ask_limit()
        with console.status(f"[{ACCENT}]正在搜…", spinner="dots"):
            songs = search_songs(keyword, limit)

        if not songs:
            console.print(f"[{ERR}]没搜到，换个词再试[/]\n")
            continue

        console.print(f"搜到 [bold]{len(songs)}[/bold] 首：")
        show_table(songs)

        choice = Prompt.ask(
            f"[{ACCENT}]下载吗？[/{ACCENT}]",
            choices=["y", "n"],
            default="y",
            case_sensitive=False,
        )
        if choice == "n":
            console.print("")
            continue

        raw = Prompt.ask("编号（空格分隔，all 全选）").strip()
        indexes, problems = parse_selection(raw, len(songs))
        for problem in problems:
            console.print(f"[{WARN}]{problem}，已跳过[/]")
        if not indexes:
            console.print(f"[{ERR}]没选中歌[/]\n")
            continue

        picked = [songs[i] for i in indexes]
        results = run_downloads(picked, folder)
        report_results(results, folder)


if __name__ == "__main__":
    main()
