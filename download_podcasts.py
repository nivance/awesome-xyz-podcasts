#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
小宇宙播客音频下载器（免登录，基于公开网页数据）

用法：
    python download_podcasts.py                     # 按 config.json 下载
    python download_podcasts.py --dry-run           # 只列出计划下载的单集，不下载
    python download_podcasts.py --only 纵横四海    # 只处理指定播客（名称或 PID 子串，逗号分隔）
    python download_podcasts.py --latest 5          # 临时覆盖每档的“最新 N 期”
    python download_podcasts.py --config my.json    # 使用其他配置文件

配置文件 config.json（UTF-8，JSON）：
    output_dir        音频输出根目录，其下按播客名各建一个子目录存放音频
                      （相对路径以配置文件所在目录为基准）
    metadata_dir      元数据目录，每档播客输出一个 .json 和一个 .csv，统一平铺在此目录；
                      相对路径以 output_dir 为基准（默认 ./metadata 即 <output_dir>/metadata），
                      绝对路径则直接使用
    defaults          默认下载规则，可被 podcasts 里每档的配置覆盖：
        latest            每档下载最新 N 期；填 "all" 表示网页可见的全部（每档最多 15 期）
        after / before    可选，只保留该日期（含）之后 / 之前发布的单集，"YYYY-MM-DD"（北京时间）
        include / exclude 可选，标题关键词列表：include 命中任一才下；exclude 命中任一就跳过
        filename_template 文件名模板，占位符 {podcast} {date} {title} {eid} {ext}；
                          默认 {date}_{title}.{ext}（播客名已体现在目录名中）
    concurrency       同时下载的文件数（建议 2-3）
    retries           单个文件失败重试次数
    timeout           网络超时秒数
    podcasts          播客列表：name（名称）、pid（小宇宙 ID）、enabled（是否下载），
                      以及可选的 latest / after / before / include / exclude 覆盖 defaults

说明：
    * 小宇宙没有公开 API，本程序抓取公开播客页内嵌的数据，每档最多只能看到最新 15 期；
      更早的单集需要登录 App 接口，本程序不涉及。
    * 付费/私密单集（payType 非 FREE、isPrivateMedia 等）会自动跳过并计数。
    * 已完整下载的单集（文件大小与远端一致）会跳过；未下完的 .part 文件会断点续传。
    * 仅依赖 Python 3.8+ 标准库，无需安装第三方包。
"""

import argparse
import csv
import json
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
from urllib import request as urlreq
from urllib.error import HTTPError

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
PODCAST_URL = "https://www.xiaoyuzhoufm.com/podcast/%s"
EPISODE_URL = "https://www.xiaoyuzhoufm.com/episode/%s"
CST = timezone(timedelta(hours=8))
ILLEGAL_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f\x7f]')
PRINT_LOCK = threading.Lock()


def log(msg=""):
    with PRINT_LOCK:
        print(msg, flush=True)


# ----------------------------------------------------------------------------
# 抓取与解析
# ----------------------------------------------------------------------------

def http_get(url, timeout, headers=None):
    h = {"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"}
    if headers:
        h.update(headers)
    return urlreq.urlopen(urlreq.Request(url, headers=h), timeout=timeout)


def fetch_podcast(pid, timeout=30, retries=3):
    """抓取公开播客页，返回 pageProps.podcast（含最多 15 条 episodes）。"""
    url = PODCAST_URL % pid
    last_err = None
    for attempt in range(retries + 1):
        try:
            with http_get(url, timeout) as resp:
                html = resp.read().decode("utf-8", "replace")
            m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, re.S)
            if not m:
                raise RuntimeError("页面里没有 __NEXT_DATA__")
            data = json.loads(m.group(1))
            pod = (data.get("props") or {}).get("pageProps", {}).get("podcast")
            if not pod:
                raise RuntimeError("页面里没有播客数据（PID 是否正确？）")
            return pod
        except Exception as e:  # noqa: BLE001
            last_err = e
            if attempt < retries:
                time.sleep(1.5 * (attempt + 1))
    raise RuntimeError("获取播客页失败：%s" % last_err)


def parse_dt(s):
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def local_date(ep):
    dt = parse_dt(ep.get("pubDate"))
    return dt.astimezone(CST).date() if dt else None


def episode_audio(ep):
    """返回 (audio_url, mode, size, mime)。"""
    media = ep.get("media") or {}
    src = media.get("source") or {}
    url = src.get("url") or (ep.get("enclosure") or {}).get("url")
    return url, src.get("mode"), media.get("size"), media.get("mimeType")


def is_public_free(ep):
    if (ep.get("payType") or "FREE") != "FREE":
        return False
    if ep.get("isPrivateMedia"):
        return False
    if ep.get("status") not in (None, "NORMAL"):
        return False
    url, mode, _size, _mime = episode_audio(ep)
    if not url:
        return False
    if mode and mode != "PUBLIC":
        return False
    return True


# ----------------------------------------------------------------------------
# 规则筛选与文件名
# ----------------------------------------------------------------------------

def human_size(n):
    if n is None:
        return "?"
    n = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return ("%d %s" % (n, unit)) if unit == "B" else ("%.1f %s" % (n, unit))
        n /= 1024
    return "%.1f GB" % n


def clean_name(s, maxlen=None):
    s = ILLEGAL_CHARS.sub(" ", s or "")
    s = re.sub(r"\s+", " ", s).strip().rstrip(". ")
    if maxlen and len(s) > maxlen:
        s = s[:maxlen].rstrip(". ") + "..."
    return s or "untitled"


def ext_from_url(url, mime):
    path = (url or "").split("?")[0]
    ext = os.path.splitext(path)[1].lower().lstrip(".")
    if re.fullmatch(r"[a-z0-9]{2,5}", ext or ""):
        return ext
    return "m4a" if "mp4" in (mime or "") else "mp3"


def build_filename(tpl, podcast_title, ep, url, mime):
    ext = ext_from_url(url, mime)
    d = local_date(ep)
    name = tpl.format(
        podcast=clean_name(podcast_title),
        date=d.isoformat() if d else "0000-00-00",
        title=clean_name(ep.get("title") or "", maxlen=60),
        eid=ep.get("eid") or "",
        ext=ext,
    )
    if len(name) > 150:
        base, _, e = name.rpartition(".")
        name = base[:140].rstrip(". ") + "." + e
    return name


def select_episodes(pod, rules):
    """按规则筛选出要下载的单集，返回 (records, info)。records 已按发布时间从新到旧排序。"""
    eps = pod.get("episodes") or []
    valid = []
    non_public = 0
    for ep in eps:
        if is_public_free(ep):
            valid.append(ep)
        else:
            non_public += 1

    valid.sort(
        key=lambda e: parse_dt(e.get("pubDate")) or datetime.min.replace(tzinfo=timezone.utc),
        reverse=True,
    )

    after = rules.get("after")
    before = rules.get("before")
    if after:
        d0 = date.fromisoformat(after)
        valid = [e for e in valid if local_date(e) and local_date(e) >= d0]
    if before:
        d1 = date.fromisoformat(before)
        valid = [e for e in valid if local_date(e) and local_date(e) <= d1]

    inc = [k.strip().lower() for k in (rules.get("include") or []) if str(k).strip()]
    exc = [k.strip().lower() for k in (rules.get("exclude") or []) if str(k).strip()]
    if inc:
        valid = [e for e in valid if any(k in (e.get("title") or "").lower() for k in inc)]
    if exc:
        valid = [e for e in valid if not any(k in (e.get("title") or "").lower() for k in exc)]

    latest = rules.get("latest", 10)
    if isinstance(latest, str) and latest.strip().lower() == "all":
        pass
    else:
        n = int(latest)
        valid = valid[:max(0, n)]

    info = {
        "visible": len(eps),
        "non_public": non_public,
        "total": pod.get("episodeCount"),
        "selected": len(valid),
    }
    return valid, info


# ----------------------------------------------------------------------------
# 下载
# ----------------------------------------------------------------------------

def download_one(url, dest, expected_size, timeout, retries):
    """下载单个音频。返回 (status, detail)，status 为 downloaded / skipped / failed。"""
    if expected_size is not None and expected_size <= 0:
        # 部分节目在公开页上 media.size 为 0，按“未知大小”处理
        expected_size = None
    if os.path.exists(dest):
        cur = os.path.getsize(dest)
        if expected_size is None or cur == expected_size:
            return "skipped", "已存在"
        return "skipped", "已存在但大小不符(%d != %s)，未覆盖" % (cur, expected_size)

    part = dest + ".part"
    last_err = None
    for attempt in range(retries + 1):
        try:
            offset = os.path.getsize(part) if os.path.exists(part) else 0
            if expected_size is not None and offset >= expected_size and os.path.exists(part):
                os.replace(part, dest)
                return "downloaded", "续传完成"
            headers = {}
            if offset:
                headers["Range"] = "bytes=%d-" % offset
            try:
                resp = http_get(url, timeout, headers)
            except HTTPError as e:
                if e.code == 416 and offset > 0 and os.path.exists(part):
                    # 416 说明请求的起点已超出远端文件长度。若 .part 已接近声明大小，
                    # 多半是页面声明的 size 略大于实际音频（实测差 0.3~0.8 MB），直接按完整保存。
                    part_size = os.path.getsize(part)
                    if part_size > 0 and (expected_size is None or part_size >= expected_size * 0.9):
                        os.replace(part, dest)
                        return "downloaded", "远端已到末尾，按完整保存(%d 字节)" % part_size
                    os.remove(part)
                    raise IOError("HTTP 416 且续传文件不可信，已删除重试")
                raise
            with resp:
                append = offset > 0 and resp.status == 206
                if not append:
                    offset = 0
                with open(part, "ab" if append else "wb") as f:
                    while True:
                        chunk = resp.read(256 * 1024)
                        if not chunk:
                            break
                        f.write(chunk)
            size = os.path.getsize(part)
            if expected_size is not None and size != expected_size:
                raise IOError("下载不完整：%d / %d 字节" % (size, expected_size))
            os.replace(part, dest)
            return "downloaded", "%d 字节" % size
        except Exception as e:  # noqa: BLE001
            last_err = e
            if attempt < retries:
                time.sleep(1.5 * (attempt + 1))
    return "failed", str(last_err)


def run_task(task, timeout, retries):
    t0 = time.time()
    status, detail = download_one(
        task["audio_url"], task["dest"], task["size"], timeout, retries
    )
    elapsed = time.time() - t0
    if status == "downloaded":
        size = os.path.getsize(task["dest"]) if os.path.exists(task["dest"]) else task["size"] or 0
        speed = ("%.1f MB/s" % (size / 1048576.0 / elapsed)) if elapsed > 0.05 else "-"
        log("  [完成] %s  %s  %.1fs  %s" % (task["filename"], human_size(size), elapsed, speed))
    elif status == "skipped":
        log("  [跳过] %s  (%s)" % (task["filename"], detail))
    else:
        log("  [失败] %s  (%s)" % (task["filename"], detail))
    return status, detail


# ----------------------------------------------------------------------------
# 元数据
# ----------------------------------------------------------------------------

JSON_FIELDS = [
    "podcast", "pid", "eid", "title", "pub_date", "duration_sec", "size_bytes",
    "audio_url", "episode_url", "play_count", "comment_count", "favorite_count",
    "description", "file", "status", "detail",
]

CSV_FIELDS = [
    "podcast", "pid", "eid", "title", "pub_date", "duration_sec", "size_bytes",
    "play_count", "comment_count", "favorite_count", "audio_url", "episode_url",
    "file", "status", "detail",
]


def save_metadata(meta_dir, pod_title, pid, records, episode_count_total, fetched_at):
    os.makedirs(meta_dir, exist_ok=True)
    base = "%s_%s" % (clean_name(pod_title, maxlen=60), pid or "unknown")
    json_path = os.path.join(meta_dir, base + ".json")
    csv_path = os.path.join(meta_dir, base + ".csv")

    payload = {
        "podcast": pod_title,
        "pid": pid,
        "episode_count_total": episode_count_total,
        "visible_episode_count": len(records),
        "fetched_at": fetched_at,
        "episodes": [{k: r.get(k) for k in JSON_FIELDS} for r in records],
    }
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)

    with open(csv_path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=CSV_FIELDS, extrasaction="ignore")
        w.writeheader()
        for r in records:
            row = {k: r.get(k) for k in CSV_FIELDS}
            row["description"] = ""
            w.writerow(row)
    return json_path, csv_path


# ----------------------------------------------------------------------------
# 主流程
# ----------------------------------------------------------------------------

def load_config(path):
    with open(path, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    base = os.path.dirname(os.path.abspath(path))
    cfg["_base"] = base
    cfg["_output_dir"] = os.path.normpath(os.path.join(base, cfg.get("output_dir") or "downloads"))
    meta_raw = cfg.get("metadata_dir") or "metadata"
    if os.path.isabs(meta_raw):
        cfg["_metadata_dir"] = os.path.normpath(meta_raw)
    else:
        cfg["_metadata_dir"] = os.path.normpath(os.path.join(cfg["_output_dir"], meta_raw))
    return cfg


def merge_rules(defaults, entry):
    rules = dict(defaults or {})
    for k in ("latest", "after", "before", "include", "exclude", "filename_template"):
        if k in entry and entry[k] is not None:
            rules[k] = entry[k]
    rules.setdefault("latest", 10)
    rules.setdefault("filename_template", "{date}_{title}.{ext}")
    return rules


def main(argv=None):
    try:
        sys.stdout.reconfigure(errors="replace")
    except Exception:
        pass

    here = os.path.dirname(os.path.abspath(__file__))
    ap = argparse.ArgumentParser(description="小宇宙播客音频下载器（免登录）")
    ap.add_argument("--config", default=os.path.join(here, "config.json"), help="配置文件路径")
    ap.add_argument("--dry-run", action="store_true", help="只列出计划，不下载也不写元数据")
    ap.add_argument("--only", default="", help="只处理名称或 PID 含该子串的播客，逗号分隔")
    ap.add_argument("--latest", default=None, help="临时覆盖每档的最新 N 期")
    args = ap.parse_args(argv)

    if not os.path.exists(args.config):
        log("找不到配置文件：%s" % args.config)
        return 2
    cfg = load_config(args.config)
    output_dir = cfg["_output_dir"]
    metadata_dir = cfg["_metadata_dir"]
    concurrency = max(1, int(cfg.get("concurrency", 3)))
    retries = max(0, int(cfg.get("retries", 3)))
    timeout = max(5, int(cfg.get("timeout", 30)))
    defaults = cfg.get("defaults") or {}

    only = [s.strip().lower() for s in args.only.split(",") if s.strip()]
    entries = []
    for e in cfg.get("podcasts") or []:
        pid = (e.get("pid") or "").strip()
        name = (e.get("name") or "").strip()
        if not pid:
            continue
        if only:
            hit = any(s in name.lower() or s in pid.lower() for s in only)
            if not hit:
                continue
        elif not e.get("enabled"):
            continue
        entries.append(e)

    log("配置文件：%s" % os.path.abspath(args.config))
    log("音频根目录：%s（按播客名建子目录）" % output_dir)
    log("元数据目录：%s" % metadata_dir)
    if only:
        log("--only 生效：%s" % ", ".join(only))
    if not entries:
        log("没有启用的播客：请在 config.json 里把想下载的播客 enabled 改为 true（或用 --only 指定）。")
        return 0
    log("待处理播客：%d 档" % len(entries))
    log("")

    if not args.dry_run:
        os.makedirs(output_dir, exist_ok=True)

    all_tasks = []
    meta_jobs = []  # (pod_title, pid, records, episode_count_total, fetched_at)
    failed_podcasts = []
    total_non_public = 0
    used_dirs = {}  # 目录名小写 -> pid，防止不同播客同名目录冲突

    for idx, entry in enumerate(entries, 1):
        pid = entry["pid"].strip()
        rules = merge_rules(defaults, entry)
        if args.latest is not None:
            rules["latest"] = args.latest
        label = entry.get("name") or pid
        log("[%d/%d] %s  (%s)" % (idx, len(entries), label, pid))
        try:
            pod = fetch_podcast(pid, timeout=timeout, retries=retries)
        except Exception as e:  # noqa: BLE001
            log("  获取失败：%s" % e)
            failed_podcasts.append((label, pid, str(e)))
            continue

        pod_title = (pod.get("title") or label).strip()
        dir_name = clean_name(pod_title, maxlen=60)
        if dir_name.lower() in used_dirs and used_dirs[dir_name.lower()] != pid:
            dir_name = "%s_%s" % (dir_name[:50].rstrip(". "), (pid or "unknown")[:8])
        used_dirs[dir_name.lower()] = pid
        pod_dir = os.path.join(output_dir, dir_name)
        if not args.dry_run:
            os.makedirs(pod_dir, exist_ok=True)
        eps = pod.get("episodes") or []
        total = pod.get("episodeCount")
        records, info = select_episodes(pod, rules)
        total_non_public += info["non_public"]
        log("  共 %s 集，网页可见 %d 集（非公开/付费跳过 %d 集），本次选中 %d 集" % (
            total if total is not None else "?", info["visible"], info["non_public"], info["selected"]))
        if total is not None and info["visible"] < total:
            log("  提示：网页仅公开最新 %d 集，更早的 %d 集需登录 App 接口，本程序无法获取" % (
                info["visible"], total - info["visible"]))

        seen_names = set()
        rec_list = []
        fetched_at = datetime.now(CST).isoformat(timespec="seconds")
        for ep in records:
            url, _mode, size, mime = episode_audio(ep)
            fname = build_filename(rules["filename_template"], pod_title, ep, url, mime)
            if fname.lower() in seen_names:
                stem, dot, ext = fname.rpartition(".")
                fname = "%s_%s.%s" % (stem, (ep.get("eid") or "")[:8], ext)
            seen_names.add(fname.lower())
            dest = os.path.join(pod_dir, fname)
            d = local_date(ep)
            rec = {
                "podcast": pod_title,
                "pid": pid,
                "eid": ep.get("eid"),
                "title": ep.get("title"),
                "pub_date": parse_dt(ep.get("pubDate")).astimezone(CST).isoformat(timespec="seconds") if parse_dt(ep.get("pubDate")) else "",
                "duration_sec": ep.get("duration"),
                "size_bytes": size,
                "audio_url": url,
                "episode_url": EPISODE_URL % ep.get("eid") if ep.get("eid") else "",
                "play_count": ep.get("playCount"),
                "comment_count": ep.get("commentCount"),
                "favorite_count": ep.get("favoriteCount"),
                "description": ep.get("description") or "",
                "file": os.path.join(dir_name, fname),
                "status": "pending",
                "detail": "",
            }
            if args.dry_run:
                log("   - %s  %s  %s" % (d.isoformat() if d else "?", human_size(size), os.path.join(dir_name, fname)))
            rec_list.append(rec)
            all_tasks.append({
                "podcast": pod_title, "pid": pid, "rec": rec,
                "audio_url": url, "dest": dest, "size": size, "filename": fname,
            })
        meta_jobs.append((pod_title, pid, rec_list, total, fetched_at))

    if args.dry_run:
        log("")
        log("dry-run：共 %d 集待下载（未实际下载）" % len(all_tasks))
        return 0

    results = {}
    if all_tasks:
        log("")
        log("开始下载：%d 集，并发 %d" % (len(all_tasks), concurrency))
        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            futs = {pool.submit(run_task, t, timeout, retries): t for t in all_tasks}
            for fut in as_completed(futs):
                t = futs[fut]
                try:
                    status, detail = fut.result()
                except Exception as e:  # noqa: BLE001
                    status, detail = "failed", str(e)
                    log("  [失败] %s  (%s)" % (t["filename"], detail))
                results[id(t)] = (status, detail)

    # 回填状态并保存元数据
    for t in all_tasks:
        st, detail = results.get(id(t), ("failed", "未执行"))
        t["rec"]["status"] = st
        t["rec"]["detail"] = detail

    download_ok = sum(1 for s, _ in results.values() if s == "downloaded")
    download_skip = sum(1 for s, _ in results.values() if s == "skipped")
    download_fail = sum(1 for s, _ in results.values() if s == "failed")

    log("")
    log("保存元数据 ...")
    for pod_title, pid, recs, total, fetched_at in meta_jobs:
        jp, cp = save_metadata(metadata_dir, pod_title, pid, recs, total, fetched_at)
        log("  %s  ->  %s  /  %s（%d 集）" % (pod_title, os.path.basename(jp), os.path.basename(cp), len(recs)))

    log("")
    log("==== 汇总 ====")
    log("下载完成 %d 集 | 跳过 %d 集 | 失败 %d 集 | 非公开/付费跳过 %d 集" % (
        download_ok, download_skip, download_fail, total_non_public))
    if failed_podcasts:
        log("播客页获取失败 %d 档：" % len(failed_podcasts))
        for label, pid, err in failed_podcasts:
            log("  - %s (%s): %s" % (label, pid, err))
    failed_files = [t["filename"] for t in all_tasks if results.get(id(t), ("", ""))[0] == "failed"]
    if failed_files:
        log("下载失败的文件（重跑本脚本会自动重试）：")
        for fn in failed_files:
            log("  - %s" % fn)
    return 0 if (download_fail == 0 and not failed_podcasts) else 1


if __name__ == "__main__":
    sys.exit(main())
