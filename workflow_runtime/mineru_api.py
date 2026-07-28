from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import requests

from .documents import (
    CONVERTER_VERSION,
    Block,
    ConversionError,
    ConvertedDocument,
    converted_from_mineru_output,
)


EventCallback = Callable[..., None]


def _read_json(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return default


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def load_dotenv(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw_line in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip("\"'")
        if key:
            values[key] = value
    return values


def load_mineru_settings(root: Path, conversion: dict[str, Any]) -> dict[str, Any]:
    configured = Path(str(conversion.get("mineru_settings", "mineru/config.json")))
    path = configured if configured.is_absolute() else root / configured
    settings = _read_json(path, {})
    settings["_settings_path"] = str(path)
    env_path = Path(str(settings.get("env_file", "mineru/.env")))
    if not env_path.is_absolute():
        env_path = root / env_path
    env_values = load_dotenv(env_path)
    token_name = str(settings.get("token_env", "MINERU_API_TOKEN"))
    settings["_token"] = os.environ.get(token_name) or env_values.get(token_name, "")
    settings["_env_path"] = str(env_path)
    return settings


class MinerUApiAdapter:
    def __init__(
        self,
        root: Path,
        conversion: dict[str, Any],
        *,
        progress: EventCallback | None = None,
    ):
        self.root = root
        self.settings = load_mineru_settings(root, conversion)
        self.progress = progress or (lambda *_args, **_kwargs: None)
        self.token = str(self.settings.get("_token", "")).strip()
        self.enabled = bool(self.settings.get("enabled", True))
        self.base_url = str(self.settings.get("base_url", "https://mineru.net/api/v4")).rstrip("/")
        self.poll_seconds = max(2, int(self.settings.get("poll_seconds", 10)))
        self.timeout_seconds = max(60, int(self.settings.get("timeout_minutes", 180)) * 60)
        self.upload_timeout_seconds = max(300, int(self.settings.get("upload_timeout_seconds", 1800)))
        self.upload_retries = max(1, min(10, int(self.settings.get("upload_retries", 3))))
        self.download_retries = max(1, min(10, int(self.settings.get("download_retries", 3))))
        self.retry_base_seconds = max(1, min(30, int(self.settings.get("retry_base_seconds", 2))))
        self.model_version = str(self.settings.get("model_version", "pipeline"))
        self.batch_size = max(1, min(20, int(self.settings.get("batch_size", 1))))
        self.language = str(self.settings.get("language", conversion.get("mineru_language", "ch")))
        self.formula_enable = bool(self.settings.get("formula_enable", conversion.get("mineru_formula_enable", True)))
        self.table_enable = bool(self.settings.get("table_enable", conversion.get("mineru_table_enable", True)))
        self.max_api_pages = max(1, min(200, int(self.settings.get("max_api_pages", 200))))
        self.split_pages = max(1, min(self.max_api_pages, int(self.settings.get("split_pages", 150))))
        self.max_api_bytes = int(float(self.settings.get("max_api_file_mb", 190)) * 1024 * 1024)
        self.task_dir = root / str(self.settings.get("task_state_dir", ".runtime/mineru-api-tasks"))
        self.result_dir = root / str(self.settings.get("segment_result_dir", ".runtime/mineru-api-results"))
        configured_python = Path(str(conversion.get("pdf_probe_python", "")))
        self.pdf_python = configured_python if configured_python.is_absolute() else root / configured_python

    @property
    def ready(self) -> bool:
        return self.enabled and bool(self.token)

    def unavailable_reason(self) -> str:
        if not self.enabled:
            return "MinerU API is disabled in mineru/config.json"
        if not self.token:
            return f"MinerU API token is missing; set it in {self.settings.get('_env_path')}"
        return "MinerU API is unavailable"

    def _api(self, method: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        result: dict[str, Any] | None = None
        for attempt in range(4):
            request = urllib.request.Request(
                f"{self.base_url}{path}",
                data=body,
                method=method,
                headers={
                    "Authorization": f"Bearer {self.token}",
                    "Content-Type": "application/json",
                    "User-Agent": "videoword/0.4",
                },
            )
            try:
                with urllib.request.urlopen(request, timeout=60) as response:
                    result = json.loads(response.read().decode("utf-8"))
                break
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", errors="replace")[:1000]
                if exc.code not in {429, 500, 502, 503, 504} or attempt == 3:
                    raise ConversionError(f"MinerU API HTTP {exc.code}: {detail}") from exc
                retry_after = exc.headers.get("Retry-After")
                delay = int(retry_after) if retry_after and retry_after.isdigit() else 2**attempt
                time.sleep(min(30, delay))
            except (urllib.error.URLError, TimeoutError) as exc:
                if attempt == 3:
                    raise ConversionError(f"MinerU API request failed: {exc}") from exc
                time.sleep(2**attempt)
            except json.JSONDecodeError as exc:
                raise ConversionError(f"MinerU API returned invalid JSON: {exc}") from exc
        if result is None:
            raise ConversionError("MinerU API request failed without a response")
        if result.get("code") not in (None, 0):
            raise ConversionError(f"MinerU API rejected the request: {result.get('msg') or result.get('message')}")
        return result.get("data", result)

    def _upload(self, url: str, path: Path, source_ref: str) -> None:
        total = path.stat().st_size
        sent = 0
        chunk_size = 4 * 1024 * 1024

        class UploadStream:
            def __init__(self, source: Path):
                self.handle = source.open("rb")

            def read(self, size: int = -1) -> bytes:
                nonlocal sent
                requested = chunk_size if size < 0 else min(size, chunk_size)
                data = self.handle.read(requested)
                if data:
                    sent += len(data)
                    self_outer.progress(
                        "api_upload_progress",
                        path=source_ref,
                        bytes_sent=sent,
                        bytes_total=total,
                    )
                return data

            def close(self) -> None:
                self.handle.close()

        self_outer = self
        stream = UploadStream(path)
        try:
            # The pre-signed OSS URL must not receive MinerU authorization or Content-Type headers.
            response = requests.put(
                url,
                data=stream,
                headers={"Content-Length": str(total)},
                timeout=(30, self.upload_timeout_seconds),
            )
            try:
                if not response.ok:
                    detail = response.text[:1000]
                    raise ConversionError(f"MinerU upload failed with HTTP {response.status_code}: {detail}")
            finally:
                response.close()
        except requests.RequestException as exc:
            raise ConversionError(f"MinerU upload failed: {exc}") from exc
        finally:
            stream.close()

    def _request_batch(self, path: Path, source_hash: str) -> tuple[str, str]:
        payload = {
            "files": [{"name": path.name, "data_id": source_hash}],
            "model_version": self.model_version,
            "language": self.language,
            "enable_formula": self.formula_enable,
            "enable_table": self.table_enable,
        }
        data = self._api("POST", "/file-urls/batch", payload)
        batch_id = str(data.get("batch_id", ""))
        file_urls = data.get("file_urls") or []
        if not batch_id or not file_urls:
            raise ConversionError("MinerU API did not return batch_id and file_urls")
        selected = next(
            (
                item
                for item in file_urls
                if isinstance(item, dict) and str(item.get("data_id", "")) == source_hash
            ),
            file_urls[0],
        )
        upload_url = selected.get("url") if isinstance(selected, dict) else selected
        if not upload_url:
            raise ConversionError("MinerU API returned an empty upload URL")
        return batch_id, str(upload_url)

    def _task_path(self, task_key: str) -> Path:
        return self.task_dir / f"{task_key}.json"

    def _result_path(self, task_key: str) -> Path:
        return self.result_dir / f"{task_key}.zip"

    def _ensure_uploaded(
        self,
        path: Path,
        task_key: str,
        source_ref: str,
        *,
        page_start: int | None = None,
        page_end: int | None = None,
    ) -> bool:
        state_path = self._task_path(task_key)
        state = _read_json(state_path, {})
        if state.get("upload_completed") and state.get("batch_id"):
            self.progress("api_task_resumed", path=source_ref, batch_id=state["batch_id"])
            return False
        if state:
            state_path.unlink(missing_ok=True)
            self.progress("api_incomplete_state_discarded", path=source_ref)

        last_error: Exception | None = None
        for attempt in range(1, self.upload_retries + 1):
            try:
                batch_id, upload_url = self._request_batch(path, task_key)
                _write_json(
                    state_path,
                    {
                        "source_hash": task_key,
                        "source_name": path.name,
                        "source_ref": source_ref,
                        "batch_id": batch_id,
                        "upload_completed": False,
                        "upload_attempt": attempt,
                        "page_start": page_start,
                        "page_end": page_end,
                        "created_at": datetime.now(timezone.utc).isoformat(),
                    },
                )
                self.progress(
                    "api_upload_attempt",
                    path=source_ref,
                    attempt=attempt,
                    max_attempts=self.upload_retries,
                    batch_id=batch_id,
                )
                self._upload(upload_url, path, source_ref)
                state = _read_json(state_path, {})
                state["upload_completed"] = True
                state["updated_at"] = datetime.now(timezone.utc).isoformat()
                _write_json(state_path, state)
                self.progress("api_upload_completed", path=source_ref, batch_id=batch_id)
                return True
            except Exception as exc:
                last_error = exc
                state_path.unlink(missing_ok=True)
                if attempt < self.upload_retries:
                    self.progress(
                        "api_upload_retry",
                        path=source_ref,
                        attempt=attempt,
                        max_attempts=self.upload_retries,
                        reason=str(exc),
                    )
                    time.sleep(min(30, self.retry_base_seconds * (2 ** (attempt - 1))))
                else:
                    self.progress("api_upload_failed", path=source_ref, attempts=attempt, reason=str(exc))
        raise ConversionError(
            f"MinerU upload failed after {self.upload_retries} attempts: {last_error}"
        ) from last_error

    def _pdf_tool(self, arguments: list[str], timeout: int = 1800) -> dict[str, Any]:
        if not self.pdf_python.is_file():
            raise ConversionError(f"PDF split runtime is unavailable: {self.pdf_python}")
        process = subprocess.run(
            [str(self.pdf_python), str(Path(__file__).with_name("pdf_probe.py")), *arguments],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        if process.returncode != 0:
            detail = (process.stderr or process.stdout).strip()[:1000]
            raise ConversionError(f"PDF preflight/split failed: {detail}")
        try:
            return json.loads(process.stdout)
        except json.JSONDecodeError as exc:
            raise ConversionError("PDF preflight/split returned invalid JSON") from exc

    def _segment_key(self, source_hash: str, page_start: int, page_end: int) -> str:
        value = f"{source_hash}:pages:{page_start}-{page_end}:{self.model_version}:split-v1"
        return hashlib.sha256(value.encode("ascii")).hexdigest()

    def _source_parts(
        self,
        path: Path,
        source_hash: str,
        source_ref: str,
        temporary: Path,
    ) -> list[dict[str, Any]]:
        if path.suffix.lower() != ".pdf":
            return [{"path": path, "task_key": source_hash, "source_ref": source_ref, "split": False}]
        info = self._pdf_tool(["info", str(path)])
        page_count = int(info.get("page_count", 0))
        size_bytes = int(info.get("size_bytes", path.stat().st_size))
        if page_count <= 0:
            raise ConversionError("PDF has no pages or its page count cannot be determined")
        self.progress(
            "api_pdf_preflight",
            path=source_ref,
            page_count=page_count,
            size_bytes=size_bytes,
            max_pages=self.max_api_pages,
            max_bytes=self.max_api_bytes,
        )
        if page_count <= self.max_api_pages and size_bytes <= self.max_api_bytes:
            return [
                {
                    "path": path,
                    "task_key": source_hash,
                    "source_ref": source_ref,
                    "page_start": 1,
                    "page_end": page_count,
                    "split": False,
                }
            ]

        output = temporary / "parts"
        self.progress(
            "api_split_started",
            path=source_ref,
            page_count=page_count,
            size_bytes=size_bytes,
            split_pages=self.split_pages,
        )
        result = self._pdf_tool(
            [
                "split",
                str(path),
                str(output),
                "--max-pages",
                str(self.split_pages),
                "--max-bytes",
                str(self.max_api_bytes),
            ]
        )
        parts: list[dict[str, Any]] = []
        raw_parts = result.get("parts") or []
        for index, item in enumerate(raw_parts, start=1):
            page_start = int(item["page_start"])
            page_end = int(item["page_end"])
            part = {
                **item,
                "path": Path(str(item["path"])),
                "task_key": self._segment_key(source_hash, page_start, page_end),
                "source_ref": f"{source_ref} [pages {page_start}-{page_end}]",
                "split": True,
            }
            parts.append(part)
            self.progress(
                "api_split_part_ready",
                path=part["source_ref"],
                current=index,
                total=len(raw_parts),
                size_bytes=int(item["size_bytes"]),
            )
        if not parts:
            raise ConversionError("PDF splitting produced no parts")
        return parts

    def submit_many(self, sources: list[tuple[Path, str, str]]) -> dict[str, Any]:
        """Pre-upload each source independently so one failure cannot cancel the others."""
        submitted = 0
        resumed = 0
        deferred_split = 0
        segment_submitted = 0
        segment_resumed = 0
        failed: list[dict[str, str]] = []
        for path, source_hash, source_ref in sources:
            try:
                if path.suffix.lower() == ".pdf":
                    info = self._pdf_tool(["info", str(path)])
                    page_count = int(info.get("page_count", 0))
                    size_bytes = int(info.get("size_bytes", path.stat().st_size))
                    if page_count > self.max_api_pages or size_bytes > self.max_api_bytes:
                        deferred_split += 1
                        self.progress(
                            "api_split_submission_deferred",
                            path=source_ref,
                            page_count=page_count,
                            size_bytes=size_bytes,
                        )
                        continue
                with tempfile.TemporaryDirectory(prefix="videoword-mineru-parts-") as temporary:
                    parts = self._source_parts(path, source_hash, source_ref, Path(temporary))
                    source_had_submission = False
                    for part in parts:
                        did_submit = self._ensure_uploaded(
                            part["path"],
                            part["task_key"],
                            part["source_ref"],
                            page_start=part.get("page_start"),
                            page_end=part.get("page_end"),
                        )
                        source_had_submission = source_had_submission or did_submit
                        if did_submit:
                            segment_submitted += 1
                        else:
                            segment_resumed += 1
                    if source_had_submission:
                        submitted += 1
                    else:
                        resumed += 1
            except Exception as exc:
                failed.append({"path": source_ref, "reason": str(exc)})
                self.progress("api_source_submission_failed", path=source_ref, reason=str(exc))
        result: dict[str, Any] = {"submitted": submitted, "resumed": resumed, "total": len(sources)}
        if deferred_split:
            result["deferred_split"] = deferred_split
        if segment_submitted != submitted or segment_resumed != resumed:
            result["segments"] = {"submitted": segment_submitted, "resumed": segment_resumed}
        if failed:
            result["status"] = "partial_failure"
            result["failed"] = failed
        return result

    @staticmethod
    def _result_item(data: dict[str, Any], source_hash: str) -> dict[str, Any]:
        items = data.get("extract_result") or data.get("extract_results") or data.get("results") or []
        if isinstance(items, dict):
            items = [items]
        for item in items:
            if str(item.get("data_id", "")) == source_hash:
                return item
        return items[0] if items else data

    def _poll(self, batch_id: str, source_hash: str, source_ref: str) -> str:
        started = time.monotonic()
        last_state = None
        while True:
            data = self._api("GET", f"/extract-results/batch/{batch_id}")
            item = self._result_item(data, source_hash)
            state = str(item.get("state") or item.get("status") or "unknown").lower()
            elapsed = round(time.monotonic() - started)
            if state != last_state or elapsed % max(10, self.poll_seconds) < self.poll_seconds:
                self.progress(
                    "api_task_state",
                    path=source_ref,
                    batch_id=batch_id,
                    state=state,
                    elapsed_seconds=elapsed,
                )
                last_state = state
            if state in {"done", "completed", "success", "succeeded"}:
                url = item.get("full_zip_url") or item.get("zip_url") or item.get("result_url")
                if not url:
                    raise ConversionError("MinerU API task completed without a result ZIP URL")
                return str(url)
            if state in {"failed", "error", "cancelled", "canceled"}:
                reason = item.get("err_msg") or item.get("error") or item.get("message") or "unknown error"
                raise ConversionError(f"MinerU API task failed: {reason}")
            if time.monotonic() - started >= self.timeout_seconds:
                raise ConversionError(
                    f"MinerU API task timed out after {self.timeout_seconds // 60} minutes; batch_id={batch_id}"
                )
            time.sleep(self.poll_seconds)

    def _download(self, url: str, destination: Path, source_ref: str) -> None:
        last_error: Exception | None = None
        for attempt in range(1, self.download_retries + 1):
            destination.unlink(missing_ok=True)
            try:
                with requests.get(url, stream=True, timeout=(30, 300)) as response:
                    response.raise_for_status()
                    total = int(response.headers.get("Content-Length") or 0)
                    received = 0
                    with destination.open("wb") as handle:
                        for chunk in response.iter_content(chunk_size=1024 * 1024):
                            if not chunk:
                                continue
                            handle.write(chunk)
                            received += len(chunk)
                            self.progress(
                                "api_download_progress",
                                path=source_ref,
                                bytes_received=received,
                                bytes_total=max(total, received),
                            )
                return
            except (requests.RequestException, OSError) as exc:
                last_error = exc
                if attempt < self.download_retries:
                    self.progress(
                        "api_download_retry",
                        path=source_ref,
                        attempt=attempt,
                        max_attempts=self.download_retries,
                        reason=str(exc),
                    )
                    time.sleep(min(30, self.retry_base_seconds * (2 ** (attempt - 1))))
        destination.unlink(missing_ok=True)
        self.progress("api_download_failed", path=source_ref, reason=str(last_error))
        raise ConversionError(f"MinerU result download failed after {self.download_retries} attempts: {last_error}")

    @staticmethod
    def _safe_extract(archive: Path, output: Path) -> None:
        with zipfile.ZipFile(archive) as bundle:
            root = output.resolve()
            for member in bundle.infolist():
                target = (output / member.filename).resolve()
                try:
                    target.relative_to(root)
                except ValueError as exc:
                    raise ConversionError(f"Unsafe path in MinerU result ZIP: {member.filename}") from exc
            bundle.extractall(output)

    def _document_from_archive(
        self,
        archive: Path,
        source_hash: str,
        assets_dir: Path | None,
        raw_metadata_dir: Path | None,
    ) -> ConvertedDocument:
        with tempfile.TemporaryDirectory(prefix="videoword-mineru-result-") as temporary:
            output = Path(temporary) / "output"
            output.mkdir()
            try:
                self._safe_extract(archive, output)
            except zipfile.BadZipFile as exc:
                raise ConversionError("MinerU API result is not a valid ZIP file") from exc
            return converted_from_mineru_output(
                output,
                source_hash,
                parser="mineru-api",
                parser_version=f"api-{self.model_version}-{CONVERTER_VERSION}",
                assets_dir=assets_dir,
                raw_metadata_dir=raw_metadata_dir,
            )

    def _convert_one(
        self,
        path: Path,
        task_key: str,
        source_ref: str,
        assets_dir: Path | None,
        raw_metadata_dir: Path | None,
        *,
        page_start: int | None = None,
        page_end: int | None = None,
    ) -> ConvertedDocument:
        state_path = self._task_path(task_key)
        result_path = self._result_path(task_key)
        if result_path.is_file():
            try:
                document = self._document_from_archive(result_path, task_key, assets_dir, raw_metadata_dir)
                self.progress("api_result_cache_hit", path=source_ref)
                return document
            except ConversionError:
                result_path.unlink(missing_ok=True)
                self.progress("api_result_cache_discarded", path=source_ref)

        self._ensure_uploaded(
            path,
            task_key,
            source_ref,
            page_start=page_start,
            page_end=page_end,
        )
        state = _read_json(state_path, {})
        batch_id = str(state.get("batch_id", ""))
        if not batch_id:
            raise ConversionError(f"MinerU task state is missing a batch_id for {source_ref}")
        try:
            result_url = self._poll(batch_id, task_key, source_ref)
        except ConversionError as exc:
            if "task failed" in str(exc).lower():
                state_path.unlink(missing_ok=True)
                self.progress("api_task_failed", path=source_ref, batch_id=batch_id, reason=str(exc))
            raise
        with tempfile.TemporaryDirectory(prefix="videoword-mineru-download-") as temporary:
            archive = Path(temporary) / "result.zip"
            self._download(result_url, archive, source_ref)
            document = self._document_from_archive(archive, task_key, assets_dir, raw_metadata_dir)
            result_path.parent.mkdir(parents=True, exist_ok=True)
            staged = result_path.with_suffix(".zip.tmp")
            shutil.copy2(archive, staged)
            staged.replace(result_path)
        state_path.unlink(missing_ok=True)
        return document

    def _merge_parts(
        self,
        source_hash: str,
        parts: list[dict[str, Any]],
        documents: list[ConvertedDocument],
    ) -> ConvertedDocument:
        markdown_sections: list[str] = []
        blocks: list[Block] = []
        warnings: list[str] = []
        artifacts: dict[str, list[str]] = {"assets": [], "json": []}
        for index, (part, document) in enumerate(zip(parts, documents), start=1):
            page_start = int(part["page_start"])
            page_end = int(part["page_end"])
            markdown_sections.append(
                f"<!-- videoword pages {page_start}-{page_end} -->\n\n{document.markdown.strip()}"
            )
            for block in document.blocks:
                locator = dict(block.locator)
                if isinstance(locator.get("page_start"), int):
                    locator["page_start"] += page_start - 1
                else:
                    locator["page_start"] = page_start
                if isinstance(locator.get("page_end"), int):
                    locator["page_end"] += page_start - 1
                else:
                    locator["page_end"] = page_end
                blocks.append(
                    Block(
                        block_id=f"part-{index:04d}-{block.block_id}",
                        text=block.text,
                        heading=block.heading,
                        locator=locator,
                    )
                )
            warnings.extend(f"pages {page_start}-{page_end}: {warning}" for warning in document.warnings)
            for category, names in document.parser_artifacts.items():
                artifacts.setdefault(category, []).extend(f"part-{index:04d}/{name}" for name in names)
        quality = "warning" if warnings or any(document.quality != "ok" for document in documents) else "ok"
        self.progress("api_split_merge_ready", part_count=len(parts), block_count=len(blocks))
        return ConvertedDocument(
            source_hash=source_hash,
            parser="mineru-api-split",
            parser_version=f"api-{self.model_version}-split-v1-{CONVERTER_VERSION}",
            markdown="\n\n".join(markdown_sections).strip() + "\n",
            blocks=blocks,
            quality=quality,
            warnings=warnings,
            parser_artifacts=artifacts,
        )

    def convert(
        self,
        path: Path,
        source_hash: str,
        assets_dir: Path | None = None,
        raw_metadata_dir: Path | None = None,
        *,
        source_ref: str | None = None,
    ) -> ConvertedDocument:
        if not self.ready:
            raise ConversionError(self.unavailable_reason())
        source_ref = source_ref or path.name
        with tempfile.TemporaryDirectory(prefix="videoword-mineru-parts-") as temporary:
            parts = self._source_parts(path, source_hash, source_ref, Path(temporary))
            is_split = any(bool(part.get("split")) for part in parts)
            if is_split:
                for directory in (assets_dir, raw_metadata_dir):
                    if directory is not None and directory.exists():
                        shutil.rmtree(directory)
                # Submit every part before polling so MinerU can parse them concurrently.
                for part in parts:
                    self._ensure_uploaded(
                        part["path"],
                        part["task_key"],
                        part["source_ref"],
                        page_start=part.get("page_start"),
                        page_end=part.get("page_end"),
                    )
            documents: list[ConvertedDocument] = []
            for index, part in enumerate(parts, start=1):
                part_assets = assets_dir / f"part-{index:04d}" if is_split and assets_dir is not None else assets_dir
                part_metadata = (
                    raw_metadata_dir / f"part-{index:04d}"
                    if is_split and raw_metadata_dir is not None
                    else raw_metadata_dir
                )
                documents.append(
                    self._convert_one(
                        part["path"],
                        part["task_key"],
                        part["source_ref"],
                        part_assets,
                        part_metadata,
                        page_start=part.get("page_start"),
                        page_end=part.get("page_end"),
                    )
                )
            document = self._merge_parts(source_hash, parts, documents) if is_split else documents[0]
            for part in parts:
                self._result_path(part["task_key"]).unlink(missing_ok=True)
            return document
