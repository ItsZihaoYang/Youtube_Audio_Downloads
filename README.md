# YouTube 最高音质音频自动下载器（本地网页版）

基于开源项目 [`manbearwiz/youtube-dl-server`](https://github.com/manbearwiz/youtube-dl-server)（MIT License）迁移改造，使用本地 `Python 3.12` + `uv` 托管全部运行时（`yt-dlp[default]`、`deno`、`static-ffmpeg`），无需全局配置环境变量或安装 Node/Docker。

## 快速使用

1. 双击根目录下的 `start.bat`（或运行 `uv run uvicorn youtube_dl_server:app --host 127.0.0.1 --port 8080`）。
2. 浏览器会自动打开 `http://127.0.0.1:8080`。
3. 复制任意 YouTube 链接，在页面输入框按 **Ctrl+V 粘贴**，无需点击按钮即自动开始下载最高质量音频。
4. 音频默认保存至本项目 `downloads/` 目录，支持在页面实时查看进度、直接下载或点击「打开本地文件夹」。

## 音质选项

- **原生最高音质（默认）**：提取 YouTube 原生最高码率音频流（通常为 Opus / M4A），**零二次有损压缩**。
- **MP3 320kbps**：高兼容性转码并自动内嵌封面与标题元数据。
- **M4A / AAC**、**FLAC**：支持按需切换封装并内嵌封面。

## 常见问题排查

- **提示需要验证 / 机器人检查**：展开页面「高级设置」，在「浏览器 Cookies」中选择你当前已登录 YouTube 的浏览器（Chrome / Edge / Firefox）。
- **网络超时或连接失败**：若本机代理未开启全局/TUN，可在「高级设置 -> 代理地址」填入本地代理（如 `http://127.0.0.1:8902`），设置会自动记忆。
- **链接带有 `&list=` 播放列表参数**：默认仅下载当前单个视频，避免误下整套合集；如需批量下载，请在「高级设置」勾选「下载整个播放列表」。
