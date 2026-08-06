# WebMeet Recorder 部署文档

本文说明首次部署、已有服务器无重建升级、HTTPS、数据持久化、版本升级与回滚。

## 1. 运行要求

- Linux x86_64 服务器
- Docker Engine 24+ 与 Docker Compose v2
- 建议至少 2 CPU、4 GB 内存和足够的录像磁盘空间
- 公网访问时开放 TCP 8080，或使用 HTTPS 反向代理
- 服务器能够访问 Zoom Web Client

每个会议任务会启动 Chromium、Xvfb 和 PulseAudio 虚拟声卡；“参会并录制”模式还会启动 FFmpeg。当前调度器只并行运行一个会议，多个到期计划会依次执行。

## 2. 配置文件

```bash
cp .env.example .env
chmod 600 .env
```

最小配置示例：

```dotenv
APP_NAME=WebMeet Recorder
GUEST_NAME=WebMeet Recorder
RECORDINGS_DIR=/recordings
RECORDING_FORMAT=mkv
SCHEDULE_PATH=/data/schedules.json

WEB_USERNAME=recorder
WEB_PASSWORD=replace-with-a-long-random-password
WEB_HOST=0.0.0.0
WEB_PORT=8080

AUTO_GENERATE_TLS=true
WEB_TLS_HOST=203.0.113.10
TRUST_PROXY_HTTPS=false
WEB_HSTS=false
TLS_HANDSHAKE_TIMEOUT=5
WEB_CLIENT_TIMEOUT=60
WEB_LISTEN_BACKLOG=128

ZOOM_COOKIE_PATH=/auth/zoom-cookies.json
ZOOM_COOKIE_KEEPALIVE=true
ZOOM_COOKIE_KEEPALIVE_INTERVAL_MINUTES=360
ZOOM_COOKIE_KEEPALIVE_MIN_INTERVAL_MINUTES=15
ZOOM_COOKIE_REFRESH_MARGIN_MINUTES=60
ZOOM_COOKIE_KEEPALIVE_RETRY_MINUTES=30
ZOOM_COOKIE_KEEPALIVE_BUSY_RETRY_MINUTES=5
ZOOM_COOKIE_KEEPALIVE_STARTUP_DELAY_SECONDS=30
ZOOM_COOKIE_MEETING_SAVE_INTERVAL_MINUTES=10
ZOOM_CREDENTIAL_PATH=/auth/zoom-credentials.json
ZOOM_LOGIN_TIMEOUT=60
```

`203.0.113.10` 是文档保留示例地址，请替换为实际公网 IP 或域名。不要把实际 `.env` 提交到仓库。

Cookie 保活默认开启。服务启动或上传新 Cookie 后会访问 `app.zoom.us/wc`，确认仍处于登录态才原子更新 `/auth/zoom-cookies.json`；后续刷新时间同时考虑固定间隔与 Cookie 到期时间。会议任务占用浏览器时，独立保活会延后，实际会议浏览器每 `ZOOM_COOKIE_MEETING_SAVE_INTERVAL_MINUTES` 分钟以及退出前保存一次最新 Cookie。保活失败不会清空或覆盖原文件，也不能延长 Zoom 服务端强制失效的会话。

## 3. 首次部署

### 方式 A：本地构建

`.env` 中设置：

```dotenv
RECORDER_IMAGE=webmeet-recorder:latest
```

然后执行：

```bash
docker compose build
docker compose up -d
docker compose ps
docker compose logs -f zoomy
```

第一次构建需要安装 Chromium 和系统依赖，耗时取决于服务器网络。后续仅源码变化时 Docker 会复用缓存。

### 方式 B：使用 GitHub Container Registry

仓库发布过版本后，可直接使用 Release 工作流生成的镜像：

```dotenv
RECORDER_IMAGE=ghcr.io/<owner>/<repository>:latest
```

```bash
docker compose pull
docker compose up -d
```

固定生产版本时建议使用明确版本号而不是 `latest`：

```dotenv
RECORDER_IMAGE=ghcr.io/<owner>/<repository>:1.0.0
```

## 4. 已有服务器无重建升级

为了不影响已有部署，Compose 保留以下兼容默认值：

- 服务名：`zoomy`
- 容器名：`zoomy`
- 默认本地镜像：`zoomy-zoomy:latest`
- 端口、录像、Cookie 和证书路径保持不变
- 新增源码挂载包含 `app/cookie_keepalive.py`，无重建升级时也会生效

如果服务器已经存在 `zoomy-zoomy:latest`，不要在 `.env` 设置 `RECORDER_IMAGE`，更新代码后直接执行：

```bash
docker compose up -d --no-build --force-recreate
docker compose logs -f zoomy
```

新的 `server.py`、`scheduler.py`、静态页面和入口脚本都通过只读卷挂载到旧镜像中，因此不需要重新下载 Chromium 或重建镜像。新增的 `./data:/data` 卷只用于保存定时任务。

## 5. HTTPS

### 自动生成自签名证书

适合直接通过公网 IP 访问：

```dotenv
AUTO_GENERATE_TLS=true
WEB_TLS_HOST=<实际公网 IP>
TRUST_PROXY_HTTPS=false
WEB_HSTS=false
```

启动后访问：

```text
https://<实际公网 IP>:8080
```

浏览器第一次会提示证书不受信任。通过服务器日志核对 SHA-256 指纹：

```bash
docker compose logs zoomy | grep -i fingerprint
```

自签名证书不要开启 HSTS，否则浏览器可能不再允许临时跳过证书警告。

每个 TLS 客户端会在独立请求线程中握手；未在
`TLS_HANDSHAKE_TIMEOUT` 秒内完成握手的连接会被单独关闭，不会阻塞控制台。

### 使用受信任证书

将证书写入被挂载的 `certs/`，并配置容器内路径：

```dotenv
AUTO_GENERATE_TLS=false
WEB_TLS_CERT=/certs/fullchain.pem
WEB_TLS_KEY=/certs/privkey.pem
WEB_HSTS=true
```

### 使用 HTTPS 反向代理

如果 Nginx、Caddy 或其他代理负责 TLS：

```dotenv
AUTO_GENERATE_TLS=false
TRUST_PROXY_HTTPS=true
WEB_HSTS=false
```

代理必须覆盖客户端传入的 `X-Forwarded-Proto`，且容器 8080 端口不应直接暴露给不可信网络。

## 6. 防火墙

直接暴露 8080 的示例：

```bash
sudo ufw allow 8080/tcp
```

云服务器还需要在安全组中放行相同端口。若使用本机反向代理，建议将 Compose 端口绑定改为：

```yaml
ports:
  - "127.0.0.1:8080:8080"
```

## 7. 数据目录

| 主机目录 | 容器目录 | 内容 | 是否敏感 |
|---|---|---|---|
| `recordings/` | `/recordings` | MKV/MP4、日志、Debug/失败截图 | 是 |
| `auth/` | `/auth` | Zoom Cookie 与账号密码 | 高度敏感 |
| `certs/` | `/certs` | TLS 证书与私钥 | 高度敏感 |
| `data/` | `/data` | 定时任务与会议链接 | 是 |

这些运行数据已被 `.gitignore` 和 `.dockerignore` 排除。备份时请加密，并限制文件权限。

控制台录像列表支持永久删除单个 MKV/MP4。正在写入的录像受到保护，必须先停止录制；删除录像不会连带删除同目录中的 Debug 截图、FFmpeg 日志或元数据。

## 8. 定时任务行为

- 网页使用浏览器本地时区填写会议时间，再转换为 UTC 发送给服务器。
- 到达“会议时间减去提前量”后自动创建会议任务。
- 每个任务可选择“参会并录制”或“仅参会”；仅参会不启动 FFmpeg，也不生成录像文件。
- 等待执行的任务可在控制台修改；运行中的任务不可修改。密码留空会保留原值，必须显式勾选才会清除。
- 若录制器正忙，计划保持等待并在空闲后执行。
- 每个立即或定时任务都可选择“会议结束后自动停止”；默认开启。检测会覆盖 Zoom PWA 的 `#webclient` iframe，并在等待首次音频期间持续运行；关闭后即使检测到 Zoom 结束提示也要在控制台手动停止。
- 服务重启时，之前处于执行状态的计划会恢复为等待状态。
- 正在执行的计划不能直接删除；先在当前任务区域停止录制。
- 单独填写的会议密码会写入权限为 `0600` 的调度文件，但不会通过列表 API 回显。

## 9. 健康检查与排错

```bash
curl -k https://127.0.0.1:8080/health
docker compose ps
docker compose logs --tail=200 zoomy
```

健康接口返回服务名称和版本。录像目录中的 `.ffmpeg.log` 用于排查音视频问题；入会失败时查看 `failure_*.png`，需要完整操作过程时开启 Debug。

检查录像音视频流：

```bash
ffprobe -v error \
  -show_entries stream=index,codec_type,codec_name,width,height,r_frame_rate,sample_rate,channels \
  -of default=noprint_wrappers=1 \
  /path/to/recording.mkv
```

## 10. 升级、回滚与发布

### 发布新版本

1. 更新代码和文档；
2. 根据语义化版本修改根目录 `VERSION`；
3. 将 `VERSION` 变更提交并推送到 `main` 或 `master`；
4. 等待 GitHub Actions 的 Release 工作流完成。

例如从 `1.0.0` 发布 `1.1.0`：

```bash
printf '1.1.0\n' > VERSION
git add VERSION
git commit -m "release: v1.1.0"
git push
```

只有 `VERSION` 发生变化时才会自动发布。工作流会拒绝无效语义版本；如果对应 `v<version>` Tag 已存在，则跳过重复发布。

### 升级服务器

```bash
docker compose pull
docker compose up -d --force-recreate
```

### 回滚

在 `.env` 将镜像固定到上一版本：

```dotenv
RECORDER_IMAGE=ghcr.io/<owner>/<repository>:1.0.0
```

```bash
docker compose pull
docker compose up -d --force-recreate
```

录像、Cookie、证书和定时任务使用宿主机卷，容器版本回滚不会删除这些数据。
