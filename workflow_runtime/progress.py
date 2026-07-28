from __future__ import annotations

import sys
import time
from datetime import datetime
from typing import Any, Callable

from .logging_utils import RunLogger


ProgressCallback = Callable[[str], None]


class ProgressReporter:
    """Write detailed JSONL events and a compact live console view."""

    def __init__(self, logger: RunLogger, console: bool = False):
        self.logger = logger
        self.console = console
        self._log_progress: dict[tuple[str, str], tuple[int, int]] = {}
        self._console_progress: dict[tuple[str, str], tuple[int, float]] = {}
        self._console_line_open = False

    def __call__(self, event: str, **details: Any) -> None:
        progress = self._progress_value(event, details)
        if self.logger.debug or progress is None or self._should_log_progress(event, details, progress):
            self.logger.event(event, **details)
        if not self.console:
            return
        if progress is not None and not self._should_show_progress(event, details, progress):
            return
        message = self._message(event, details)
        if message:
            timestamp = datetime.now().strftime("%H:%M:%S")
            if progress is not None:
                print(f"\r[{timestamp}] {message}   ", file=sys.stderr, end="", flush=True)
                self._console_line_open = True
            else:
                if self._console_line_open:
                    print(file=sys.stderr)
                    self._console_line_open = False
                print(f"[{timestamp}] {message}", file=sys.stderr, flush=True)

    @staticmethod
    def _progress_value(event: str, data: dict[str, Any]) -> tuple[int, int] | None:
        fields = {
            "api_upload_progress": ("bytes_sent", "bytes_total"),
            "api_download_progress": ("bytes_received", "bytes_total"),
            "embedding_progress": ("current", "total"),
        }.get(event)
        if fields is None:
            return None
        return int(data.get(fields[0], 0)), max(1, int(data.get(fields[1], 1)))

    @staticmethod
    def _progress_key(event: str, data: dict[str, Any]) -> tuple[str, str]:
        return event, str(data.get("path") or data.get("scope") or "")

    def _should_log_progress(self, event: str, data: dict[str, Any], progress: tuple[int, int]) -> bool:
        current, total = progress
        key = self._progress_key(event, data)
        bucket = min(10, current * 10 // total)
        previous = self._log_progress.get(key)
        if previous is None or current < previous[1] or bucket > previous[0] or current >= total:
            self._log_progress[key] = (bucket, current)
            return True
        return False

    def _should_show_progress(self, event: str, data: dict[str, Any], progress: tuple[int, int]) -> bool:
        current, total = progress
        key = self._progress_key(event, data)
        percent = min(100, current * 100 // total)
        now = time.monotonic()
        previous = self._console_progress.get(key)
        if previous is None or percent > previous[0] or now - previous[1] >= 2 or current >= total:
            self._console_progress[key] = (percent, now)
            return True
        return False

    @staticmethod
    def _bar(current: int, total: int, width: int = 24) -> str:
        total = max(1, total)
        current = max(0, min(current, total))
        filled = round(width * current / total)
        percent = round(100 * current / total)
        return f"[{'#' * filled}{'-' * (width - filled)}] {current}/{total} {percent:3d}%"

    def _message(self, event: str, data: dict[str, Any]) -> str | None:
        path = data.get("path", "")
        if event == "scope_scan_started":
            return f"扫描 {data['scope']}：发现 {data['total']} 个支持的文件"
        if event == "file_started":
            return f"{self._bar(data['current'], data['total'])} 检查 {path}"
        if event == "file_unchanged":
            return f"缓存命中：{path}"
        if event == "file_deleted":
            return f"已同步删除派生文件和缓存引用：{path}"
        if event == "parser_selected":
            return f"解析器 {data['parser']}：{path}（{data.get('reason', '')}）"
        if event == "api_pdf_preflight":
            size_mb = data["size_bytes"] / 1024 / 1024
            return f"MinerU API 预检：{path}，{data['page_count']} 页，{size_mb:.1f} MB"
        if event == "api_split_started":
            return f"PDF 超出 API 单任务限制，开始分片：{path}，每片最多 {data['split_pages']} 页"
        if event == "api_split_part_ready":
            size_mb = data["size_bytes"] / 1024 / 1024
            return f"{self._bar(data['current'], data['total'])} 分片就绪：{path}，{size_mb:.1f} MB"
        if event == "api_split_submission_deferred":
            return f"超限 PDF 将在正式转换时一次分片并并行提交：{path}（{data['page_count']} 页）"
        if event == "api_upload_attempt":
            return f"MinerU 上传第 {data['attempt']}/{data['max_attempts']} 次：{path}"
        if event == "api_upload_progress":
            return f"{self._bar(data['bytes_sent'], data['bytes_total'])} 上传 {path}"
        if event == "api_upload_completed":
            return f"MinerU 上传完成：{path}"
        if event == "api_upload_retry":
            return f"上传连接中断，将重新签发地址后重试：{path}（{data.get('reason', '')}）"
        if event == "api_upload_failed":
            return f"上传重试耗尽：{path}（{data.get('reason', '')}）"
        if event == "api_batch_submitted":
            return f"MinerU API 批次已创建：{data['file_count']} 个文件，任务 {data['batch_id']}"
        if event == "api_task_state":
            return f"MinerU API {data['state']}：{path}，已等待 {data.get('elapsed_seconds', 0)} 秒"
        if event == "api_task_resumed":
            return f"继续已有 MinerU API 任务：{path}，任务 {data['batch_id']}"
        if event == "api_incomplete_state_discarded":
            return f"已丢弃未完成的旧上传状态：{path}"
        if event == "api_source_submission_failed":
            return f"该文件预提交失败，其他文件继续：{path}（{data.get('reason', '')}）"
        if event == "api_submission_failed":
            return f"MinerU API 批量提交失败：{data['reason']}"
        if event == "api_download_progress":
            return f"{self._bar(data['bytes_received'], data['bytes_total'])} 下载解析结果 {path}"
        if event == "api_download_retry":
            return f"解析结果下载中断，准备重试：{path}（{data.get('reason', '')}）"
        if event == "api_download_failed":
            return f"解析结果下载失败：{path}（{data.get('reason', '')}）"
        if event == "api_task_failed":
            return f"MinerU 服务端解析失败：{path}（{data.get('reason', '')}）"
        if event == "api_result_cache_hit":
            return f"复用已完成的分片解析结果：{path}"
        if event == "api_result_cache_discarded":
            return f"已删除损坏的分片结果缓存：{path}"
        if event == "api_split_merge_ready":
            return f"分片合并完成：{data['part_count']} 片，{data['block_count']} 个文本块"
        if event == "file_converted":
            return f"转换完成：{path}，{data.get('block_count', 0)} 个文本块"
        if event == "file_failed":
            return f"转换失败：{path}；{data.get('reason', '')}"
        if event == "index_chunks":
            return f"RAG 分块完成：{data['scope']}，{data['chunk_count']} 块"
        if event == "embedding_progress":
            eta = data.get("eta_seconds")
            eta_text = f"，预计剩余 {eta // 60} 分 {eta % 60} 秒" if isinstance(eta, int) else "，正在估算剩余时间"
            return f"{self._bar(data['current'], data['total'])} 向量化 {data['scope']}{eta_text}"
        if event == "index_completed":
            return f"RAG 索引完成：{data['scope']}，{data['chunk_count']} 块"
        if event == "watch_started":
            return f"开始监听 {data['project']}，每 {data['poll_seconds']} 秒检查一次"
        if event == "watch_change_detected":
            return f"检测到更新：新增/修改 {data['changed']}，删除 {data['deleted']}"
        if event == "watch_waiting_for_stable_files":
            return f"等待 {data['count']} 个文件复制完成"
        if event == "watch_idle":
            return "未发现变化，继续监听"
        if event == "prepare_completed":
            return f"预处理结束：{data['status']}"
        return None
