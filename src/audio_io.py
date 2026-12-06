#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""音频转码、DashScope 临时 OSS 上传（ASR 兜底）与 GitHub Release 归档备份。

分工说明：
    - ASR 转录：优先由 transcribe.py 直接提交小宇宙 og:audio 直链给阿里云；
      直链不可用或处理本地已有音频时，调用 prepare_oss_audio 将音频转码为
      16kHz 单声道 mp3 后上传到 DashScope 临时 OSS（oss://，几秒完成、48h 过期）。
    - 归档备份：由 backup_to_github_release / stage_backup 将本地音频转码为
      16kHz 单声道 mp3 后上传到 GitHub Release（仅备份，不再作为 ASR 输入）；
      确认备份成功且已完成转录后自动删除本地 .m4a 释放磁盘空间。
"""

import json
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.parse import quote

from src.utils import load_dotenv, resource_targets, series_out_dir, series_resources_dir

DEFAULT_REPO = "feisimonwangdev/PodcastDownloader"


def have_ffmpeg() -> bool:
    return bool(shutil.which("ffmpeg")) and bool(shutil.which("ffprobe"))


def probe_audio(path: Path) -> dict:
    cmd = ["ffprobe", "-v", "error", "-print_format", "json",
           "-show_format", "-show_streams", str(path)]
    out = subprocess.run(cmd, capture_output=True, text=True)
    if out.returncode != 0:
        raise RuntimeError("ffprobe failed: " + out.stderr.strip()[:300])
    info = json.loads(out.stdout)
    fmt = info.get("format", {})
    streams = info.get("streams", [])
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    return {
        "format_name": fmt.get("format_name", "?"),
        "duration_sec": float(fmt.get("duration", 0) or 0),
        "codec_name": audio.get("codec_name", "?") if audio else "?",
        "sample_rate": int(audio.get("sample_rate", 0) or 0) if audio else 0,
        "channels": int(audio.get("channels", 0) or 0) if audio else 0,
        "size_bytes": int(fmt.get("size", 0) or 0),
    }


def convert_to_mp3(src: Path, dst: Path) -> None:
    cmd = ["ffmpeg", "-y", "-i", str(src), "-ac", "1", "-ar", "16000",
           "-b:a", "64k", "-map_metadata", "-1", "-loglevel", "error", str(dst)]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError("ffmpeg convert failed: " + r.stderr.strip()[:300])


# ---------------------------------------------------------------------------
# DashScope 临时 OSS 上传（ASR 直链不可用或本地文件回退通道）
# ---------------------------------------------------------------------------

def _get_oss_policy(api_key: str, host: str, model: str) -> dict:
    """获取 DashScope 临时 OSS 上传凭证（有效期 ~300s，文件 48h 自动清理）。"""
    url = f"https://{host}/api/v1/uploads?action=getPolicy&model={quote(model)}"
    r = subprocess.run(
        ["curl", "-fsSL", "--max-time", "30",
         "-H", f"Authorization: Bearer {api_key}",
         "-H", "Content-Type: application/json",
         url],
        capture_output=True, text=True, timeout=45,
    )
    if r.returncode != 0:
        raise RuntimeError(f"getPolicy 失败 ({host}): {(r.stderr or r.stdout).strip()[:200]}")
    try:
        data = json.loads(r.stdout)["data"]
    except Exception as e:
        raise RuntimeError(f"getPolicy 响应解析失败 ({host}): {e}")
    return data


def upload_to_dashscope_oss(file_path: Path, api_key: str, host: str, model: str) -> str:
    """上传音频到阿里云 DashScope 临时 OSS，返回 oss://... 地址。"""
    pol = _get_oss_policy(api_key, host, model)
    key = f"{pol['upload_dir']}/{file_path.name}"
    cmd = [
        "curl", "-fsS", "--max-time", "600",
        "-X", "POST", pol["upload_host"],
        "-F", f"OSSAccessKeyId={pol['oss_access_key_id']}",
        "-F", f"Signature={pol['signature']}",
        "-F", f"policy={pol['policy']}",
        "-F", f"x-oss-object-acl={pol['x_oss_object_acl']}",
        "-F", f"x-oss-forbid-overwrite={pol['x_oss_forbid_overwrite']}",
        "-F", f"key={key}",
        "-F", "success_action_status=200",
        "-F", f"file=@{file_path}",
    ]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=620)
    if r.returncode != 0:
        raise RuntimeError(
            f"DashScope OSS 上传失败 ({file_path.name}): {(r.stderr or r.stdout).strip()[:200]}"
        )
    return f"oss://{key}"


def prepare_oss_audio(m4a: Path, api_key: str, host: str, model: str, base: str) -> str:
    """将本地 m4a 转码为 16kHz 单声道 mp3 并上传到 DashScope 临时 OSS，返回 oss:// URL。

    临时 mp3 上传后无论成功与否都会在 finally 中立即删除，不残留 /tmp。
    """
    temp = None
    if have_ffmpeg():
        worker = Path(tempfile.gettempdir()) / f"{base}.{os.getpid()}.oss.mp3"
        try:
            convert_to_mp3(m4a, worker)
            temp = worker
        except Exception as e:
            print(f"[WARN] ffmpeg 转码失败，尝试直接上传原 m4a 到 OSS: {e}")
            if worker.exists():
                try:
                    worker.unlink()
                except OSError:
                    pass
            worker = m4a
    else:
        print("[WARN] 未检测到 ffmpeg，直接上传原 m4a 到 OSS。")
        worker = m4a

    try:
        return upload_to_dashscope_oss(worker, api_key=api_key, host=host, model=model)
    finally:
        if temp is not None and temp.exists():
            try:
                temp.unlink()
            except OSError:
                pass


# ---------------------------------------------------------------------------
# GitHub Release 上传
# ---------------------------------------------------------------------------

def _gh_available() -> bool:
    return bool(shutil.which("gh"))


def _gh_view_assets(repo: str, tag: str):
    """一次 gh 调用同时确认 release 是否存在并获取资产列表，返回 (exists, assets)。"""
    try:
        r = subprocess.run(
            ["gh", "release", "view", tag, "--repo", repo, "--json", "assets"],
            capture_output=True, text=True, timeout=30)
    except Exception:
        return False, []
    if r.returncode != 0:
        return False, []
    try:
        assets = json.loads(r.stdout or "{}").get("assets") or []
        return True, assets
    except Exception:
        return True, []


def _match_asset_url(assets, asset_names, repo: str, tag: str):
    """在 release 资产列表中按优先级匹配同名资产并返回公开下载 URL。"""
    by_name = {a.get("name"): a for a in (assets or []) if isinstance(a, dict)}
    for name in asset_names:
        a = by_name.get(name)
        if a:
            return (a.get("downloadUrl")
                    or a.get("browser_download_url")
                    or f"https://github.com/{repo}/releases/download/{tag}/{quote(name)}")
    return None


def _upload_via_gh(mp3: Path, repo: str, tag: str, release_exists: bool = None):
    """用 gh CLI 上传到 release，返回公开下载 URL；失败返回 None。"""
    asset_name = mp3.name
    if release_exists is None:
        release_exists, assets = _gh_view_assets(repo, tag)
        # 资产已存在则直接复用，避免重复上传（本机到 GitHub 上行较慢，60MB 需十余分钟）
        existing = _match_asset_url(assets, [asset_name], repo, tag)
        if existing:
            return existing
    if not release_exists:
        c = subprocess.run(
            ["gh", "release", "create", tag, "--repo", repo,
             "--title", f"Audio {tag}", "--notes", "auto-uploaded by PodcastDownloader",
             "--latest=false"],
            capture_output=True, text=True, timeout=60)
        if c.returncode != 0:
            return None
    u = subprocess.run(
        ["gh", "release", "upload", tag, str(mp3), "--repo", repo, "--clobber"],
        capture_output=True, text=True, timeout=3600)
    if u.returncode != 0:
        return None
    _, assets = _gh_view_assets(repo, tag)
    url = _match_asset_url(assets, [asset_name], repo, tag)
    if not url:
        url = f"https://github.com/{repo}/releases/download/{tag}/{quote(asset_name)}"
    return url


def _api_get(url: str, token: str):
    r = subprocess.run(
        ["curl", "-fsS", "--max-time", "30",
         "-H", f"Authorization: Bearer {token}",
         "-H", "Accept: application/vnd.github+json", url],
        capture_output=True, text=True, timeout=40)
    if r.returncode != 0:
        return None
    try:
        return json.loads(r.stdout)
    except Exception:
        return None


def _api_post(url: str, payload: dict, token: str):
    r = subprocess.run(
        ["curl", "-fsS", "--max-time", "60", "-X", "POST",
         "-H", f"Authorization: Bearer {token}",
         "-H", "Accept: application/vnd.github+json",
         "-H", "Content-Type: application/json",
         "-d", json.dumps(payload), url],
        capture_output=True, text=True, timeout=70)
    if r.returncode != 0:
        return None
    try:
        return json.loads(r.stdout)
    except Exception:
        return None


def _api_delete(url: str, token: str):
    subprocess.run(
        ["curl", "-fsS", "--max-time", "30", "-X", "DELETE",
         "-H", f"Authorization: Bearer {token}", url],
        capture_output=True, text=True, timeout=40)


def _upload_via_api(mp3: Path, repo: str, tag: str, token: str):
    """用 GitHub REST API 上传到 release，返回公开下载 URL；失败返回 None。"""
    asset_name = mp3.name
    api = "https://api.github.com"
    uploads = "https://uploads.github.com"
    rel = _api_get(f"{api}/repos/{repo}/releases/tags/{tag}", token)
    if rel is None:
        rel = _api_post(f"{api}/repos/{repo}/releases",
                        {"tag_name": tag, "name": f"Audio {tag}",
                         "body": "auto-uploaded", "draft": False,
                         "prerelease": False, "make_latest": False}, token)
    if not rel or "id" not in rel:
        return None
    # 资产已存在直接复用，与 gh 通道行为一致
    existing = _match_asset_url(rel.get("assets", []), [asset_name], repo, tag)
    if existing:
        return existing
    rel_id = rel["id"]
    up = subprocess.run(
        ["curl", "-fsS", "--max-time", "3600",
         "-H", f"Authorization: Bearer {token}",
         "-H", "Accept: application/vnd.github+json",
         "-H", "Content-Type: application/octet-stream",
         "--data-binary", f"@{mp3}",
         f"{uploads}/repos/{repo}/releases/{rel_id}/assets?name={quote(asset_name)}"],
        capture_output=True, text=True, timeout=3700)
    if up.returncode != 0:
        return None
    try:
        return json.loads(up.stdout).get("browser_download_url")
    except Exception:
        return None


def _find_existing_asset(repo: str, tag: str, asset_names, token: str = None):
    """在本地转码前先查远端 Release 是否已有可用资产，返回 (gh_release_exists, url_or_None)。"""
    gh_exists = None
    if _gh_available():
        gh_exists, assets = _gh_view_assets(repo, tag)
        url = _match_asset_url(assets, asset_names, repo, tag)
        if url:
            return gh_exists, url
    if token:
        rel = _api_get(f"https://api.github.com/repos/{repo}/releases/tags/{tag}", token)
        if rel and "id" in rel:
            url = _match_asset_url(rel.get("assets", []), asset_names, repo, tag)
            if url:
                return gh_exists, url
    return gh_exists, None


def upload_to_github_release(mp3: Path, repo: str, tag: str,
                             token: str = None, gh_release_exists: bool = None) -> str:
    """上传 mp3 到 repo 的 release（按 tag 复用），返回公开下载 URL。

    资产名固定为文件自身的名称（mp3.name），避免调用方传入的名称与实际
    上传文件名不一致导致查询/回退 URL 错位。
    """
    if _gh_available():
        url = _upload_via_gh(mp3, repo, tag, release_exists=gh_release_exists)
        if url:
            return url
    if token:
        url = _upload_via_api(mp3, repo, tag, token)
        if url:
            return url
    raise RuntimeError(
        f"上传音频到 GitHub Release 失败（repo={repo} tag={tag}）。"
        f"请确认 gh 已登录（gh auth status）或在 .env 配置 GITHUB_TOKEN。")


def wait_asset_ready(url: str, timeout_sec: int = 180, interval_sec: int = 5) -> bool:
    """等待 GitHub Release 资产真正可下载（CDN 就绪）。

    使用 1 字节 Range 请求（-r 0-0）探测：
    - 避免全量 GET 下载几十 MB 音频浪费带宽与超时；
    - 相比 HEAD 更兼容只为 GET 签名的 S3/Azure CDN 预签名重定向链接。
    """
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        try:
            r = subprocess.run(
                ["curl", "-s", "-o", "/dev/null", "-w", "%{http_code}",
                 "-L", "-r", "0-0", "--max-time", "20", url],
                capture_output=True, text=True, timeout=30)
            if r.stdout.strip() in ("200", "206"):
                return True
        except Exception:
            pass
        time.sleep(interval_sec)
    return False


def backup_to_github_release(m4a: Path, repo: str, base: str, token: str = None):
    """将本地音频转码为 16kHz 单声道 mp3 并备份到 GitHub Release（仅归档，不供 ASR）。

    返回 (url, newly_uploaded)：
    - 若远端 Release 已存在目标资产，直接跳过 ffmpeg 转码与上传，返回 (existing_url, False)。
    - 否则转码并上传，临时 mp3 在 finally 中立即清理，返回 (url, True)。
    """
    tag = "audio-" + base
    want_names = [base + ".mp3", m4a.name] if have_ffmpeg() else [m4a.name]
    gh_exists, existing_url = _find_existing_asset(repo, tag, want_names, token)
    if existing_url:
        return existing_url, False

    temp = None
    if have_ffmpeg():
        worker = Path(tempfile.gettempdir()) / (base + ".mp3")
        try:
            convert_to_mp3(m4a, worker)
            temp = worker
        except Exception as e:
            print(f"[WARN] ffmpeg 转码失败，尝试直接备份原 m4a: {e}")
            if worker.exists():
                try:
                    worker.unlink()
                except OSError:
                    pass
            worker = m4a
    else:
        print("[WARN] 未检测到 ffmpeg，直接备份原 m4a。")
        worker = m4a

    try:
        url = upload_to_github_release(worker, repo, tag, token,
                                       gh_release_exists=gh_exists)
        return url, True
    finally:
        if temp is not None and temp.exists():
            try:
                temp.unlink()
            except OSError:
                pass


def _raw_ready_for_cleanup(base: str) -> bool:
    """确认 ASR raw JSON 已落盘且非空后，才允许自动删除本地 .m4a。"""
    p = series_out_dir(base) / (base + "_Transcription.raw.json")
    return p.exists() and p.stat().st_size > 20


def stage_backup(bases=None, vols=None, delete_local=True, verbose=True, stats_out=None):
    """将本地 resources/ 中的 .m4a 转码为 mp3 备份到 GitHub Release。

    确认备份成功（或 Release 已有资产）且转录 raw JSON 已就绪后，
    默认自动删除本地 .m4a 释放磁盘空间（delete_local=False 可保留）。
    """
    env = load_dotenv()
    repo = env.get("GITHUB_REPO", DEFAULT_REPO)
    token = env.get("GITHUB_TOKEN") or None

    targets = resource_targets()
    if bases is not None:
        want = set(bases)
        targets = [(p, v, b) for (p, v, b) in targets if b in want]
    elif vols is not None:
        want = {str(x) for x in vols}
        targets = [(p, v, b) for (p, v, b) in targets if v in want]

    stats = {"new": 0, "exist": 0, "failed": 0, "deleted": 0}
    if not targets:
        if verbose:
            print("无待备份音频（resources/ 中无匹配 .m4a）")
        if stats_out is not None:
            stats_out.update(stats)
        return 0

    if verbose:
        print(f"待备份 {len(targets)} 个音频到 GitHub Release ({repo}) ...")

    for _prefix, vol, base in targets:
        m4a = series_resources_dir(base) / (base + ".m4a")
        if not m4a.exists():
            continue
        try:
            url, newly = backup_to_github_release(m4a, repo=repo, base=base, token=token)
            if newly:
                stats["new"] += 1
            else:
                stats["exist"] += 1
            tag_msg = "备份完成" if newly else "Release 已存在，跳过上传"

            if delete_local:
                if _raw_ready_for_cleanup(base):
                    try:
                        m4a.unlink()
                        stats["deleted"] += 1
                        if verbose:
                            print(f"Vol.{vol}: {tag_msg}，已清理本地 {m4a.name}")
                    except OSError as e:
                        if verbose:
                            print(f"Vol.{vol}: {tag_msg}（清理本地失败: {e}）")
                else:
                    if verbose:
                        print(f"Vol.{vol}: {tag_msg}（尚未完成转录，暂保留本地 {m4a.name}）")
            elif verbose:
                print(f"Vol.{vol}: {tag_msg} -> {url}")
        except Exception as e:
            stats["failed"] += 1
            if verbose:
                print(f"Vol.{vol}: 备份失败（已保留本地 {m4a.name}）: {e}")

    if verbose:
        print(
            f"\n备份阶段完成: 新增 {stats['new']} / 已存在 {stats['exist']} / "
            f"失败 {stats['failed']} / 清理本地 {stats['deleted']}"
        )
    if stats_out is not None:
        stats_out.update(stats)
    return 0 if stats["failed"] == 0 else 1


def prepare_public_audio(m4a: Path, repo: str, base: str, token: str = None):
    """兼容旧接口：转码并上传到 GitHub Release 且等待 CDN 就绪，返回 (public_url, None)。"""
    url, _newly = backup_to_github_release(m4a, repo=repo, base=base, token=token)
    if not wait_asset_ready(url):
        print(f"[WARN] 资产在 {180}s 内未就绪: {url}")
    return url, None
