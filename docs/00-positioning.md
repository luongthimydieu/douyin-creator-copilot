# 定位与内容格式

这个系统不绑定某一种内容。账号的「身份」和内容的「格式」是两层配置：

- **账号**（`config/account.json`）：名字、平台、更新节奏、预算、每周工时，以及 `default_format`。
- **格式**（`copilot/formats.py` 的 `FORMATS`）：决定这类内容的 brief 模板、校验规则、节拍结构、单镜头时长、提示词风格、标题/标签/分区、发布检查项。
- 定位、受众、语气、内容支柱、系列名**按格式配置**（`account.formats.<key>`），因为同一个账号可能同时跑两种内容，受众和语气并不相同。

## 当前格式

| key | 名称 | 一句话 | 文档 |
|---|---|---|---|
| `history` | 历史情感叙事 | 用 AI 复原历史场景，旁白讲人的故事 | [定位](formats/history-positioning.md) · [playbook](formats/history-playbook.md) · [账号命名](formats/history-account-names.md) |
| `pixel_mv` | 像素 MV 重制 | 把一首歌的原 MV 用 AI 重绘成 16-bit 像素风，卡原曲节拍逐镜复刻 | [playbook](formats/pixel-mv.md) |

两个格式的根本差别在于分镜从哪来、校验什么、风险在哪：

| | 历史情感叙事 | 像素 MV 重制 |
|---|---|---|
| 分镜来源 | 自己写的六幕结构 | 原歌结构 + 原 MV 的镜头 |
| 校验重点 | 至少 3 条有来源的事实 | 歌曲信息 + 音乐来源 + 二创声明 + 真人肖像警告 |
| 单镜头 | 5–8 秒 | 2–4 秒，切在节拍上 |
| 最大风险 | 伪历史 | 版权（音乐 / 原 MV / 真人肖像） |

## 定一个新格式的定位：通用问题清单

1. **一句话**：给谁看、看什么、为什么现在看。
2. **AI 的长处与短板**：这个格式是否绕开了模型不擅长的部分（复杂对白、真人表演），用上了擅长的部分（场景复原、风格化、奇观）。
3. **系列化**：能否天然分集，每集独立成篇。
4. **平台分工**：抖音吃情绪与钩子，B站吃深度与长尾；同一母版两套物料。
5. **风险清单**：版权、合规、事实/肖像；哪些能用流程兜住（校验规则、检查清单），哪些只能靠人。
6. **明确不做**：写下来，避免数据一差就漂移。

## 新增一个格式（开发指南）

一个新格式 = 注册表里的一个条目 + 账号配置 + 示例 + playbook。不需要改 `metadata`、`cli`、`storyboard`、`generate`。

1. `copilot/formats.py` → `FORMATS["<key>"]`：
   - 必填：`label`、`description`、`doc`、`default_series`、`default_duration_sec`、`shot_sec`、`prompt_tail`、`brief`（模板函数）、`validate`（校验函数）、`aigc_note`、`bilibili_partition`、`douyin_tags`、`bilibili_tags`、`checklist`、`reminders`。
   - 可选 hooks，不写就用默认实现：`titles`（标题生成）、`extra_tags`（brief 里派生的标签，如歌名）、`description_lines`（简介里的额外行，如署名/来源）、`sources_label`。
2. `config/account.json` → `formats.<key>`：定位、受众、语气、内容支柱、系列。
3. `examples/brief.<key>.example.json`：一份能通过校验的示例。
4. `docs/formats/<key>.md`：选材标准、制作流程、风险边界、实验变量。
5. 测试：`tests/test_core.py::TestFormatExtensibility` 展示了一个最小格式怎样跑通模板 → 分镜 → 元数据 → 检查清单。

之后所有命令自动支持：`episode new --format <key>`，brief/分镜/元数据/生成/发布清单都按它走。
