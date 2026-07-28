# videoword 本地工作流

这是对扣子历史视频工作流的本地程序复现。原扣子工作流不会被调用：Python 负责文件、RAG、状态、引用和输出，当前 Codex 对话模型负责执行提示词中的模型节点。

## 目录结构

```text
.runtime/
  models/                         共享 BGE 模型
  mineru-env/                     共享 MinerU 环境
  document-cache/                 跨项目共享的文档转换缓存
word/<project>/
  input/<input-project>/          一篇稿件，且只能有一个 DOCX/MD/TXT
  zhishi/                         外层项目共享的事实资料
  geng/                           外层项目共享的风格资料
  propmt/                         外层项目共享的 1-10 号提示词
  .rag/                           项目 Markdown、元数据和索引
  output/<input-project>/<run-id>/
    fin/                          七类最终 Markdown/DOCX/TXT/JSON 文件
  logs/<input-project>/<run-id>/
  .workflow-state/<input-project>.json
```

所有配置和状态路径均以 `.videoword-root` 所在目录为基准，不依赖固定盘符。

## 准备项目

```powershell
.\run_videoword.ps1 init zrsy7
.\run_videoword.ps1 sync-inputs zrsy7
.\run_videoword.ps1 list-inputs zrsy7
.\run_videoword.ps1 prepare zrsy7 --scope all
.\run_videoword.ps1 status zrsy7
```

直接放在 `input` 根目录的稿件会被移动到同名子目录。目录同名冲突会停止；已经登记的输入项目被删除后，其 `output/logs/state/lock` 会同步删除。目录改名通过唯一的源文件 SHA-256 识别并同步。

`prepare` 只转换变化的文件。相同内容可跨项目复用 `.runtime/document-cache`，缓存键包含文件 SHA-256、解析器、转换器版本和配置指纹。删除最后一个源文件引用时共享转换产物也会删除；`.runtime/models` 和 MinerU 环境不会随项目删除。

MinerU、解析质量或 BM25 降级都必须先由用户确认。默认使用共享的 `bge-m3` 和 `bge-reranker-v2-m3`。

也可以从 `mineru` 目录使用准备入口：

```powershell
.\mineru\prepare_videoword.bat zrsy7 Once
.\mineru\prepare_videoword.bat zrsy7 Watch
```

## 开始单篇稿件

每次新运行先确定：

- 无知识库支撑的内容保留 `【待确定】`，还是直接删除；
- 正文逐批确认，还是一键生成。

```powershell
.\run_videoword.ps1 begin-run zrsy7 `
  --input-project zrsy7 `
  --unsupported-policy mark `
  --review-mode stepwise
```

原稿不变。规范化 JSON 写入：

```text
output/zrsy7/<run-id>/input.normalized.json
```

行内拼接的字段会安全修复并记录警告；关键字段缺失、字数无效或类型歧义会停止运行。

## 正文批次

模型生成干净版、引用版、验证摘要和句子级引用规范后，调用：

```powershell
.\run_videoword.ps1 stage-batch zrsy7 `
  --input-project zrsy7 `
  --section-index 0 `
  --clean-file clean.md `
  --cited-file cited.md `
  --sources-file sources.json `
  --validation-file validation.json `
  --section-spec section-spec.json
```

逐步模式给用户三个选择：

- A：保留本批次，进入下一节。
- B：保留本批次，重新检索，继续当前节。
- C：立即删除本候选，重新检索，继续当前节。

```powershell
.\run_videoword.ps1 review-batch zrsy7 `
  --input-project zrsy7 `
  --decision "B：补充原文，减少后续事件"
```

B/C 的建议会写回本次运行的规范化 JSON。`全局：` 前缀作用于当前及后续章节。一键模式由程序对每批自动选择 A，直到最后一节自动渲染，但不会绕过解析、MinerU、质量、BM25、输入歧义和快照失效确认。

恢复前使用：

```powershell
.\run_videoword.ps1 check-run zrsy7 --input-project zrsy7
```

若状态是 `awaiting_batch_decision`，应重新展示已保存候选，不重新生成。

## 回滚和放弃

```powershell
.\run_videoword.ps1 rollback zrsy7 --input-project zrsy7 --section-index 3
.\run_videoword.ps1 abandon-run zrsy7 --input-project zrsy7
```

回滚立即删除指定章节及后续内容，仅保留哈希审计。放弃运行立即删除运行文件及对应原运行日志，仅保留最小审计。

## 分级清理

```powershell
.\logsclean\logsclean.bat zrsy7/zrsy7/A --dry-run
.\logsclean\logsclean.bat zrsy7/zrsy7/A
.\logsclean\logsclean.bat zrsy7/C --dry-run
```

文章目标使用 `<外层项目>/<文章>/<A|B|C>`，项目目标使用
`<外层项目>/<A|B|C>`。档位只能从轻到重升级。

## 验证

```powershell
.\.runtime\rag-env\Scripts\python.exe -m unittest discover -s tests -v
```
