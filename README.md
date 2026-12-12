# PodcastDownloader — 播客音频转写与分段

从 `in/<前缀>.txt/`文件读取播客链接， 下载音频文件存放在 `resources/<前缀>/` ，读取已下载的播客音频，调用 **AUDIO LLM** 做分角色转录，再调用
**文本 LLM** 做问答分段。产物按播客系列落到 `out/<前缀>/`（前缀取自 m4a 文件名）。

> 本项目只负责「音频 → 转录 → 分段」。AI 教练，自动生成社交媒体内容（小红书笔记卡片）等下游功能在其他项目管理。

## 文件命名规则（关键）

资源文件遵循：`<前缀>_Vol.<号>.m4a`，例如 `Qianjing_Vol.101.m4a`。

- **前缀**即播客标识，不同播客用不同前缀（如 `Qianjing_`、`SomeOther_`）。
- 该前缀**从 m4a 文件名自动派生**，代码中**绝不硬编码**。换播客无需改代码。
- 所有产物共享同一个 `base`（= 资源文件主干，含前缀）：

| 产物 | 路径 |
|---|---|
| 原始 ASR JSON | `out/<前缀>/<base>_Transcription.raw.json` |
| 角色分离可读稿 | `out/<前缀>/<base>_Transcript.txt` |
| 问答分段 | `out/<前缀>/<base>_segments.json` |

`<前缀>` 为 m4a 文件名 `_Vol.` 之前的部分（不含下划线，如 `Qianjing`），作为
`out/` 下的第一层目录；不同播客自动归入各自目录。

例如 `Qianjing_Vol.101.m4a` → `out/Qianjing/Qianjing_Vol.101_Transcription.raw.json` 等。

## 目录结构

```
PodcastDownloader/
├── pipeline.py            # 统一入口
├── in/                    # 播客链接清单（每个系列一个 Xxxxxx.txt）
├── resources/             # 已下载音频（按系列分子目录）
│   └── <前缀>/
│       └── <base>.m4a
├── out/                   # 转写产物（按系列分子目录）
│   └── <前缀>/
│       ├── <base>_Transcription.raw.json
│       ├── <base>_Transcript.txt
│       └── <base>_segments.json
└── src/
    ├── utils.py           # 路径/dotenv/LLM 客户端/前缀派生
    ├── audio_io.py        # 本地音频转码 + 上传到 GitHub Release
    ├── transcribe.py      # 功能 A(1)：ASR 转录 -> raw JSON
    ├── transcript.py      # 功能 A(2)：raw JSON -> 可读稿
    ├── segment.py         # 功能 B：LLM 问答切分 -> segments
    └── export.py          # 功能 D：仅同步 *_segments.json 到下游目录（可选）
```

## 配置（.env）

复制 `.env.example` 为 `.env` 并填入密钥：

```env
AUDIO_API_KEY=sk-xxxx
AUDIO_DASHSCOPE_URL=https://llm-tvey7rva6yydj3qy.cn-beijing.maas.aliyuncs.com/api/v1
AUDIO_MODEL=paraformer-v2
GITHUB_REPO=feisimonwangdev/PodcastDownloader   # 上传音频的仓库（需公开）
GITHUB_TOKEN=                                    # 可选，gh 已登录可留空
LLM_API_KEY=sk-xxxx
LLM_BASE_URL=https://llm-tvey7rva6yydj3qy.cn-beijing.maas.aliyuncs.com/compatible-mode/v1
LLM_MODEL=qwen3.7-max-2026-06-08
SEGMENTS_EXPORT_DIR=../AutoSocial/out            # 可选：自动仅同步 *_segments.json 到下游目录
```

## 依赖

```bash
pip install requests
brew install ffmpeg   # 本地 m4a 兜底转码为 mp3
```

## 使用

```bash
python3 pipeline.py status                 # 查看进度
python3 pipeline.py all                    # 全流水线：下载 -> 转录 -> 稿本 -> 分段 -> 备份
python3 pipeline.py transcribe --vol 101  # 单集：ASR 转录（直链优先，失败自动回退阿里云临时 OSS）
python3 pipeline.py transcript --vol 101  # 单集：生成可读稿
python3 pipeline.py segment    --vol 101  # 单集：LLM 分段（若配置 SEGMENTS_EXPORT_DIR 则自动导出）
python3 pipeline.py export                # 仅同步 *_segments.json 到 SEGMENTS_EXPORT_DIR（不复制 .raw.json / .txt）
python3 pipeline.py backup     --vol 101  # 单集：转码 mp3 备份到 GitHub Release 并清理本地 m4a
python3 pipeline.py sync                   # 读取 in/ 链接 -> 下载 -> 转录 -> 分段 -> 导出 -> 备份（推荐）
```

> `all` 与 `sync` 都会先读取 `in/*.txt` 下载新链接，再跑转录/稿本/分段，若配置了 `SEGMENTS_EXPORT_DIR` 则自动仅同步 `*_segments.json` 到下游目录（可用 `--no-export` 跳过），最后自动执行 GitHub Release 备份（支持 `--no-backup` 跳过、`--keep-local` 保留本地 `.m4a`）；`all` 额外支持 `--vol` 仅处理单集。

处理流程：

```
in/<前缀>.txt  →  download (本地 .m4a + 缓存 og:audio 直链)
   │
   ▼ transcribe   — 优先直传小宇宙 og:audio 给 paraformer-v2（失败/本地音频自动回退阿里云临时 OSS）→ raw JSON
   ▼ transcript   — raw JSON → 角色分离对话文本
   ▼ segment      — transcript → LLM 问答切分
   ▼ export       — （可选）仅将 *_segments.json 同步至 SEGMENTS_EXPORT_DIR（如 ../AutoSocial/out）
   ▼ backup       — 转码 16kHz 单声道 mp3 → 备份至 GitHub Release → 确认备份且已转录后自动删除本地 .m4a
```

## 从链接批量下载并跑全流程（in/ + sync）

把播客单集链接放进 `in/` 目录，**一个系列一个 `.txt` 文件**，文件名即前缀：

```
in/
├── Qianjing.txt      # 前缀 Qianjing_
└── SomeOther.txt     # 前缀 SomeOther_
```

每个 `.txt` 内部，一集一行链接，可含空行（空行/非 http 行会被自动跳过）：

```text
https://www.xiaoyuzhoufm.com/episode/6a56ef13ca0de6c44ae741b7

https://www.xiaoyuzhoufm.com/episode/xxxxxxxxxxxx
```

然后执行：

```bash
python3 pipeline.py sync
```

`sync` 会自动完成：

1. **下载**：读取 `in/*.txt` 全部链接；从链接页面解析标题中的 `Vol.XXX`
   作为期号、从 `og:audio` 解析音频直链；保存到
   `resources/<系列>/<前缀>Vol.<号>.m4a`（`<系列>` 为 base 中 `_Vol.` 之前部分，
   如 Qianjing；前缀来自 `.txt` 文件名，绝不硬编码）。
2. **转录 / 稿本 / 分段**：优先把解析到的 `og:audio` 直链直接交给阿里云 `paraformer-v2`（不再等待 GitHub 上传；直链失败或处理本地已有音频时自动回退为 `ffmpeg 16kHz mp3 → DashScope 临时 OSS`），然后依次生成可读稿与分段。
3. **导出 segments（可选）**：若 `.env` 或环境变量配置了 `SEGMENTS_EXPORT_DIR`（如 `../AutoSocial/out`），自动仅将 `out/<系列>/*_segments.json` 原子同步到下游目录（不复制 `.raw.json` 与 `_Transcript.txt`，已最新则幂等跳过；可用 `--no-export` 跳过，也可单独运行 `python3 pipeline.py export`）。
4. **备份（末尾执行，不阻塞出稿）**：将本地 `.m4a` 转码为 16kHz 单声道 `.mp3` 上传到 **GitHub Release**（默认 `feisimonwangdev/PodcastDownloader`，可用 `GITHUB_REPO` 覆盖；优先使用 `gh` CLI，回退 GitHub REST API 需 `GITHUB_TOKEN`）。确认备份成功且已完成转录后，自动删除本地 `.m4a` 释放磁盘空间；若备份失败不影响已产出的文本，后续执行 `python3 pipeline.py backup` 即可补传。

**幂等续跑与防刷熔断**：每个阶段都按产物是否存在来跳过——已下载或已转录的不再重下、已转录的不再转录、已分段的不再分段、Release 已有资产的不再重传。ASR 阶段内置 `state/asr_guard.json` 提交熔断（默认单集 24 小时最多 3 次、全局 1 小时最多 15 次，防外部脚本失败循环重复计费；人工强制重跑可加 `--ignore-asr-limit`）。中途失败或新增链接后重新运行 `sync` 即可，**缺哪补哪**。

> 新增一个播客系列只需在 `in/` 放一个 `Xxxxxx.txt` 并填入链接，无需改动任何代码。
