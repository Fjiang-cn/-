import requests
import os
from urllib.parse import quote
from colorama import init, Fore
import tkinter as tk
from tkinter import filedialog
from concurrent.futures import ThreadPoolExecutor, as_completed
from rich.console import Console
from rich.table import Table
from rich.box import ROUNDED
from tqdm import tqdm

init(autoreset=True)
console = Console()
import sys
# 修复windows终端编码问题，解决ascii编码报错
sys.stdout.reconfigure(encoding="utf-8")
sys.stderr.reconfigure(encoding="utf-8")
os.environ["PYTHONIOENCODING"] = "utf-8"

# ---------------- 文件夹选择弹窗 ----------------
print(Fore.GREEN + "请在弹出的窗口选择歌曲保存文件夹！")
root = tk.Tk()
root.withdraw()
save_dir = filedialog.askdirectory(title="选择歌曲保存目录")
if not save_dir:
    save_dir = "music_download"
    print(Fore.GREEN + "你取消选择目录，默认使用 music_download 文件夹")
if not os.path.exists(save_dir):
    os.makedirs(save_dir)
print(Fore.GREEN + f"✅ 当前保存目录：{save_dir}\n")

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

def download_single(song):
    song_id = song["id"]
    song_title = song.get("name", "未知歌曲")
    ar_list = song.get("ar", [])
    artist = ar_list[0].get("name", "未知歌手") if ar_list else "未知歌手"
    file_base = f"{song_title}-{artist}"
    full_save_path = get_unique_filepath(file_base, save_dir)
    down_url = f"https://music.163.com/song/media/outer/url?id={song_id}.mp3"
    max_retry = 3
    for retry_times in range(max_retry):
        try:
            resp = requests.get(down_url, headers=BASE_HEADERS, timeout=15, allow_redirects=True)
            song_url = resp.url
        except Exception as e:
            if retry_times < max_retry -1:
                continue
            print(Fore.RED + f"\n【{song_title}-{artist}】获取链接失败：{e}")
            return False
        if resp.status_code != 200 or "copyright" in song_url or "license" in song_url:
            print(Fore.RED + f"\n【{song_title}-{artist}】下载阶段触发版权拦截，无法下载")
            return False
        print(Fore.GREEN + f"\n开始下载：{os.path.basename(full_save_path)}")
        try:
            with requests.get(song_url, headers=BASE_HEADERS, stream=True, timeout=30) as dl_resp:
                total_size = int(dl_resp.headers.get("content-length", 0))
                chunk_size = 1024 * 8
                with open(full_save_path, "wb") as f, tqdm(
                    desc=f"[下载]",
                    total=total_size,
                    unit="B",
                    unit_scale=True,
                    unit_divisor=1024,
                    colour="#FFB3A7"
                ) as bar:
                    for chunk in dl_resp.iter_content(chunk_size=chunk_size):
                        if chunk:
                            f.write(chunk)
                            bar.update(len(chunk))
            print(Fore.GREEN + f"\n✅ {os.path.basename(full_save_path)} 下载完成")
            return True
        except Exception as e:
            if retry_times < max_retry - 1:
                print(Fore.YELLOW + f"\n⚠️ {os.path.basename(full_save_path)} 下载中断，正在重试 {retry_times+1}/{max_retry}")
                continue
            print(Fore.RED + f"\n❌ {os.path.basename(full_save_path)} 多次重试失败: {str(e)}")
            return False
    return False

if __name__ == "__main__":
    print(Fore.GREEN + "【该程序由浩然出品】")
    print(Fore.GREEN + "【仅供学习，不得做商业用途不可传播】\n")
    while True:
        name = input('请输入歌曲的名称:')
        if name.strip() == "":
            print("歌曲名不能为空！\n")
            continue

        # ==========修改点1：回车直接默认20首==========
        show_count = 20
        while True:
            input_str = input("请输入需要展示歌曲数量（直接回车默认20，最大100）：").strip()
            if input_str == "":
                break
            try:
                show_count = int(input_str)
                break
            except ValueError:
                print("输入无效，请输入数字！")

        if show_count > 100:
            show_count = 100
            print(f"数量超过上限，自动限制为100首")
        elif show_count <= 0:
            show_count = 20
            print("输入不能小于等于0，默认20首")

        search_url = f"https://music.163.com/api/search/get/web?csrf_token=&hlpretag=&hlposttag=&s={quote(name)}&type=1&offset=0&total=true&limit={show_count}"
        try:
            resp = requests.get(search_url, headers=BASE_HEADERS, timeout=10)
            res_data = resp.json()
        except Exception as e:
            print(Fore.RED + f"搜索请求失败！{str(e)}\n")
            continue
        song_list = res_data.get("result", {}).get("songs", [])
        if not song_list:
            print("没有搜到相关歌曲！\n")
            continue

        valid_song_list = song_list
        print(f"\n==== 搜到歌曲一共 {len(valid_song_list)} 首 ====")

        # ===== Rich果冻小清新表格 =====
        table = Table(
            title="[bold #FFB3A7]🎵 搜索结果列表[/bold #FFB3A7]",
            box=ROUNDED,
            show_header=True,
            show_edge=True,
            border_style="#FFD8C7",
            header_style="bold #5B4B3A on #FFE4D6",
            row_styles=["#FFF9F2", "#FFF1E6"],
            expand=False,
        )
        table.add_column(
            "编号",
            justify="center",
            style="bold #FF9A76",
            width=6,
            no_wrap=True
        )
        table.add_column(
            "歌曲名称",
            justify="left",
            style="#6B5B4F",
            width=28,
            overflow="ellipsis",
            no_wrap=True
        )
        table.add_column(
            "歌手",
            justify="left",
            style="#7FA686",
            width=14,
            overflow="ellipsis",
            no_wrap=True
        )
        table.add_column(
            "SongID",
            justify="center",
            style="#7C9FB8",
            width=14,
            no_wrap=True
        )

        for list_idx, song in enumerate(valid_song_list):
            song_name = song.get("name", "未知歌曲")
            ar_info = song.get("ar", [])
            art_name = ar_info[0].get("name", "未知歌手") if ar_info else "未知歌手"
            sid = song.get("id", "")
            table.add_row(str(list_idx + 1), song_name, art_name, str(sid))
        console.print(table)

        # ==========修改点2：直接回车默认y，进入选择编号==========
        while True:
            choose = input("\n列表中有你想要下载的歌曲吗？(y=下载 / n=重新搜索，直接回车默认y): ").strip().lower()
            if choose == "":
                choose = "y"
            if choose in ["y", "n"]:
                break
            print("输入错误，只能输入 y 或者 n！")

        if choose == "n":
            print("\n==== 返回重新搜索 ====\n")
            continue

        print(Fore.GREEN + "\n👉 输入编号：单首直接输数字，多首空格隔开(例：1 2 3)，输入 all 全选")
        raw_input_text = input("编号：").strip().lower()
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
                        print(Fore.RED + f"编号 {num} 超出范围，跳过")
                except ValueError:
                    print(Fore.RED + f"[{p}] 不是有效数字，跳过")
        if not select_indexes:
            print(Fore.RED + "没有选中任何有效歌曲，回到搜索\n")
            continue
        task_list = [valid_song_list[i] for i in select_indexes]
        print(Fore.GREEN + f"\n开启多线程下载，任务总数：{len(task_list)}")
        # 下载并发6，改用submit，单首失败不影响其他
        success_count = 0
        download_pool = ThreadPoolExecutor(max_workers=6)
        future_map = {download_pool.submit(download_single, s): s for s in task_list}
        for f in as_completed(future_map):
            ok = f.result()
            if ok:
                success_count += 1
        download_pool.shutdown(wait=True)
        print(Fore.GREEN + f"\n下载完成！成功：{success_count}/{len(task_list)}\n")
