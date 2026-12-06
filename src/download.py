#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从 in/*.txt 读取播客链接并下载音频到 resources/<前缀>/。

链接文件命名约定（绝不硬编码播客名）：
    in/Qianjing.txt  -> 前缀 'Qianjing_'
    in/Xxxxxx.txt    -> 前缀 'Xxxxxx_'
每行为一个播客单集链接，可含空行；文件名即系列前缀。

产出：resources/<系列>/<前缀>Vol.<号>.m4a
    其中「<系列>」为 base 中 `_Vol.` 之前的部分（如 Qianjing，不含下划线），
    作为 resources/ 下第一层目录（即播客系列标识）；<base> = <前缀>Vol.<号>。
    Vol 号从单集页面标题中的 'Vol.XXX' 解析；音频直链从 og:audio 解析。
已存在同名文件则跳过（不重复下载）。
"""

import html
import json
import re
import subprocess
import sys
import time
from pathlib import Path

from src.utils import (
    series_resources_dir, series_out_dir, PROJECT_ROOT, atomic_write_text,
)

# URL -> base 缓存：命中即跳过页面解析（避免每次 rerun 对所有链接发起 HTTP 抓取）。
# 只记录「成功解析」的链接；失败链接不入缓存，下次运行自动重试。
LINKS_CACHE_PATH = PROJECT_ROOT / "state" / "links.json"

# base -> 音频直链（og:audio）缓存：供 transcribe 阶段直接提交给阿里云 ASR，
# 无需等 GitHub Release 上传；转录完成后自动清理。
AUDIO_URLS_PATH = PROJECT_ROOT / "state" / "audio_urls.json"


def load_link_cache():
    """读取 state/links.json（URL -> base）；不存在或损坏时返回空 dict。"""
    try:
        data = json.loads(LINKS_CACHE_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_link_cache(cache):
    """原子写回 URL -> base 缓存。"""
    atomic_write_text(
        LINKS_CACHE_PATH,
        json.dumps(cache, ensure_ascii=False, indent=1, sort_keys=True),
    )


def load_audio_urls():
    """读取 state/audio_urls.json（base -> 远端音频直链）；不存在或损坏时返回空 dict。"""
    try:
        data = json.loads(AUDIO_URLS_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_audio_urls(mapping):
    """原子写回 base -> 音频直链映射。"""
    atomic_write_text(
        AUDIO_URLS_PATH,
        json.dumps(mapping, ensure_ascii=False, indent=1, sort_keys=True),
    )


def set_audio_url(base, audio_url):
    """记录单集的远端音频直链，供后续 ASR 直传使用。"""
    if not base or not audio_url:
        return
    urls = load_audio_urls()
    if urls.get(base) != audio_url:
        urls[base] = audio_url
        save_audio_urls(urls)


def _raw_ready(base):
    """对应的 ASR raw JSON 已落盘且非空，则音频已转录完成、无需重下。"""
    raw = series_out_dir(base) / (base + "_Transcription.raw.json")
    return raw.exists() and raw.stat().st_size > 20


def _episode_ready(base):
    """本地音频文件存在，或对应 raw JSON 已完成转录，均视为无需重新下载。"""
    dest = series_resources_dir(base) / (base + ".m4a")
    return dest.exists() or _raw_ready(base)


def cached_base(cache, url, prefix=None):
    """缓存命中且音频仍在本地（或已完成转录）时返回 base，否则返回 None。

    同时校验 prefix 与产物存在性，自动处理缓存过期场景（音频与产物均被删、系列文件改名）。
    """
    base = cache.get(url)
    if not base:
        return None
    if prefix and not base.startswith(prefix):
        return None
    return base if _episode_ready(base) else None

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")


def read_link_files(in_dir):
    """返回 [(prefix, url, src_stem, line_no), ...]；跳过空行与非 http(s) 行。

    prefix 直接从链接文件名派生（文件名去掉 .txt + 末尾下划线），
    因此新增一个系列只需在 in/ 放一个 Xxxxxx.txt，无需改动任何代码。
    """
    in_dir = Path(in_dir)
    out = []
    if not in_dir.exists():
        return out
    for txt in sorted(in_dir.glob("*.txt")):
        prefix = txt.stem + "_"          # 'Qianjing' -> 'Qianjing_'
        try:
            lines = txt.read_text(encoding="utf-8").splitlines()
        except Exception:
            continue
        for i, line in enumerate(lines, 1):
            u = line.strip()
            if not u:
                continue
            if not (u.startswith("http://") or u.startswith("https://")):
                print(f"  [WARN] {txt.name}:{i} 不是 http(s) 链接，已跳过: {u[:60]}")
                continue
            out.append((prefix, u, txt.stem, i))
    return out


def _fetch(url, timeout=30, referer=None):
    cmd = ["curl", "-fsSL", "--max-time", str(timeout), "-A", UA, "-o", "-"]
    if referer:
        cmd += ["-e", referer]
    cmd.append(url)
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout + 15)
    if r.returncode != 0:
        raise RuntimeError("HTTP %d: %s" % (r.returncode, (r.stderr or "").strip()[:160]))
    return r.stdout


def _meta(html_text, prop):
    pats = [
        re.compile(r'<meta[^>]+property=["\']' + re.escape(prop) + r'["\'][^>]*?content=["\'](.*?)["\']', re.I | re.S),
        re.compile(r'<meta[^>]+content=["\'](.*?)["\'][^>]*?property=["\']' + re.escape(prop) + r'["\']', re.I | re.S),
        re.compile(r'<meta[^>]+name=["\']' + re.escape(prop) + r'["\'][^>]*?content=["\'](.*?)["\']', re.I | re.S),
    ]
    for p in pats:
        m = p.search(html_text)
        if m:
            return html.unescape(m.group(1).strip())
    return None


def parse_vol(title):
    """从标题解析 Vol 号；返回 int 或 None。支持 Vol.101 / Vol 101 / vol.101。"""
    if not title:
        return None
    m = re.search(r'[Vv]ol\.?\s*0*(\d+)', title)
    return int(m.group(1)) if m else None


def resolve_episode(url, prefix):
    """解析单集页面，返回 (vol, audio_url, title, base)。

    base = '<prefix>Vol.<号>'（如 'Qianjing_Vol.171'），与 resources/
    out/ 的命名约定保持一致，前缀由调用方从文件名传入，绝不硬编码。
    """
    html = _fetch(url, timeout=30)
    audio = (_meta(html, "og:audio:secure_url")
             or _meta(html, "og:audio")
             or _meta(html, "og:audio:url"))
    title = (_meta(html, "og:title")
             or _meta(html, "og:audio:title")
             or _meta(html, "og:audio:alt"))
    if not title:
        m = re.search(r"<title[^>]*>(.*?)</title>", html, re.I | re.S)
        if m:
            title = m.group(1).strip()
    if not audio:
        # 兜底：从页面里找第一个音视频直链
        m = re.search(r'(https?://[^\s"\'<>]+\.(?:m4a|mp3|wav|aac))', html)
        if m:
            audio = m.group(1)
    if not audio:
        raise RuntimeError("页面未找到音频直链(og:audio)")
    vol = parse_vol(title)
    if vol is None:
        raise RuntimeError("无法从标题解析 Vol 号: " + repr(title)[:120])
    base = f"{prefix}Vol.{vol}"
    return vol, audio, title, base


def _download_file(url, dest, referer, attempts=2):
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    last = None
    for att in range(1, attempts + 1):
        try:
            if part.exists():
                part.unlink()
            r = subprocess.run(
                ["curl", "-fsSL", "--max-time", "900", "-A", UA,
                 "-e", referer or "https://www.xiaoyuzhoufm.com/",
                 "-o", str(part), url],
                capture_output=True, text=True, timeout=920)
            if r.returncode != 0:
                raise RuntimeError((r.stderr or f"curl exit {r.returncode}").strip()[:160])
            if not part.exists() or part.stat().st_size < 1024:
                raise RuntimeError("文件过小 (<1KB)，可能下载失败")
            part.replace(dest)
            return
        except Exception as e:
            if part.exists():
                try:
                    part.unlink()
                except OSError:
                    pass
            last = e
            if att < attempts:
                print(f"      [retry {att}] 下载失败: {e}", file=sys.stderr, flush=True)
                time.sleep(3)
        except BaseException:
            if part.exists():
                try:
                    part.unlink()
                except OSError:
                    pass
            raise
    raise last


def download_episode(url, prefix, force=False):
    """下载单集音频到 resources/<前缀>Vol.<号>.m4a。

    返回 (base, newly_downloaded)。本地已有音频或已完成转录（raw JSON 存在）则跳过（newly=False）。
    解析到的音频直链（og:audio）会写入 state/audio_urls.json，供 ASR 直接提交。
    """
    vol, audio_url, title, base = resolve_episode(url, prefix)
    if not _raw_ready(base):
        set_audio_url(base, audio_url)
    dest = series_resources_dir(base) / (base + ".m4a")
    if _episode_ready(base) and not force:
        return base, False
    print(f"      ↓ 下载音频 -> {dest.name} (Vol.{vol})", file=sys.stderr, flush=True)
    _download_file(audio_url, dest, referer=url)
    mb = dest.stat().st_size / 1_048_576
    print(f"      ✓ 下载完成 {mb:.1f} MB", file=sys.stderr, flush=True)
    return base, True
