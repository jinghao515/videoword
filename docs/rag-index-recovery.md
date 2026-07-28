# RAG 索引恢复机制

运行时从 0.5.0 开始使用分代索引。未完成的构建只写入 `.rag/build/<scope>`，不会覆盖当前完整索引。新一代通过来源快照、向量行数和模型指纹校验后，才原子更新当前索引指针。

## 常用命令

查看当前索引和后台任务：

```powershell
.\run_videoword.ps1 index-status zrsy7 --scope zhishi
```

主动创建新一代索引：

```powershell
.\run_videoword.ps1 build-index zrsy7 --scope zhishi --rebuild --progress
```

关闭终端后继续构建：

```powershell
.\run_videoword.ps1 build-index zrsy7 --scope zhishi --rebuild --background
```

在当前 batch 完成后安全停止：

```powershell
.\run_videoword.ps1 stop-index zrsy7 --scope zhishi
```

再次执行相同的 `--rebuild` 命令会自动续跑已有 checkpoint。只有明确放弃 checkpoint 时才使用：

```powershell
.\run_videoword.ps1 build-index zrsy7 --scope zhishi --rebuild --restart --confirm-restart
```

`--restart` 会把旧 checkpoint 移入 quarantine，而不是直接删除。Windows 重启后任务不会自行恢复；重新执行前台或后台构建命令即可续跑。

## 索引可见性

- 新增来源：新一代发布前暂不可检索。
- 修改来源：旧版本立即从当前检索结果隔离。
- 删除来源：旧索引中的对应内容立即隔离。
- 未变化来源：新一代构建期间继续通过旧完整索引提供检索。
- 构建失败：保留当前完整索引和 checkpoint，命令返回非零。

相同 `content_hash` 的文本只保存一条向量。每个文件、页码、标题和可信度作为独立 occurrence 保留；检索结果会列出全部有效出处，并优先选择可信度最高的出处作为主引用。

## 日志与状态

向量 checkpoint 每个 batch 原子保存。普通 JSONL 进度只在跨过 10% 时记录；开始、完成、恢复、重试、失败、停止、校验和发布事件始终记录。`--debug` 会保留高频进度。

`index-status` 会显示：

- 当前完整 generation；
- 正在构建的 generation；
- 已完成和总向量数；
- 预计剩余时间；
- 隔离来源和待发布来源；
- worker PID、心跳和最近失败原因。

代码升级不会自动重建已有旧格式索引。旧索引验证通过后继续使用，直到用户主动执行 `build-index --rebuild`。
