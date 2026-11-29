# 示例文件

> 示例中的历史事实仅用于演示数据结构，发布前必须自行核对史料来源。

- `brief.example.json`：一个填好的单集 brief（敦煌供养人）。先用
  `python -m copilot episode new --slug ep-demo --title "敦煌壁画里的供养人" --series "人间旧档"`，
  再把内容复制到 `data/episodes/ep-demo/brief.json`。
- `brief.pixel-mv.example.json`：像素 MV 重制格式的 brief（结构演示，分镜只截取了开头 26 秒）。先用
  `python -m copilot episode new --format pixel_mv --slug mv-demo --title "讨厌红楼梦 像素重制版" --duration 120`，
  再把内容复制到 `data/episodes/mv-demo/brief.json`。歌曲、原 MV 信息请按实际填写；角色必须是原创像素形象。
- `metrics.example.csv`：播放数据导入模板。把 `episode_slug` 改成你的真实剧集 slug，
  `platform` 填 `douyin` 或 `bilibili`，其余按创作者中心/B站后台的数据填写。
