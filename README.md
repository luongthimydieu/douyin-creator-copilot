# Douyin Creator Copilot

[![CI](https://github.com/luongthimydieu/douyin-creator-copilot/actions/workflows/ci.yml/badge.svg)](https://github.com/luongthimydieu/douyin-creator-copilot/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/)

> 抖音 + B 站 AI 内容运营系统：从选题、brief、分镜、生成、成本，到双平台元数据、发布清单、数据周报。
>
> 内容按**格式**组织，当前内置 **历史情感叙事**（`history`）和 **像素 MV 重制**（`pixel_mv`）；brief 模板、校验、节拍、提示词风格、标签、分区、检查清单都由格式决定，新增格式只需加一个注册条目（见 [docs/00-positioning.md](docs/00-positioning.md)）。
>
> 一个可复用的开源骨架，**不是自动发号、自动抓取或刷量工具**。

## 状态

核心链路已跑通并有 155 个单元测试：

- 多内容格式：历史情感叙事 / 像素 MV 重制（`episode new --format`），每种格式有自己的 brief 模板、校验、节拍、提示词风格、标签和检查清单
- 选题库 / 剧集 / 分镜管理（SQLite）
- 按目标时长和节拍生成分镜骨架、视频提示词（带起点时间码）
- 生成成本估算（Seedance / 可灵 / 海螺 / Vidu，价格可配置）
- 抖音 / B站标题、封面字、话题、简介、发布检查清单
- 视频生成：四个平台的适配器，`generate <slug>` 按分镜批量生成（见下方「生成适配器」）
- 数据闭环：导入创作者中心 / B站后台的导出文件、评论导入与聚类、实验对比（同一发布后时点取数）、周报与下期选题建议
- Web 工作台：`python -m copilot serve`，在浏览器里走同一套流程
- 剪映草稿：`python -m copilot draft <slug>`，把生成好的镜头按分镜时长排好，在剪映 11.9 上验证过
- GitHub Actions CI（Python 3.11 / 3.12 / 3.13）

**尚未包含**：自动发布、平台数据抓取。个人主体没有官方发布 API，发布应由人工完成；数据先用创作者中心/B站后台导出 CSV。这些边界写在 [ROADMAP.md](ROADMAP.md)。

**适配器的真实状态**：四个平台适配器按 2026-11 的官方文档实现，请求/轮询解析有单元测试覆盖，但**还没有用真实密钥打过线上接口**。第一次接入请先用 `generate <slug> --shots 1 --dry-run` 看计划，再只跑一个镜头核对计费与字段。

## 它是什么 / 不是什么

**是**：一个本地优先的内容运营工作台，帮你把「选题 → 脚本 → 分镜 → 成本 → 双平台发布物料 → 数据复盘」串成可重复的流程。

**不是**：自动养号、自动发布、自动爬评论、群控、刷量工具。项目明确不包含这些能力，也不接受相关 PR。

## 快速开始

```bash
git clone https://github.com/luongthimydieu/douyin-creator-copilot.git
cd douyin-creator-copilot

python -m copilot init
python -m copilot account

# 1. 建选题（示例用 history 格式；像素 MV 把 --series 换成对应系列即可）
python -m copilot topic add --title "敦煌壁画里的供养人" --series "人间旧档" \
  --angle "一个普通女子的一生" --source "抖音热点宝" --heat 78 --fit 92

# 2. 建剧集（自动生成 data/episodes/<slug>/brief.json；--format 决定模板）
python -m copilot episode new --format history --title "敦煌壁画里的供养人" --series "人间旧档" --duration 180

# 3. 填 brief 后校验
python -m copilot brief show <slug>
python -m copilot brief validate <slug>

# 4. 生成分镜骨架 + 提示词
python -m copilot storyboard build <slug>

# 5. 估算成本
python -m copilot cost --episode <slug> --profile standard

# 5b. 真正生成视频（需要密钥，见下方「生成适配器」）
cp .env.example .env   # 填入 ARK_API_KEY 等
python -m copilot providers
python -m copilot generate <slug> --dry-run
python -m copilot generate <slug> --shots 1 --max-cost 20
python -m copilot generate <slug>
python -m copilot assets <slug>

# 6. 生成双平台元数据与发布清单
python -m copilot metadata <slug>
python -m copilot publish checklist <slug>

# 7. 导入数据、看周报
python -m copilot metrics import --file data/metrics.csv
python -m copilot report weekly
```

像素 MV 重制走同一条链路，只是格式不同（默认 3 秒/镜、像素风提示词、歌名/歌手做标签、B站分区选音乐）：

```bash
python -m copilot episode new --format pixel_mv --title "讨厌红楼梦 像素重制版" \
  --hook "把 2005 年的 MV 塞进一台 16-bit 游戏机" --duration 120
# 填 brief：song / original_mv / music_source / characters / shots（带原 MV 时间码）
python -m copilot storyboard build <slug>
python -m copilot metadata <slug>
python -m copilot publish checklist <slug>
```

格式说明见 [docs/formats/pixel-mv.md](docs/formats/pixel-mv.md)；示例见 [examples/brief.pixel-mv.example.json](examples/brief.pixel-mv.example.json)。

## 内容格式

| key | 名称 | 适合 | 文档 |
|---|---|---|---|
| `history` | 历史情感叙事 | AI 复原场景 + 旁白讲故事 | [定位](docs/formats/history-positioning.md) · [playbook](docs/formats/history-playbook.md) |
| `pixel_mv` | 像素 MV 重制 | 把歌的 MV 重绘成像素风、卡节拍 | [playbook](docs/formats/pixel-mv.md) |

- `episode new --format <key>` 决定这一集用哪套模板；不传则用 `config/account.json` 的 `default_format`。
- 每个格式的定位、受众、语气、系列在 `account.json` 的 `formats.<key>` 里，互不干扰。
- 加新格式的步骤见 [docs/00-positioning.md#新增一个格式开发指南](docs/00-positioning.md)。

可选安装为命令行工具：

```bash
pip install -e .
copilot --help
```

要求 Python 3.11+；核心功能只使用标准库。

## 数据 CSV

```text
platform,episode_slug,published_at,captured_at,hours_since_publish,views,likes,comments,shares,favorites,followers_delta,avg_watch_sec,completion_rate,traffic_search,traffic_recommend
douyin,ep-20261126-120000,2026-11-25T19:00:00,2026-11-26T19:00:00,24,1200,45,8,3,20,12,35.5,0.22,180,900
bilibili,ep-20261126-120000,2026-11-25T20:00:00,2026-11-26T20:00:00,24,800,30,5,2,15,6,42.0,0.31,60,700
```

`platform` 取 `douyin` / `bilibili`；`episode_slug` 必须已存在于本地库。模板见 [examples/metrics.example.csv](examples/metrics.example.csv)。

## 项目结构

```text
config/           账号定位、模型目录与价格、成本档位
docs/             00 定位与内容格式（含新增格式指南）、平台策略、变现路线
docs/formats/     每种格式自己的定位 / playbook / 命名
examples/         填好的 brief 示例（按格式）、数据 CSV 模板
copilot/          CLI + 数据层 + 格式注册表 + 内容/分析模块
copilot/providers/  生成适配器：seedance / kling / hailuo / vidu / mock
copilot/generate.py 生成编排：计划、预算、重试、续跑、下载、资产清单
data/             运行后生成：copilot.db、episodes/<slug>/{brief,storyboard,assets}.json、assets/*.mp4、reports/（默认不入库）
tests/            核心逻辑单元测试
```

## 配置

- `config/account.json`：账号名、平台、节奏、预算、`default_format`，以及每个格式的定位/受众/系列（`formats.<key>`）。克隆后改成你自己的账号即可。
- `config/pricing.json`：模型目录——每个模型的 `provider`、API 侧 `model_id`、时长范围、分辨率、每秒价格，以及 `generate` 默认设置（默认模型/分辨率、单次预算上限、重试次数、轮询间隔、超时）。价格会变，下单前以官方为准。
- `COPILOT_HOME`：可选环境变量，把数据目录指向另一个 workspace；默认使用当前项目目录。

## 生成适配器

| 平台 | 环境变量 | 创建任务 | 说明 |
|---|---|---|---|
| Seedance（火山方舟） | `ARK_API_KEY` | `POST /api/v3/contents/generations/tasks` | 模型 `doubao-seedance-2-0-*`，4–15 秒 |
| 可灵 | `KLING_ACCESS_KEY` + `KLING_SECRET_KEY` | `POST /v1/videos/text2video` | AK/SK 签 HS256 JWT；`kling-v4-0` / `kling-v4-flash`，3–30 秒 |
| 海螺 MiniMax-H3 | `MINIMAX_API_KEY` | `POST /v2/video_generation` | `MiniMax-H3`，4–15 秒，768P/2K |
| Vidu | `VIDU_API_KEY` | `POST /ent/v2/img2video` | `viduq4-preview` 只支持图生视频，镜头需要 `first_frame` |

密钥只从环境变量或项目根目录的 `.env`（已 gitignore）读取，不会写进任何文件或日志。`*_BASE_URL` 可覆盖网关地址。

`generate` 的行为：

- 每个镜头的模型取 `--model` > 分镜里的 `model` 字段 > `pricing.json` 的 `generate.default_model`；分辨率同理，模型不支持时回退到它的默认档位并在计划里标注。
- 镜头时长按模型约束取整补齐（例如像素 MV 的 3 秒镜头在 Seedance 上按 4 秒生成，剪辑时裁掉），成本按实际生成秒数算。
- `--max-cost` 按这一集**已提交**的任务计算，包含重试和上次运行留下的任务；到线后不再提交新任务，已在平台侧运行的任务继续轮询。
- 平台一返回 `task_id` 就写入 `assets.json`，取消、Ctrl-C 或平台报错都不会丢；下次运行接着轮询，不会重新提交、重新付费。清单是原子写入的。
- 创建任务的请求不会因为 5xx 或超时被重发（那可能已经建了任务）；这类结果记为「结果不明」，需要到平台后台确认。429 仍会退避重试。
- 下载先写临时文件，完整后才替换旧文件；下载失败保留旧文件并记下链接，下次运行只重试下载。
- 同一剧集同一时间只允许一个生成任务（命令行和工作台共用一把锁）。如果进程异常退出留下锁文件，确认没有任务在跑后手动删除。
- 失败自动重试 `generate.max_retries` 次，重试同样计入预算；`--shots 5-2` 这类写反的范围会直接报错，不会悄悄变成全部镜头。
- 同一镜头改了提示词再 `--force`，新文件完整落盘后旧文件才归档为 `shot-XX.v1.mp4`，清单记录每个版本的提示词和 sha；如果平台侧的任务还在跑，`--force` 会先取回它而不是再提交一个。
- 平台返回业务错误（如余额不足）只让该镜头失败，其余镜头继续，错误写进清单。
- `--provider mock` 不联网，写占位文件，用于演练流程和测试。

## 路线图

见 [ROADMAP.md](ROADMAP.md)。简而言之：视频生成的四个适配器还没有用真实密钥验证过线上接口；周报和实验对比还有几处会误导判断的地方，已列在 ROADMAP 里。

## 参与贡献

见 [CONTRIBUTING.md](CONTRIBUTING.md)。欢迎 issue / PR，但不接受自动发布、抓取他人数据、刷量、绕过风控类改动。

## 免责声明

- 本项目与抖音、B站、火山方舟、可灵、海螺、Vidu 等平台/服务无隶属关系。
- 使用本项目时请遵守各平台规则、AIGC 标识要求和著作权法；AI 生成内容必须按平台要求标识。
- 历史类内容必须自行核对史料来源；示例中的事实仅用于演示结构，不构成可发布内容。
- 像素 MV 重制属于二创：音乐只能使用平台曲库内或已授权的版本；角色必须是原创像素形象，不生成歌手真人肖像，不直接使用原 MV 画面；按示例写明二创声明。
- 本项目不提供账号登录、自动发布、数据抓取能力；因使用方式产生的账号或法律风险由使用者自行承担。

## License

[MIT](LICENSE) © 2026 WangZhiwen
