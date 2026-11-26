"""Bounded parallel reads for validated, public HTTP media."""

from __future__ import annotations

import re
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextvars import copy_context

import requests

from software_app.core.adapter import TaskCancelled
from software_app.core.bandwidth import limited_chunks
from software_app.core.task_control import task_cancelled


MIN_SEGMENTED_BYTES = 64 * 1024 * 1024
SEGMENT_CONNECTIONS = 3


class _RangeMismatch(Exception):
    pass


def segment_validator(response, size: int) -> str:
    etag = str(response.headers.get("ETag") or "").strip()
    if (
        response.status_code == 200
        and size >= MIN_SEGMENTED_BYTES
        and response.headers.get("Accept-Ranges", "").strip().lower() == "bytes"
        and response.headers.get("Content-Encoding", "identity").strip().lower() in {"", "identity"}
        and re.fullmatch(r'"[^"\r\n]+"', etag)
    ):
        return etag
    return ""


def _write_segment(open_segment, path, start, end, total, etag, cancel_event, abort):
    if task_cancelled(cancel_event):
        raise TaskCancelled("任务已取消")
    headers = {"Range": f"bytes={start}-{end}", "If-Range": etag, "Accept-Encoding": "identity"}
    with open_segment(headers) as response:
        response.raise_for_status()
        length = end - start + 1
        if (
            response.status_code != 206
            or response.headers.get("Content-Range", "").strip().lower() != f"bytes {start}-{end}/{total}"
            or response.headers.get("ETag", "").strip() != etag
            or response.headers.get("Content-Encoding", "identity").strip().lower() not in {"", "identity"}
            or response.headers.get("Content-Length", str(length)).strip() != str(length)
        ):
            raise _RangeMismatch
        remaining = length
        with path.open("r+b") as output:
            output.seek(start)
            for chunk in limited_chunks(response, cancel_event):
                if task_cancelled(cancel_event):
                    raise TaskCancelled("任务已取消")
                if abort.is_set():
                    return
                if not chunk:
                    continue
                remaining -= len(chunk)
                if remaining < 0:
                    raise _RangeMismatch
                output.write(chunk)
        if remaining:
            raise _RangeMismatch


def download_segments(open_segment, path, total: int, etag: str, cancel_event) -> bool:
    """Write to a private temporary file only; discard it on any incompatible segment."""
    with path.open("wb") as output:
        output.truncate(total)
    abort = threading.Event()
    fallback = False
    rate_error = None
    with ThreadPoolExecutor(max_workers=SEGMENT_CONNECTIONS, thread_name_prefix="webpage-range") as pool:
        futures = [
            pool.submit(copy_context().run, _write_segment, open_segment, path,
                        total * index // SEGMENT_CONNECTIONS, total * (index + 1) // SEGMENT_CONNECTIONS - 1,
                        total, etag, cancel_event, abort)
            for index in range(SEGMENT_CONNECTIONS)
        ]
        for future in as_completed(futures):
            try:
                future.result()
            except (_RangeMismatch, requests.RequestException) as exc:
                abort.set()
                fallback = True
                response = getattr(exc, "response", None)
                if getattr(response, "status_code", None) in {429, 503}:
                    rate_error = exc
            except BaseException:
                abort.set()
                raise
    if task_cancelled(cancel_event):
        raise TaskCancelled("任务已取消")
    if rate_error is not None:
        raise rate_error
    return not fallback
