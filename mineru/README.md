# MinerU shared configuration

This directory is shared by every project below `word`.
The `prepare_videoword.bat` and `prepare_videoword.ps1` launchers prepare or
watch project `zhishi` and `geng`; they resolve the workspace from this
directory's parent.

- `config.json` contains non-secret API and parser policy.
- `.env` contains `MINERU_API_TOKEN` and must remain local.
- API task recovery files are written to `.runtime/mineru-api-tasks`.
- Completed PDF-part results are kept temporarily in `.runtime/mineru-api-results`
  until every part of the source PDF has been merged successfully.
- Parsed Markdown remains project-owned under `word/<project>/.rag/markdown`.
- Reusable converted artifacts remain in `.runtime/document-cache`.

The default `hybrid` strategy uses native parsing for TXT, Markdown, CSV, XLSX,
DOCX, and PDFs with a usable text layer. Scanned PDFs and images use MinerU API
when the token is configured; otherwise the existing local MinerU adapter is
used and its approval rules remain active.

API uploads use one independently recoverable source at a time. A disconnected
upload is retried with a newly issued pre-signed URL. PDFs above 200 pages or
190 MB are physically split into parts of at most 150 pages, parsed separately,
and merged back into one Markdown document with original page locators.

Run one preparation pass:

```powershell
powershell -ExecutionPolicy Bypass -File .\prepare_videoword.ps1 -Project zrsy7 -Mode Once
```

Keep watching for additions, edits, and deletions:

```powershell
powershell -ExecutionPolicy Bypass -File .\prepare_videoword.ps1 -Project zrsy7 -Mode Watch
```

Stop watch mode with Ctrl+C. Detailed JSONL events are stored under the
project's `logs/<run-id>/events.jsonl` directory.
