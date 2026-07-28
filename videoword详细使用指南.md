# videoword 详细使用指南

## 1. 这套程序怎样工作

videoword 由两个部分共同完成文章生成：

1. **本地 Python 程序**
   - 管理项目目录和输入稿件。
   - 把 PDF、DOCX、XLSX 等资料转换成 Markdown。
   - 建立并查询本地 RAG 知识库。
   - 保存运行状态、日志、候选批次、引用和最终输出。
   - 不会调用原来的扣子工作流。

2. **当前 Codex 对话模型**
   - 读取 `propmt` 目录中的 1-10 号提示词。
   - 使用本地程序返回的有限 RAG 资料执行模型节点。
   - 生成正文、引用绑定和验证结果。
   - 通过 `$videoword` Skill 与本地程序配合。

因此，推荐直接在 Codex 对话中调用 `$videoword`。单独运行 Python CLI 只能管理文件、检索、状态和输出，不能独立替代对话模型完成全部正文创作。

## 2. 工作区和项目层级

工作区根目录为：

```text
D:\videoword
```

所有项目放在：

```text
D:\videoword\word
```

标准目录结构：

```text
D:\videoword\
  .runtime\                         共享运行环境、模型和转换缓存
  word\
    <外层项目>\
      input\
        <输入项目1>\
          <一份 DOCX、MD 或 TXT>
        <输入项目2>\
          <一份 DOCX、MD 或 TXT>
      zhishi\                       事实知识资料
      geng\                         文风和梗资料
      propmt\                       1-10 号模型节点提示词
      corrections\                 人工修订内容
      .rag\                         转换结果、元数据和检索索引
      .workflow-state\              每个输入项目的运行状态
      logs\
        <输入项目>\<run-id>\
      output\
        <输入项目>\<run-id>\
      config.yaml
```

这里有两层“项目”：

- **外层项目**：例如 `zrsy7`。共享 `zhishi`、`geng`、`propmt`、配置和 RAG 索引。
- **输入项目**：例如外层项目 `zrsy7` 中的 `zrsy6` 和 `zrsy7`。每个输入项目是一篇独立稿件。

同一时间只运行一个输入项目。

> `propmt` 是程序现有目录名，虽然英文通常写作 `prompt`，这里不要自行改名。

## 3. 文件应该放在哪里

### 3.1 起始稿件

每篇起始稿件单独放在一个输入项目目录中：

```text
word\<外层项目>\input\<输入项目>\<稿件文件>
```

例如：

```text
D:\videoword\word\zrsy7\input\zrsy7\第七期导言稿json.docx
```

规则：

- 只支持 DOCX、MD、TXT。
- 每个输入项目必须恰好有一份起始稿件。
- 不要在输入项目中再嵌套第二层目录。
- 原始稿件不会被程序修改。

也可以临时把稿件直接放在 `input` 根目录，例如：

```text
word\test\input\第一期.docx
```

运行 `sync-inputs` 后，程序会自动整理为：

```text
word\test\input\第一期\第一期.docx
```

如果已经存在同名目录，程序会停止并报告冲突，不会擅自覆盖。

### 3.2 `zhishi` 事实资料

放在：

```text
word\<外层项目>\zhishi
```

可使用的常见格式：

- PDF
- DOCX
- TXT、MD
- CSV、XLSX
- PPTX
- PNG、JPG、JPEG、TIF、TIFF

`zhishi` 是事实支撑来源。最终文章中的历史事实、日期、数字、人物和引文应当由这里的资料支持。

### 3.3 `geng` 文风资料

放在：

```text
word\<外层项目>\geng
```

支持的资料格式与 `zhishi` 基本相同。它用于文风、句式和表达方式检索，不能作为历史事实的证据。

### 3.4 输入稿件推荐格式

推荐使用以下字段：

```text
title:
一、章节标题

idea:
本节要介绍的内容，可以有多行。

must:
必须使用的原文、事实或表达。没有时写“无”。

num:
3000

type:
叙事

problem:
本节需要注意的问题。没有时写“无”。
```

然后继续写下一组 `title / idea / must / num / type / problem`。

程序可以修复 `正文内容must:无` 这类行内字段，并在 `normalization_warnings` 中记录。以下问题会阻止运行：

- 缺少 `title`、`idea`、`num` 或 `type`。
- `num` 不是正数。
- `type` 同时匹配叙事和可汗两条分支。
- 一个输入项目内有多份起始稿件。

## 4. 最推荐的运行方式：在 Codex 对话中使用

打开 Codex，工作区选择：

```text
D:\videoword
```

然后输入：

```text
$videoword
请运行外层项目 zrsy7 中的输入项目 zrsy7。
先同步输入和知识资料，检查本地 RAG。
正文开始前询问我“待确定内容的处理方式”和“逐步还是一键生成”。
```

如果不知道有哪些输入项目，可以输入：

```text
$videoword
请列出外层项目 zrsy7 中可运行的输入项目，先不要生成正文。
```

Codex 会依次完成：

```mermaid
flowchart TD
    A["调用 $videoword"] --> B["初始化外层项目"]
    B --> C["同步并列出输入项目"]
    C --> D["转换变化的 zhishi / geng 文件"]
    D --> E{"存在解析或检索降级？"}
    E -->|是| F["说明风险并等待用户确认"]
    E -->|否| G["选择一篇输入项目"]
    F --> G
    G --> H["生成 input.normalized.json"]
    H --> I["确定 待确定策略"]
    I --> J["确定 逐步或一键模式"]
    J --> K["Codex 执行提示词和 RAG 生成正文"]
    K --> L{"逐步模式？"}
    L -->|是| M["每批等待 A / B / C"]
    L -->|否| N["程序自动选择 A"]
    M --> O{"是否最后一节？"}
    N --> O
    O -->|否| K
    O -->|是| P["自动渲染干净版、引用版和验证文件"]
```

## 5. 正文生成前的两个选择

每次开始一篇新文章时，Codex 应询问两个问题。

### 5.1 没有 `zhishi` 支撑的事实怎么处理

选择：

- `mark`：保留内容，并在干净版和引用版标记 `【待确定】`。
- `delete`：不生成没有具体 `zhishi` 支撑的事实。

`【冲突】` 表示本地资料相互矛盾：

- 存在唯一且可信度明显最高的版本时，保留该版本并标记 `【冲突】`。
- 无法选出唯一可信版本时，不生成该事实，只写入验证报告。

### 5.2 正文生成模式

选择：

- `stepwise`：逐步确定。每个正文批次都显示给用户，并等待 A/B/C。
- `automatic`：一键生成。程序对每个批次自动选择 A，直到最终输出。

一键模式仍然不会绕过以下确认：

- MinerU 降级。
- PDF 原生解析降级。
- 解析质量警告。
- BM25-only 降级。
- 输入字段或类型歧义。
- RAG 模型缺失。
- 运行快照失效。

## 6. 逐步模式中的 A/B/C

正文候选批次生成后，Codex 会显示：

- 本批次干净版正文。
- `【待确定】` 和 `【冲突】` 所在位置。
- 简要验证结果。

然后选择：

### A：保留并运行下一节

```text
A
```

含义：

- 保留当前批次。
- 完成当前节。
- 进入下一节。
- 最后一节选择 A 后，自动生成最终文件。

### B：保留当前批次，但继续当前节

```text
B
```

含义：

- 当前批次保留。
- 重新进行 RAG 检索。
- 继续生成当前节的下一批内容。

可以同时给出修改建议：

```text
B：补充燕妮原文，减少后续事件的叙述
```

### C：删除当前候选，重新生成当前节

```text
C
```

含义：

- 当前候选立即删除。
- 重新进行 RAG 检索。
- 重新生成当前节。

可以同时给出修改建议：

```text
C：不要使用概括性描述，增加原始信件引文
```

### 全局建议

普通 B/C 建议只影响当前节。

使用 `全局：` 前缀时，会影响当前节及后续章节：

```text
B：全局：所有直接引语必须能定位到具体原文
```

建议会写入本次运行的 `input.normalized.json`。优先级为：

```text
最新章节建议
> 最新全局建议
> 较早章节建议
> 较早全局建议
> 原始 problem
```

## 7. 一键生成模式

在开始时选择 `automatic`。

程序会：

1. 生成当前批次。
2. 内部自动选择 A。
3. 进入下一节。
4. 最后一节完成后自动渲染全部输出。

需要从逐步模式切换成一键模式时，可直接在 Codex 中说：

```text
后续切换为一键生成。
```

如果当前正有候选等待确认，切换后该候选会自动按 A 处理。

需要恢复逐步模式时说：

```text
后续切换回逐步确定。
```

新模式从下一个候选批次生效。

## 8. 中断后怎样继续

重新打开 Codex 后输入：

```text
$videoword
请检查并继续外层项目 zrsy7、输入项目 zrsy7 的未完成运行。
```

程序会执行运行快照检查。

如果状态是：

- `awaiting_batch_decision`：重新显示上次候选，等待 A/B/C，不重新生成。
- `retrieval_refresh_required`：重新检索后继续当前节。
- `section_saved`：从下一节继续。
- `completed`：运行已经完成。
- `invalidated`：输入、提示词、知识资料、索引、配置或修订发生变化，旧模型输出不能继续混用。

运行开始后，不要中途修改这些文件：

- 当前输入稿件。
- `propmt` 提示词。
- `zhishi`、`geng` 及其元数据。
- `corrections`。
- `config.yaml`。
- `.rag` 索引和清单。

确实需要修改时，应放弃或结束旧运行，再准备并开始新运行。

## 9. 最终输出在哪里

输出目录：

```text
word\<外层项目>\output\<输入项目>\<run-id>\fin\
```

例如：

```text
D:\videoword\word\zrsy7\output\zrsy7\20260725-120000-000\fin\
```

fin 中固定包含七类最终文件：

```text
<标题>_clean.md
<标题>_clean.txt
<标题>_clean.docx
<标题>_cited.md
<标题>_cited.docx
<标题>_citations.json
<标题>_validation.md
```

运行目录根部保留恢复、验证和重新渲染所需的中间产物：

```text
input.normalized.json
render-spec.json
run-manifest.json
sections\
batches\
```

文件作用：

- `clean`：干净正文，保留必要的 `【待确定】` 和 `【冲突】`。
- `cited`：句子级脚注引用版本。
- `citations.json`：完整机器可读引用记录。
- `validation.md`：缺少支撑、冲突和其他验证问题。
- `input.normalized.json`：原始稿件的结构化形式及运行中的反馈更新。
- `run-manifest.json`：本次运行冻结的输入、提示词、配置和知识快照。

最新成功运行记录：

```text
word\<外层项目>\output\<输入项目>\latest.json
```

日志目录：

```text
word\<外层项目>\logs\<输入项目>\<run-id>\
```

## 10. 知识资料转换和共享缓存

转换后的项目 Markdown 位于：

```text
word\<外层项目>\.rag\markdown\zhishi
word\<外层项目>\.rag\markdown\geng
```

不会把 Markdown 写到原始 PDF、DOCX 或 XLSX 旁边。

跨项目共享转换缓存位于：

```text
D:\videoword\.runtime\document-cache
```

复用依据不是文件名，而是：

- 文件 SHA-256。
- 使用的解析器。
- 转换器版本。
- 转换配置指纹。

所以：

- 同一文件换名字或放到另一个项目，可以复用。
- 同名文件内容变化，会重新解析。
- MinerU 配置或版本变化，会重新解析。
- 删除最后一个引用该内容的源文件后，共享转换缓存会清理。
- `.runtime\models` 中的共享模型不会随项目删除。

## 11. 手动 CLI 快速参考

正常生成建议交给 `$videoword` Skill。以下命令主要用于检查和排错。

先进入工作区：

```powershell
Set-Location D:\videoword
```

### 初始化目录

```powershell
.\run_videoword.ps1 init zrsy7
```

### 整理并同步输入项目

```powershell
.\run_videoword.ps1 sync-inputs zrsy7
```

### 列出输入项目

```powershell
.\run_videoword.ps1 list-inputs zrsy7
```

### 转换知识资料并建立索引

```powershell
.\run_videoword.ps1 prepare zrsy7 --scope all
```

只准备其中一类：

```powershell
.\run_videoword.ps1 prepare zrsy7 --scope zhishi
.\run_videoword.ps1 prepare zrsy7 --scope geng
```

出现降级或质量风险后，先阅读程序返回的具体文件和风险。用户明确确认后才使用对应参数：

```powershell
.\run_videoword.ps1 prepare zrsy7 --scope all --approve-native-pdf
.\run_videoword.ps1 prepare zrsy7 --scope all --approve-quality
.\run_videoword.ps1 prepare zrsy7 --scope all --approve-mineru-low-memory
```

不要为了消除报错而直接添加这些参数。

### 检查共享 RAG 模型

```powershell
.\run_videoword.ps1 verify-rag zrsy7
```

### 查看项目状态

```powershell
.\run_videoword.ps1 status zrsy7
```

### 开始逐步运行

```powershell
.\run_videoword.ps1 begin-run zrsy7 `
  --input-project zrsy7 `
  --unsupported-policy mark `
  --review-mode stepwise
```

### 开始一键运行

```powershell
.\run_videoword.ps1 begin-run zrsy7 `
  --input-project zrsy7 `
  --unsupported-policy delete `
  --review-mode automatic
```

`begin-run` 只创建并冻结运行状态，后续模型节点仍由当前 Codex 对话执行。

### 检查能否恢复

```powershell
.\run_videoword.ps1 check-run zrsy7 --input-project zrsy7
```

### 手动提交 A/B/C

通常由 Codex 自动调用：

```powershell
.\run_videoword.ps1 review-batch zrsy7 `
  --input-project zrsy7 `
  --decision "B：补充燕妮的原始信件"
```

### 切换模式

```powershell
.\run_videoword.ps1 set-review-mode zrsy7 `
  --input-project zrsy7 `
  --mode automatic
```

或：

```powershell
.\run_videoword.ps1 set-review-mode zrsy7 `
  --input-project zrsy7 `
  --mode stepwise
```

### 回滚

```powershell
.\run_videoword.ps1 rollback zrsy7 `
  --input-project zrsy7 `
  --section-index 3
```

章节索引从 0 开始，`3` 表示第 4 节。回滚会立即删除该节及后续正文、批次和失效的最终输出，只保留哈希审计。

### 放弃未完成运行

```powershell
.\run_videoword.ps1 abandon-run zrsy7 --input-project zrsy7
```

这会立即删除该次运行文件和对应原运行日志，只保留最小审计。

## 12. 删除和改名规则

### 输入项目改名

如果输入项目目录改名，但其中起始文件内容未变，程序会通过唯一 SHA-256 识别，并同步改名对应的：

- 输出目录。
- 日志目录。
- 工作流状态。
- 运行锁。

如果同一个哈希对应多个新目录，程序会停止并报告歧义。

### 删除输入项目

删除：

```text
word\<外层项目>\input\<输入项目>
```

下次执行 `sync-inputs` 时，会立即同步删除该输入项目对应的：

- `output`。
- `logs`。
- `.workflow-state`。
- 运行锁。

这是永久删除机制。需要恢复时，重新放入稿件并开始新运行。

### 删除整个外层项目

删除整个：

```text
word\<外层项目>
```

会一起删除该项目的资料、索引、日志、状态和输出。不会删除：

- `.runtime\models`。
- `.runtime\mineru-env`。
- 仍被其他项目引用的共享转换缓存。

## 13. 常见问题

### 13.1 `$videoword` 没有出现

确认实际 Skill 目录存在：

```text
C:\Users\34577\.codex\skills\videoword\SKILL.md
```

关闭并重新打开 Codex，使 Skill 清单重新加载。

### 13.2 显示没有输入项目

检查是否存在：

```text
word\<外层项目>\input\<输入项目>\<一份 DOCX、MD 或 TXT>
```

然后运行：

```powershell
.\run_videoword.ps1 sync-inputs <外层项目>
.\run_videoword.ps1 list-inputs <外层项目>
```

### 13.3 提示一个输入项目中有多份文件

每个输入项目只能保留一份起始稿件。其他参考资料应放进 `zhishi`，不能与起始稿件混放。

### 13.4 出现 `approval_required`

程序正在阻止自动降级。先查看：

- 涉及哪些文件。
- MinerU 为什么不可用。
- 会损失 OCR、版面、表格、公式还是语义检索能力。

只有接受风险后，才重新运行对应批准参数。

### 13.5 bge-m3 不可用

默认应先修复共享 BGE 模型。只有用户明确接受语义召回能力下降后，才允许 BM25-only。不要静默降级。

### 13.6 显示项目被锁定

说明另一个进程可能正在运行同一外层项目。不要直接删除锁：

1. 检查是否还有 Codex、Python、MinerU 或 RAG 进程。
2. 确认原进程已经结束。
3. 再处理陈旧锁。

### 13.7 `check-run` 显示快照失效

说明运行开始后，输入、提示词、知识资料、修订、配置或索引发生了变化。不要把旧模型输出与新资料混合，应放弃旧运行并开始新运行。

### 13.8 没有生成 DOCX

Markdown、TXT、引用 JSON 和验证文件仍可正常生成。DOCX 依赖 Pandoc；缺少时程序应明确报告，不会用尾注冒充原生脚注。

### 13.9 Markdown 在哪里

知识资料的标准化 Markdown：

```text
word\<外层项目>\.rag\markdown\zhishi
word\<外层项目>\.rag\markdown\geng
```

最终文章 Markdown：

```text
word\<外层项目>\output\<输入项目>\<run-id>\fin\
```

## 14. `zrsy7` 的直接使用示例

当前结构：

```text
word\zrsy7\
  input\
    zrsy6\
      澳门一二三事件导言稿json.docx
    zrsy7\
      第七期导言稿json.docx
  zhishi\
  geng\
  propmt\
```

要运行《第七期导言稿》，在 Codex 中输入：

```text
$videoword
请运行外层项目 zrsy7 中的输入项目 zrsy7。
先同步 input、zhishi 和 geng。
遇到 MinerU、解析质量或 BM25 降级时先告诉我风险并等待确认。
正文开始前询问我：
1. 没有 zhishi 支撑的内容是标记【待确定】还是删除；
2. 使用逐步确定还是一键生成。
```

要运行澳门稿件，把输入项目改成 `zrsy6`：

```text
$videoword
请运行外层项目 zrsy7 中的输入项目 zrsy6，并使用逐步确定模式。
```

不要同时运行 `zrsy6` 和 `zrsy7`。

## 15. 最短操作清单

只记住下面几步即可：

1. 把一篇 DOCX、MD 或 TXT 放进独立的 `input\<输入项目>`。
2. 把事实资料放进外层项目的 `zhishi`。
3. 把文风资料放进外层项目的 `geng`。
4. 在 Codex 中调用 `$videoword` 并指定外层项目和输入项目。
5. 对所有解析和检索降级先看风险，再决定是否确认。
6. 选择 `【待确定】` 的处理策略。
7. 选择逐步或一键生成。
8. 逐步模式按 A/B/C 操作。
9. 最终文件在 `output\<输入项目>\<run-id>\fin`。
