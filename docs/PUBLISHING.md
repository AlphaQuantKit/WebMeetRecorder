# 公共仓库安全发布

当前项目由一个旧版本仓库演进而来。旧 Git 历史中包含已经删除的聊天机器人源码、旧品牌和演示图片。即使这些文件在当前工作树中已经删除，直接推送原 `.git` 历史仍会把它们发布到公共仓库。

因此建议为 WebMeet Recorder 创建一个没有旧历史的全新仓库快照，不要把当前 `.git/` 复制过去。

## 1. 发布前确认

必须排除：

- `.git/`
- `.env`
- `auth/`
- `certs/`
- `data/`
- `recordings/`
- `**/__pycache__/`
- `*.tar.gz`

这些目录可能包含账号 Cookie、TLS 私钥、会议链接、密码、录像和失败截图。

## 2. 创建干净快照

在当前项目的上级目录创建一个新目录，仅复制源码和文档。Linux 示例：

```bash
mkdir webmeet-recorder-public
rsync -a ./zoomy/ ./webmeet-recorder-public/ \
  --exclude='.git/' \
  --exclude='.env' \
  --exclude='auth/*' \
  --exclude='certs/*' \
  --exclude='data/*' \
  --exclude='recordings/*' \
  --exclude='**/__pycache__/' \
  --exclude='*.tar.gz'

cd webmeet-recorder-public
mkdir -p auth certs data recordings
touch auth/.gitkeep certs/.gitkeep data/.gitkeep recordings/.gitkeep
```

保留四个空目录中的 `.gitkeep`：

```text
auth/.gitkeep
certs/.gitkeep
data/.gitkeep
recordings/.gitkeep
```

如果使用文件管理器复制，请确认没有启用“显示并复制隐藏文件”导致 `.git`、`.env` 被带入。

## 3. 再次扫描

进入新目录后检查：

```bash
git init -b main
git add .
git status --short
git status --ignored --short
```

暂存列表中不应出现 `.env`、Cookie、证书、定时数据、录像、截图、日志或 rootfs 压缩包。

还应搜索实际使用过的信息。下面只写你自己的搜索词，不要把搜索结果复制到公开 Issue：

```bash
git grep -n '<实际公网IP>'
git grep -n '<实际Zoom企业子域>'
git grep -n '<实际会议号>'
git grep -n '<实际会议令牌片段>'
```

## 4. 创建首个提交

```bash
git commit -m "feat: initial WebMeet Recorder release"
git remote add origin git@github.com:<owner>/<repository>.git
git push -u origin main
```

首个提交包含 `VERSION`，因此 Release 工作流会发布对应的 `v<version>` GitHub Release 和 GHCR 镜像。

## 5. 仓库设置

在 GitHub 仓库设置中确认：

- Actions 的 Workflow permissions 允许 Read and write permissions；
- Packages 允许工作流通过 `GITHUB_TOKEN` 写入；
- 默认分支为 `main` 或 `master`；
- 公共 Issue 模板或截图中不粘贴真实会议 URL、Cookie 或服务器日志中的令牌。

## 6. 后续发布

后续正常保留新仓库历史。只有发布新版本时修改根目录 `VERSION`：

```bash
printf '1.1.0\n' > VERSION
git add VERSION
git commit -m "release: v1.1.0"
git push
```

普通代码提交不修改 `VERSION`，只运行 CI，不创建 Release。
