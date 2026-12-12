import requests
import os
from urllib.parse import quote
import tkinter as tk
from tkinter import filedialog
from concurrent.futures import ThreadPoolExecutor, as_completed
from rich.console import Console
from rich.table import Table
from rich.box import ROUNDED
from rich.panel import Panel
from rich.progress import Progress, BarColumn, TextColumn, TimeRemainingColumn, DownloadColumn, TransferSpeedColumn
from rich.prompt import Prompt
import sys

# 修复windows终端编码
sys.stdout.reconfigure(encoding="utf-8")
sys.stderr.reconfigure(encoding="utf-8")
os.environ["PYTHONIOENCODING"] = "utf-8"

# ---------------- 果冻清新主题配色 ----------------
MAIN = "#FFB3A7"
LIGHT = "#FFD8C7"
BG1 = "#FFF9F2"
BG2 = "#FFF1E6"
TEXT = "#6B5B4F"
GREEN_OK = "#7FA686"
BLUE_ID = "#7C9FB8"
RED_ERR = "#E87575"
YELLOW_WARN = "#E2B868"

console = Console()

# ---------------- 文件夹选择弹窗 ----------------
console.print(Panel("[bold]🎵 音乐下载器[/bold]", border_style=MAIN, style=f"on #0f0f23", width=65))
root = tk.Tk()
root.withdraw()
save_dir = filedialog.askdirectory(title="选择歌曲保存目录")
if not save_dir:
    save_dir = "music_download"
    console.print(f"[dim {MAIN}]你取消选择目录，默认使用 music_download 文件夹[/dim {MAIN}]")
if not os.path.exists(save_dir):
    os.makedirs(save_dir)
console.print(f"[bold {GREEN_OK}]✅ 当前保存目录：{save_dir}[/bold {GREEN_OK}]\n")

BASE_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Referer": "https://music.163.com/",
    "Origin": "https://music.163.com",
    "Accept-Language": "zh-CN,zh;q=0.9"
}

def clean_filename(filename):
    """清理文件名非法字符"""
    invalid_chars = r'\/:*?"<>|'
    for c in invalid_chars:
        filename = filename.replace(c, "_")
    return filename.strip()

def get_unique_filepath(base_name, save_path):
    """自动处理重名，返回不重复的完整路径：xxx(1).mp3、xxx(2).mp3"""
    base_clean = clean_filename(base_name)
    ext = ".mp3"
    candidate = os.path.join(save_path, f"{base_clean}{ext}")
    idx = 1
    while os.path.exists(candidate):
        candidate = os.path.join(save_path, f"{base_clean}({idx}){ext}")
        idx += 1
    return candidate

def download_single(song, progress, task_map):
    song_id = song["id"]
    song_title = song.get("name", "未知歌曲")
    ar_list = song.get("ar", [])
    artist = ar_list[0].get("name", "未知歌手") if ar_list else "未知歌手"
    file_base = f"{song_title}-{artist}"
    full_save_path = get_unique_filepath(file_base, save_dir)
    down_url = f"https://music.163.com/song/media/outer/url?id={song_id}.mp3"
    max_retry = 3
    task = task_map[song_id]

    for retry_times in range(max_retry):
        try:
            resp = requests.get(down_url, headers=BASE_HEADERS, timeout=15, allow_redirects=True)
            song_url = resp.url
        except Exception as e:
            if retry_times < max_retry -1:
                continue
            console.print(f"[bold {RED_ERR}]\n【{song_title}-{artist}】获取链接失败：{e}[/bold {RED_ERR}]")
            return False
        if resp.status_code != 200 or "copyright" in song_url or "license" in song_url:
            console.print(f"[bold {RED_ERR}]\n【{song_title}-{artist}】下载阶段触发版权拦截，无法下载[/bold {RED_ERR}]")
            return False

        try:
            with requests.get(song_url, headers=BASE_HEADERS, stream=True, timeout=30) as dl_resp:
                total_size = int(dl_resp.headers.get("content-length", 0))
                # 启动进度任务
                progress.start_task(task)
                if total_size > 0:
                    progress.update(task, total=total_size)
                else:
                    progress.update(task, description=f"[bold {MAIN}]下载 {song_title} [未知大小][/bold {MAIN}]")
                chunk_size = 1024 * 8
                with open(full_save_path, "wb") as f:
                    for chunk in dl_resp.iter_content(chunk_size=chunk_size):
                        if chunk:
                            f.write(chunk)
                            progress.update(task, advance=len(chunk))
            console.print(f"[bold {GREEN_OK}]\n✅ {os.path.basename(full_save_path)} 下载完成[/bold {GREEN_OK}]")
            return True
        except Exception as e:
            if retry_times < max_retry - 1:
                console.print(f"[bold {YELLOW_WARN}]\n⚠️ {os.path.basename(full_save_path)} 下载中断，正在重试 {retry_times+1}/{max_retry}[/bold {YELLOW_WARN}]")
                continue
            console.print(f"[bold {RED_ERR}]\n❌ {os.path.basename(full_save_path)} 多次重试失败: {str(e)}[/bold {RED_ERR}]")
            return False
    return False

if __name__ == "__main__":
    console.print(Panel("[bold]【该程序由浩然出品】[/bold]\n[dim]仅供学习，不得做商业用途不可传播[/dim]", style=f"{LIGHT} on #19162b", border_style=MAIN, width=55))
    console.print("-"*50, style=MAIN)

    while True:
        name = Prompt.ask(f"[{MAIN}]请输入歌曲的名称[/{MAIN}]")
        if name.strip() == "":
            console.print(f"[bold {RED_ERR}]歌曲名不能为空！[/bold {RED_ERR}]\n")
            continue

        show_count = 20
        input_str = Prompt.ask(f"[{MAIN}]请输入需要展示歌曲数量（直接回车默认20，最大100）[/{MAIN}]", default="")
        if input_str != "":
            try:
                show_count = int(input_str)
            except ValueError:
                console.print(f"[bold {RED_ERR}]输入无效，使用默认20首[/bold {RED_ERR}]")
                show_count = 20

        if show_count > 100:
            show_count = 100
            console.print(f"[bold {YELLOW_WARN}]数量超过上限，自动限制为100首[/bold {YELLOW_WARN}]")
        elif show_count <= 0:
            show_count = 20
            console.print(f"[bold {YELLOW_WARN}]输入不能小于等于0，默认20首[/bold {YELLOW_WARN}]")

        search_url = f"https://music.163.com/api/search/get/web?csrf_token=&hlpretag=&hlposttag=&s={quote(name)}&type=1&offset=0&total=true&limit={show_count}"
        try:
            resp = requests.get(search_url, headers=BASE_HEADERS, timeout=10)
            res_data = resp.json()
        except Exception as e:
            console.print(f"[bold {RED_ERR}]搜索请求失败！{str(e)}[/bold {RED_ERR}]\n")
            continue
        song_list = res_data.get("result", {}).get("songs", [])
        if not song_list:
            console.print(f"[bold {RED_ERR}]没有搜到相关歌曲！[/bold {RED_ERR}]\n")
            continue

        valid_song_list = song_list
        console.print(f"\n[bold {MAIN}]==== 搜到歌曲一共 {len(valid_song_list)} 首 ====[/bold {MAIN}]")

        # ===== Rich果冻小清新表格 =====
        table = Table(
            title="[bold #FFB3A7]🎵 搜索结果列表[/bold #FFB3A7]",
            box=ROUNDED,
            show_header=True,
            show_edge=True,
            border_style=LIGHT,
            header_style="bold #5B4B3A on #FFE4D6",
            row_styles=[BG1, BG2],
            expand=False,
        )
        table.add_column("编号", justify="center", style="bold #FF9A76", width=6, no_wrap=True)
        table.add_column("歌曲名称", justify="left", style=TEXT, width=28, overflow="ellipsis", no_wrap=True)
        table.add_column("歌手", justify="left", style=GREEN_OK, width=14, overflow="ellipsis", no_wrap=True)
        table.add_column("SongID", justify="center", style=BLUE_ID, width=14, no_wrap=True)

        for list_idx, song in enumerate(valid_song_list):
            song_name = song.get("name", "未知歌曲")
            ar_info = song.get("ar", [])
            art_name = ar_info[0].get("name", "未知歌手") if ar_info else "未知歌手"
            sid = song.get("id", "")
            table.add_row(str(list_idx + 1), song_name, art_name, str(sid))
        console.print(table)

        choose = Prompt.ask(f"\n[{MAIN}]列表中有你想要下载的歌曲吗？(y=下载 / n=重新搜索)[/{MAIN}]", default="y")
        choose = choose.strip().lower()
        if choose == "n":
            console.print(f"\n[bold {MAIN}]==== 返回重新搜索 ====[/bold {MAIN}]\n")
            continue

        console.print(f"\n[bold {MAIN}]👉 输入编号：单首直接输数字，多首空格隔开(例：1 2 3)，输入 all 全选[/bold {MAIN}]")
        raw_input_text = Prompt.ask(f"[{MAIN}]编号[/{MAIN}]").strip().lower()
        select_indexes = []
        if raw_input_text == "all":
            select_indexes = list(range(len(valid_song_list)))
        else:
            parts = raw_input_text.split()
            for p in parts:
                try:
                    num = int(p)
                    if 1 <= num <= len(valid_song_list):
                        select_indexes.append(num - 1)
                    else:
                        console.print(f"[bold {RED_ERR}]编号 {num} 超出范围，跳过[/bold {RED_ERR}]")
                except ValueError:
                    console.print(f"[bold {RED_ERR}][{p}] 不是有效数字，跳过[/bold {RED_ERR}]")
        if not select_indexes:
            console.print(f"[bold {RED_ERR}]没有选中任何有效歌曲，回到搜索[/bold {RED_ERR}]\n")
            continue
        task_list = [valid_song_list[i] for i in select_indexes]
        console.print(f"\n[bold {GREEN_OK}]开启多线程下载，任务总数：{len(task_list)}[/bold {GREEN_OK}]")

        success_count = 0
        with Progress(
            TextColumn("[bold {task.description}]", style=MAIN),
            BarColumn(bar_width=32, complete_style=MAIN, finished_style="#ff9c82"),
            DownloadColumn(binary_units=True),
            TransferSpeedColumn(),
            TextColumn("[progress.percentage]{task.percentage:>3.0f}%"),
            TimeRemainingColumn(),
            console=console
        ) as progress:
            task_map = {}
            for s in task_list:
                tid = s["id"]
                t = progress.add_task(f"下载 {s['name']}", start=False)
                task_map[tid] = t
            download_pool = ThreadPoolExecutor(max_workers=6)
            future_map = {download_pool.submit(download_single, s, progress, task_map): s for s in task_list}
            for f in as_completed(future_map):
                ok = f.result()
                if ok:
                    success_count += 1
            download_pool.shutdown(wait=True)

        console.print(Panel(f"✅ 下载结束！成功：{success_count}/{len(task_list)}", style=f"bold {GREEN_OK}", border_style=GREEN_OK, width=50))
        console.print("\n")
