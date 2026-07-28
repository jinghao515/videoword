---
name: videoword
description: Run the reconstructed local videoword workflow with the current Codex conversation model. Use for projects under the workspace word directory that contain input, zhishi, geng, and numbered prompt files.
---

# videoword Workflow

## Runtime boundary

The Python runtime owns input-project synchronization, DOCX normalization, shared conversion cache, MinerU, RAG, locks, logs, snapshots, batch state, citations, validation, and output rendering. The current Codex conversation model executes all numbered model prompts. Do not call the original Coze workflow or the model names preserved in its export.

Find the workspace through `.videoword-root` or `VIDEOWORD_ROOT`. Invoke commands with:

```text
powershell -ExecutionPolicy Bypass -File <workspace>/run_videoword.ps1 ...
```

Persist workspace-relative paths only.

## Input projects

An outer project shares knowledge and prompts. Each first-level directory below `input` is one independent article:

```text
word/<project>/
  input/<input-project>/<one DOCX|MD|TXT>
  zhishi/
  geng/
  propmt/
  output/<input-project>/<run-id>/
    fin/
  logs/<input-project>/<run-id>/
  .workflow-state/<input-project>.json
```

Before doing any model work:

1. Run `init <project>`.
2. Run `sync-inputs <project>`.
3. Run `list-inputs <project>`.
4. If more than one input project is ready and the user did not identify one, list them and ask which single article to run.
5. Run `prepare <project> --scope all`.

A supported file directly under `input` is moved into a same-stem directory. A same-name directory collision stops synchronization. A missing registered input project immediately deletes its matching output, logs, state, and run lock. A unique unchanged source hash identifies a directory rename and renames the associated paths. Never run more than one input project at a time.

`zhishi` and `geng` conversion is content-addressed across all projects by source SHA-256, parser, converter version, and configuration fingerprint. Project Markdown remains in `.rag/markdown`; shared reusable artifacts live in `.runtime/document-cache`. Removing the final source reference removes the shared artifact. Shared MinerU and BGE models are never project-owned.

## Preparation approvals

Never silently downgrade parsing or retrieval.

- Ask before `--approve-native-pdf`.
- Ask before `--approve-quality`.
- Ask before `--approve-mineru-low-memory`.
- Prefer the shared bge-m3 plus bge-reranker-v2-m3 models.
- If bge-m3 is unavailable, ask before `--allow-bm25-only`.
- A reranker-only failure may continue semantic plus BM25 fusion with an explicit warning.

## Run initialization

Ask these two questions once for every new article run:

1. Should unsupported factual claims be marked `【待确定】` or deleted?
2. Should body generation be `stepwise` or `automatic`?

Then run:

```text
begin-run <project> --input-project <name> --unsupported-policy mark|delete --review-mode stepwise|automatic
```

The source DOCX, MD, or TXT is not modified. The deterministic structured form is written to:

```text
output/<input-project>/<run-id>/input.normalized.json
```

Inline field joins such as `...must:无` are repaired and recorded in `normalization_warnings`. Missing required fields, an invalid positive `num`, or a `type` that selects zero or two generation branches stops the run. User feedback is later persisted in this normalized JSON.

Before resuming, call:

```text
check-run <project> --input-project <name>
```

If the frozen source, prompts, config, corrections, knowledge metadata, manifest, or indexes changed, do not reuse old model output. If status is `awaiting_batch_decision`, redisplay the stored candidate and wait for its A/B/C decision; do not regenerate it.

## Retrieval and model nodes

Use one `zhishi` retrieval and one `geng` retrieval. `zhishi` alone supports historical facts; `geng` is style material and cannot support factual claims. Level-0 sources are leads only. Preserve every source path, chunk ID, score, heading, precise locator, trust, parser quality, and excerpt.

Read and execute the ten numbered files under `propmt` in the reconstructed order. Use the current Codex conversation model for every model node. If `type` is ambiguous, stop. At node 10, replace an original span only at confidence at least 0.9.

Evidence is attached to atomic factual sentences before prose expansion. Mark claims without concrete `zhishi` support as `【待确定】` only when the run policy is `mark`. For `【冲突】`, keep one version only when a uniquely highest-credibility source exists; otherwise omit the claim and record it in validation.

## Batch review

After generating each body batch, create:

- clean Markdown shown to the user;
- cited Markdown retained on disk;
- compact validation summary;
- structured section spec with sentence-level evidence.

Stage it:

```text
stage-batch <project> --input-project <name> --section-index <zero-based> \
  --clean-file <clean.md> --cited-file <cited.md> \
  --sources-file <sources.json> --validation-file <validation.json> \
  --section-spec <section-spec.json> --retrieval-file <retrieval.json>
```

In `stepwise` mode show the clean candidate, `【待确定】` / `【冲突】` positions, and compact validation. Ask for exactly one choice:

- A: keep this batch and move to the next section.
- B: keep this batch, perform fresh RAG retrieval, and continue the same section.
- C: discard this candidate immediately, perform fresh RAG retrieval, and continue the same section.

The user may append feedback to B or C, for example `B：补充燕妮原文，减少后续事件`. Pass the feedback in the same decision or with `--feedback`. Prefix `全局：` to apply it to the current and later sections. Effective `problem` priority is latest section feedback, latest global feedback, older section feedback, older global feedback, then `problem_original`.

```text
review-batch <project> --input-project <name> --decision "B：补充原文"
```

There is no hard retry limit; warn at attempt 10. B retains earlier batches. C may retrieve the same highest-trust evidence again. On the last section, A automatically renders final outputs.

In `automatic` mode, `stage-batch` internally chooses A for every batch. It does not bypass parsing, MinerU, quality, BM25, type, input, missing-model, or snapshot-invalidity gates.

Switch modes with:

```text
set-review-mode <project> --input-project <name> --mode stepwise|automatic
```

Switching stepwise to automatic while a candidate is pending applies A to that candidate. Switching automatic to stepwise takes effect on the next candidate.

## Recovery and deletion

Rollback is explicit and is not a fourth review choice:

```text
rollback <project> --input-project <name> --section-index <zero-based>
```

It immediately deletes invalidated current and later content while retaining hashes in audit state.

Abandon an incomplete run with:

```text
abandon-run <project> --input-project <name>
```

It immediately deletes run files and the matching original run log, retaining minimal hash audit only. Do not remove stale locks without confirming that their process is gone.

## Outputs

Every successful run writes clean and cited Markdown/DOCX, clean TXT, citation JSON, and validation Markdown under:

```text
output/<input-project>/<run-id>/fin/
```

Run manifests, normalized input, render specs, sections, and batches remain in the run directory outside `fin`.

`output/<input-project>/latest.json` identifies the latest successful run. Citations are sentence-level footnotes with precise source locators. Never fabricate evidence, paths, model calls, or completed output files.

## Reference

Read `references/workflow-reference.md` for exported node IDs and subflow behavior. Use `scripts/sync_workflow_prompts.py` only for a newer Coze export.
