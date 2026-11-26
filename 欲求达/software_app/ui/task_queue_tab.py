from __future__ import annotations

import json
import os
import threading
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from urllib.parse import urlsplit

from software_app.core.security import redact_sensitive_data, safe_error_message
from software_app.core.adapter import TaskCancelled
from software_app.core.collection_plan import collection_label
from software_app.core.person_config import settings_source
from software_app.ui.desktop_support import retry_route_for_task, bounded_int as _bounded_int
from software_app.ui.platform_config import PLATFORM_CONTENT_SCOPES, TASK_STATUS_LABELS
from software_app.ui.layout import ResponsiveToolbar, ScrollableControls, wrap_label


_LOGIN_PLATFORMS = {
    "twitter": "Twitter/X", "pixiv": "Pixiv", "jmcomic": "JMComic",
    "instagram": "Instagram", "ehentai": "E-Hentai 表站", "hentaipaw": "HentaiPaw",
}
_FILE_FAILURE_ADVANCE = {
    "disk_full": "请释放空间后重试，或选择空间足够的磁盘重新下载。",
    "file_permission": "请确认目录允许写入，或选择其他目录重试。",
    "file_busy": "请关闭占用文件的程序，再按原设置重试。",
    "file_conflict": "请检查同名文件，或选择其他目录重试。",
    "file_error": "请检查保存目录、剩余空间和文件占用情况。",
}


class TaskQueueTabMixin:
    def _build_tasks_tab(self) -> None:
        self._media_export_cancel = None
        self._task_follow_order: list[str] = []
        self._task_programmatic_selection: set[str] = set()
        self._task_detail_refresh_pending = False
        self._last_task_detail_render_at = 0.0
        self._task_active_media: dict[str, int] = {}
        self._task_last_activity: dict[str, str] = {}
        self._task_progress_state: dict[str, dict] = {}  # task_id -> {"current": int, "total": int, "status": str}
        self.task_activity_var = tk.StringVar(value="当前操作：等待任务")
        self.task_log_level_var = tk.StringVar(value="全部")
        self.task_log_search_var = tk.StringVar(value="")
        self.tasks_tab.columnconfigure(0, weight=1)
        self.tasks_tab.rowconfigure(1, weight=1)
        task_header = ttk.Frame(self.tasks_tab, style="FlatPanel.TFrame")
        task_header.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        task_header.columnconfigure(0, weight=1)
        ttk.Label(task_header, text="下载任务", style="Title.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Label(task_header, textvariable=self.task_summary_var, style="Small.TLabel").grid(row=0, column=1, sticky="e", padx=(8, 8))
        ttk.Button(task_header, text="刷新", width=0, style="Compact.TButton", command=self._refresh_tasks).grid(row=0, column=2, sticky="e")
        ttk.Button(task_header, text="恢复中断任务", width=0, style="Compact.TButton", command=self._restore_interrupted_tasks).grid(row=0, column=3, padx=(6, 0))
        ttk.Progressbar(task_header, variable=self.task_progress_var, maximum=100, mode="determinate").grid(row=1, column=0, columnspan=3, sticky="ew", pady=(7, 0))

        task_panes = ttk.Panedwindow(self.tasks_tab, orient=tk.VERTICAL)
        task_panes.grid(row=1, column=0, sticky="nsew")
        task_list_panel = ttk.Frame(task_panes, style="Panel.TFrame")
        task_list_panel.columnconfigure(0, weight=1)
        task_list_panel.rowconfigure(0, weight=1)
        columns = ("status", "module", "target", "activity", "updated")
        task_tree_frame, self.task_tree = self._create_scrollable_tree(task_list_panel, columns)
        self.task_tree.configure(selectmode="extended")
        self.task_tree.heading("status", text="状态")
        self.task_tree.heading("module", text="模块")
        self.task_tree.heading("target", text="目标")
        self.task_tree.heading("activity", text="当前操作")
        self.task_tree.heading("updated", text="更新时间")
        self.task_tree.column("status", width=110, stretch=False)
        self.task_tree.column("module", width=120, stretch=False)
        self.task_tree.column("target", width=420)
        self.task_tree.column("activity", width=300, minwidth=160)
        self.task_tree.column("updated", width=150, stretch=False)
        self.task_tree.tag_configure("running", background=self.palette["soft"])
        self.task_tree.tag_configure("paused", background="#fef9c3")
        self.task_tree.tag_configure("cancelling", background="#fff7ed")
        self.task_tree.tag_configure("failed", background="#fef2f2")
        self.task_tree.tag_configure("cancelled", background="#f5f5f4")
        self.task_tree.tag_configure("completed", background="#f0fdf4")
        self.task_tree.tag_configure("partial", background="#fff7ed")
        self.task_tree.bind("<<TreeviewSelect>>", self._task_selection_changed)
        self.task_tree.bind("<Double-Button-1>", self._use_double_clicked_task)
        task_tree_frame.grid(row=0, column=0, sticky="nsew")

        task_detail_panel = ttk.Frame(task_panes, style="Panel.TFrame", padding=(0, 8, 0, 0))
        task_detail_panel.columnconfigure(0, weight=1)
        task_detail_panel.rowconfigure(1, weight=1)
        detail_controls = ScrollableControls(task_detail_panel, style="Panel.TFrame")
        detail_controls.grid(row=0, column=0, sticky="ew")
        task_detail_panel.controls = detail_controls
        task_detail_panel.bind("<Configure>", lambda event: detail_controls.set_height_limit(max(50, event.height - 100)), add="+")
        detail_controls.content.bind("<Configure>", lambda _event: self.after_idle(lambda: self._keep_task_detail_visible(task_panes)), add="+")
        detail_header = ttk.Frame(detail_controls.content, style="FlatPanel.TFrame")
        detail_header.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        detail_header.columnconfigure(0, weight=1)
        task_selection = ttk.Label(detail_header, textvariable=self.task_detail_var, style="Small.TLabel")
        task_selection.grid(row=0, column=0, sticky="ew", pady=(0, 4))
        wrap_label(task_selection, detail_header)
        self.task_failure_panel = ttk.Frame(detail_header, style="FlatPanel.TFrame")
        self.task_failure_panel.columnconfigure(0, weight=1)
        self.task_failure_panel.grid(row=1, column=0, sticky="ew", pady=(0, 6))
        failure_note = ttk.Label(self.task_failure_panel, style="Small.TLabel")
        failure_note.grid(row=0, column=0, sticky="ew")
        wrap_label(failure_note, self.task_failure_panel)
        self.task_failure_note = failure_note
        self.task_failure_button = ttk.Button(self.task_failure_panel, width=0, style="Compact.TButton")
        self.task_failure_button.grid(row=1, column=0, sticky="w", pady=(4, 0))
        self.task_failure_panel.grid_remove()
        detail_actions = ResponsiveToolbar(detail_header, style="FlatPanel.TFrame", max_columns=6)
        detail_actions.grid(row=2, column=0, sticky="ew")
        self.task_retry_button = ttk.Button(detail_actions, text="按原设置重试", width=0, style="Compact.TButton", command=self._retry_selected_task)
        self.task_retry_button.grid(row=0, column=1, padx=(6, 0))
        self.task_cancel_button = ttk.Button(detail_actions, text="批量取消", width=0, style="Compact.TButton", command=self._cancel_selected_task)
        self.task_cancel_button.grid(row=0, column=2, padx=(6, 0))
        self.task_delete_button = ttk.Button(detail_actions, text="删除任务记录", width=0, style="Compact.TButton", command=self._delete_selected_tasks)
        self.task_delete_button.grid(row=0, column=3, padx=(6, 0))
        self.task_use_button = ttk.Button(detail_actions, text="填入工作台", width=0, style="Compact.TButton", command=self._use_selected_task)
        self.task_use_button.grid(row=0, column=4, padx=(6, 0))
        self.task_folder_button = ttk.Button(detail_actions, text="打开输出目录", width=0, style="Compact.TButton", command=self._open_selected_task_folder)
        self.task_folder_button.grid(row=0, column=5, padx=(6, 0))
        self.task_pause_button = ttk.Button(detail_actions, text="批量暂停", width=0, style="Compact.TButton", command=self._pause_selected_tasks)
        self.task_pause_button.grid(row=1, column=1, padx=(6, 0), pady=(5, 0))
        self.task_resume_button = ttk.Button(detail_actions, text="批量恢复", width=0, style="Compact.TButton", command=self._resume_selected_tasks)
        self.task_resume_button.grid(row=1, column=2, padx=(6, 0), pady=(5, 0))
        ttk.Button(detail_actions, text="按当前设置重试", width=0, style="Compact.TButton",
                   command=lambda: self._retry_selected_task(use_current_settings=True)).grid(
                       row=2, column=1, columnspan=2, sticky="w", padx=(6, 0), pady=(5, 0))
        ttk.Button(detail_actions, text="仅补未完成媒体", width=0, style="Compact.TButton",
                   command=self._retry_unfinished_media).grid(row=1, column=3, padx=(6, 0), pady=(5, 0))
        self.media_export_button = ttk.Button(detail_actions, text="导出失败清单", width=0, style="Compact.TButton",
                                             command=self._export_unfinished_media)
        self.media_export_button.grid(row=1, column=4, padx=(6, 0), pady=(5, 0))
        ttk.Button(detail_actions, text="查看逐媒体结果", width=0, style="Compact.TButton",
                   command=self._open_media_results).grid(row=1, column=5, padx=(6, 0), pady=(5, 0))
        for button in (
            self.task_retry_button,
            self.task_pause_button,
            self.task_resume_button,
            self.task_cancel_button,
            self.task_delete_button,
            self.task_use_button,
            self.task_folder_button,
        ):
            button.state(["disabled"])

        log_tools = ttk.Frame(detail_controls.content, style="FlatPanel.TFrame")
        log_tools.grid(row=1, column=0, sticky="ew", pady=(0, 5))
        log_tools.columnconfigure(3, weight=1)
        ttk.Label(log_tools, text="日志").grid(row=0, column=0, padx=(0, 4))
        self.task_log_level_combo = ttk.Combobox(
            log_tools, textvariable=self.task_log_level_var, values=("全部", "INFO", "WARNING", "ERROR"),
            state="readonly", width=6,
        )
        self.task_log_level_combo.grid(row=0, column=1, padx=(0, 8))
        ttk.Label(log_tools, text="搜索").grid(row=0, column=2, padx=(0, 4))
        task_log_search = ttk.Entry(log_tools, textvariable=self.task_log_search_var, width=10)
        task_log_search.grid(row=0, column=3, sticky="ew", padx=(0, 6))
        ttk.Button(log_tools, text="清除", width=0, style="Compact.TButton", command=lambda: self.task_log_search_var.set("")).grid(row=0, column=4, padx=(0, 6))
        self.task_log_export_button = ttk.Button(log_tools, text="导出日志", width=0, style="Compact.TButton", command=self._export_selected_task_logs)
        self.task_log_export_button.grid(row=0, column=5, padx=(0, 6))
        self.task_log_clear_button = ttk.Button(log_tools, text="清理日志", width=0, style="Compact.TButton", command=self._clear_selected_task_logs)
        self.task_log_clear_button.grid(row=0, column=6, padx=(0, 6))
        self.task_log_count_var = tk.StringVar(value="选择单个任务后可筛选和导出日志")
        log_count = ttk.Label(log_tools, textvariable=self.task_log_count_var, style="Small.TLabel")
        log_count.grid(row=1, column=0, columnspan=7, sticky="ew", pady=(3, 0))
        wrap_label(log_count, log_tools)
        activity_label = ttk.Label(log_tools, textvariable=self.task_activity_var, style="Small.TLabel", anchor="w")
        activity_label.grid(row=2, column=0, columnspan=7, sticky="ew", pady=(3, 0))
        wrap_label(activity_label, log_tools)
        self.task_log_level_combo.bind("<<ComboboxSelected>>", self._task_log_filter_changed)
        self.task_log_search_var.trace_add("write", lambda *_args: self._task_log_filter_changed())

        detail_text_frame = ttk.Frame(task_detail_panel, style="Panel.TFrame")
        detail_text_frame.grid(row=1, column=0, sticky="nsew")
        detail_text_frame.columnconfigure(0, weight=1)
        detail_text_frame.rowconfigure(0, weight=1)
        self.task_detail_text = tk.Text(
            detail_text_frame,
            height=8,
            wrap="none",
            borderwidth=0,
            highlightthickness=0,
            padx=9,
            pady=7,
            background="#f8fafc",
            foreground=self.palette["text"],
            font=("Consolas", 9),
        )
        self.task_detail_text.grid(row=0, column=0, sticky="nsew")
        detail_y = ttk.Scrollbar(detail_text_frame, orient="vertical", command=self.task_detail_text.yview)
        detail_y.grid(row=0, column=1, sticky="ns")
        detail_x = ttk.Scrollbar(detail_text_frame, orient="horizontal", command=self.task_detail_text.xview)
        detail_x.grid(row=1, column=0, sticky="ew")
        self.task_detail_text.configure(yscrollcommand=detail_y.set, xscrollcommand=detail_x.set, state="disabled")
        self._task_detail_scroll_grabbed = False
        detail_y.bind("<ButtonPress-1>", lambda _e: setattr(self, "_task_detail_scroll_grabbed", True))
        detail_y.bind("<ButtonRelease-1>", self._resume_task_detail_follow)
        self.task_detail_text.bind("<ButtonPress-1>", lambda _e: setattr(self, "_task_detail_scroll_grabbed", False))
        self._write_text(self.task_detail_text, "选择上方任务后，这里会显示完整参数、错误、日志和本任务文件。")

        task_panes.add(task_list_panel, weight=3)
        task_panes.add(task_detail_panel, weight=2)
        task_panes.bind("<Configure>", lambda _event: self.after_idle(
            lambda: self._keep_task_detail_visible(task_panes)
        ))

    def _resume_task_detail_follow(self, _event=None) -> None:
        self._task_detail_scroll_grabbed = False
        try:
            self.after_idle(lambda: self.task_detail_text.see(tk.END))
        except tk.TclError:
            pass

    @staticmethod
    def _keep_task_detail_visible(task_panes: ttk.Panedwindow) -> None:
        """Keep the log readable when the main window becomes short."""
        try:
            height = task_panes.winfo_height()
            if height < 120:
                return
            sash = task_panes.sashpos(0)
            minimum_list = 65
            detail_panel = task_panes.nametowidget(task_panes.panes()[1])
            controls = detail_panel.controls
            minimum_detail = min(controls.content.winfo_reqheight() + 106, max(125, height - minimum_list))
            maximum_list = max(minimum_list, height - minimum_detail)
            if sash > maximum_list:
                task_panes.sashpos(0, maximum_list)
            elif sash < minimum_list:
                task_panes.sashpos(0, minimum_list)
        except tk.TclError:
            pass

    def _refresh_tasks(self) -> None:
        selected_task_ids = {str(task_id) for task_id in self.task_tree.selection()}
        current_view = self.task_tree.yview()
        scroll_fraction = float(current_view[0]) if current_view else 0.0
        for item in self.task_tree.get_children():
            self.task_tree.delete(item)
        rows = self.storage.list_tasks(limit=200)
        self.task_rows = {}
        counts: dict[str, int] = {}
        for row in rows:
            row_data = dict(row)
            task_id = str(row_data["task_id"])
            self.task_rows[task_id] = row_data
            status = str(row["status"])
            if task_id in self._task_progress_state:
                self._task_progress_state[task_id]["status"] = status
            counts[status] = counts.get(status, 0) + 1
            target = row["normalized_target"] or row["target"]
            self.task_tree.insert(
                "",
                tk.END,
                iid=task_id,
                values=(
                    TASK_STATUS_LABELS.get(status, status),
                    row["module_id"],
                    target,
                    self._task_activity_cell_text(task_id, status),
                    row["updated_at"],
                ),
                tags=(status,),
            )
        if not rows:
            self.task_summary_var.set("暂无任务")
        else:
            self.task_summary_var.set(
                f"共 {len(rows)} · 运行 {counts.get('running', 0)} · 停止中 {counts.get('cancelling', 0)} · "
                f"排队 {counts.get('queued', 0)} · 暂停 {counts.get('paused', 0)} · 完成 {counts.get('completed', 0)} · "
                f"部分完成 {counts.get('partial', 0)} · 失败 {counts.get('failed', 0)} · 已取消 {counts.get('cancelled', 0)}"
            )
        if rows:
            restored = [task_id for task_id in selected_task_ids if task_id in self.task_rows]
            if not restored:
                restored = [str(rows[0]["task_id"])]
            self._task_programmatic_selection = set(restored)
            self.task_tree.selection_set(*restored)
            self.task_tree.focus(restored[0])
            self.task_tree.yview_moveto(max(0.0, min(scroll_fraction, 1.0)))
        self._render_selected_task()
        self._recompute_task_progress()
        self._focus_followed_task()

    def _refresh_task_statuses(self) -> None:
        """Refresh task rows in place; rebuild the tree only when ordering changes."""
        rows = self.storage.list_tasks(limit=200)
        task_ids = [str(row["task_id"]) for row in rows]
        if task_ids != [str(task_id) for task_id in self.task_tree.get_children()]:
            self._refresh_tasks()
            return

        selected_before = {str(task_id) for task_id in self.task_tree.selection()}
        selected_status_changed = False
        counts: dict[str, int] = {}
        for row in rows:
            row_data = dict(row)
            task_id = str(row_data["task_id"])
            status = str(row_data.get("status") or "")
            if task_id in self._task_progress_state:
                self._task_progress_state[task_id]["status"] = status
            counts[status] = counts.get(status, 0) + 1
            previous = self.task_rows.get(task_id, {})
            if task_id in selected_before and str(previous.get("status") or "") != status:
                selected_status_changed = True
            self.task_rows[task_id] = row_data
            values = (
                TASK_STATUS_LABELS.get(status, status),
                row_data.get("module_id") or "-",
                row_data.get("normalized_target") or row_data.get("target") or "-",
                self._task_activity_cell_text(task_id, status),
                row_data.get("updated_at") or "",
            )
            if self.task_tree.exists(task_id):
                self.task_tree.item(task_id, values=values, tags=(status,))

        if not rows:
            self.task_summary_var.set("暂无任务")
        else:
            summary_parts = [
                f"共 {len(rows)}",
                f"运行 {counts.get('running', 0)}",
                f"等待 {counts.get('queued', 0)}",
                f"暂停 {counts.get('paused', 0)}",
            ]
            if counts.get("cancelling", 0):
                summary_parts.append(f"停止 {counts['cancelling']}")
            summary_parts.extend(
                (
                    f"完成 {counts.get('completed', 0)}",
                    f"部分完成 {counts.get('partial', 0)}",
                    f"失败 {counts.get('failed', 0)}",
                    f"取消 {counts.get('cancelled', 0)}",
                )
            )
            self.task_summary_var.set(" · ".join(summary_parts))

        self._recompute_task_progress()
        self._focus_followed_task()
        selected_after = {str(task_id) for task_id in self.task_tree.selection()}
        if selected_status_changed and selected_after == selected_before:
            self._task_detail_refresh_pending = True

    def _task_selection_changed(self, _event=None) -> None:
        selected = {str(task_id) for task_id in self.task_tree.selection()}
        if selected == self._task_programmatic_selection:
            self._task_programmatic_selection.clear()
        else:
            # A manual selection means the user wants to inspect a different task.
            self._task_follow_order.clear()
        self._render_selected_task()

    def _select_task_for_monitor(self, task_id: str) -> None:
        if not self.task_tree.exists(task_id):
            return
        self._task_programmatic_selection = {str(task_id)}
        self.task_tree.selection_set(task_id)
        self.task_tree.focus(task_id)

    def _follow_task_batch(self, task_ids: list[str]) -> None:
        self._task_follow_order = list(dict.fromkeys(str(task_id) for task_id in task_ids if str(task_id)))
        self._focus_followed_task()

    def _focus_followed_task(self) -> None:
        if not self._task_follow_order:
            return
        rows = [self.task_rows.get(task_id) for task_id in self._task_follow_order]
        active = [
            task_id for task_id, row in zip(self._task_follow_order, rows, strict=True)
            if row and str(row.get("status") or "") in {"running", "cancelling"}
        ]
        queued = [
            task_id for task_id, row in zip(self._task_follow_order, rows, strict=True)
            if row and str(row.get("status") or "") == "queued"
        ]
        paused = [
            task_id for task_id, row in zip(self._task_follow_order, rows, strict=True)
            if row and str(row.get("status") or "") == "paused"
        ]
        if active or queued or paused:
            task_id = (active or queued or paused)[0]
        else:
            # Keep the final task visible after the batch finishes.
            task_id = next(
                (task_id for task_id in reversed(self._task_follow_order) if task_id in self.task_rows),
                "",
            )
            self._task_follow_order.clear()
        if task_id and (set(self.task_tree.selection()) != {task_id}):
            self._select_task_for_monitor(task_id)
            self._render_selected_task()

    def _selected_task_row(self) -> dict | None:
        rows = self._selected_task_rows()
        return rows[0] if rows else None

    def _use_double_clicked_task(self, event) -> str:
        """Use the row under the pointer, independent of stale multi-selection state."""
        task_id = str(self.task_tree.identify_row(event.y) or "")
        if task_id not in self.task_rows:
            return "break"
        self.task_tree.selection_set(task_id)
        self.task_tree.focus(task_id)
        self._render_selected_task()
        self._use_selected_task()
        return "break"

    def _selected_task_rows(self) -> list[dict]:
        return [
            self.task_rows[str(task_id)]
            for task_id in self.task_tree.selection()
            if str(task_id) in self.task_rows
        ]

    @staticmethod
    def _decode_task_options(value: object) -> dict:
        try:
            options = json.loads(str(value or "{}"))
        except (TypeError, ValueError, json.JSONDecodeError):
            return {}
        return options if isinstance(options, dict) else {}

    def _task_can_retry(self, row: dict) -> bool:
        status = str(row.get("status") or "")
        if status in {"partial", "failed", "cancelled"}:
            return True
        if status != "completed" or str(row.get("module_id") or "") != "website":
            return False
        options = self._decode_task_options(row.get("options_json"))
        if options.get("discovery_source") != "google_image":
            return False
        return not self.storage.list_files(task_id=str(row.get("task_id") or ""), limit=1)

    def _render_selected_task(self) -> None:
        self.task_failure_panel.grid_remove()
        rows = self._selected_task_rows()
        if not rows:
            self.task_detail_var.set("选择一个任务查看参数、日志和已下载文件")
            self._write_text(self.task_detail_text, "任务队列为空，或尚未选择任务。")
            for button in (
                self.task_retry_button,
                self.task_pause_button,
                self.task_resume_button,
                self.task_cancel_button,
                self.task_delete_button,
                self.task_use_button,
                self.task_folder_button,
            ):
                button.state(["disabled"])
            self.task_log_export_button.state(["disabled"])
            self.task_log_clear_button.state(["disabled"])
            self.task_log_count_var.set("选择单个任务后可筛选和导出日志")
            self.task_activity_var.set("当前操作：等待任务")
            return

        retryable = [row for row in rows if self._task_can_retry(row)]
        cancellable = [row for row in rows if str(row.get("status")) in {"queued", "running", "cancelling", "paused"}]
        self.task_pause_button.state(["!disabled"] if any(row.get("status") in {"queued", "running"} for row in rows) else ["disabled"])
        self.task_resume_button.state(["!disabled"] if any(row.get("status") == "paused" for row in rows) else ["disabled"])
        selected_modules = {str(row.get("module_id") or "") for row in rows}
        self.task_retry_button.state(["!disabled"] if retryable else ["disabled"])
        self.task_cancel_button.state(["!disabled"] if cancellable else ["disabled"])
        self.task_delete_button.state(["!disabled"])
        if len(rows) > 1:
            self.task_log_export_button.state(["disabled"])
            self.task_log_clear_button.state(["!disabled"])
            self.task_log_count_var.set("多选时显示任务摘要；选择单个任务查看日志")
            self.task_activity_var.set(f"当前操作：已选择 {len(rows)} 个任务；可批量清理其日志")
            self.task_use_button.state(["!disabled"] if len(selected_modules) == 1 else ["disabled"])
            self.task_folder_button.state(["disabled"])
            summary = f"已选 {len(rows)} 项 · 可重试 {len(retryable)} · 可取消 {len(cancellable)} · 可删除 {len(rows)}"
            if len(selected_modules) > 1:
                summary += " · 平台不一致，填入工作台请改为单平台选择"
            self.task_detail_var.set(summary)
            self._write_text(
                self.task_detail_text,
                "\n".join(
                    f"{TASK_STATUS_LABELS.get(str(row.get('status')), row.get('status'))}  "
                    f"{row.get('module_id') or '-'}  {row.get('target') or '-'}  [{row.get('task_id')}]"
                    for row in rows
                ),
            )
            return

        row = rows[0]

        task_id = str(row["task_id"])
        status = str(row["status"])
        options = self._decode_task_options(row.get("options_json"))
        logs = list(reversed(self.storage.list_logs(task_id, limit=500)))
        filtered_logs = self._filter_task_logs(logs)
        self.task_log_export_button.state(["!disabled"] if logs else ["disabled"])
        self.task_log_clear_button.state(["!disabled"] if logs else ["disabled"])
        self.task_log_count_var.set(f"显示 {len(filtered_logs)} / {len(logs)} 条")
        self._update_task_activity_label(task_id, status)
        files = self.storage.list_files(task_id=task_id, limit=500)
        target = str(row.get("normalized_target") or row.get("target") or "-")
        self.task_detail_var.set(
            f"{TASK_STATUS_LABELS.get(status, status)} · {row.get('module_id', '-')} · 日志 {len(logs)} · 文件 {len(files)}"
        )

        lines = [
            f"任务 ID: {task_id}",
            f"状态: {TASK_STATUS_LABELS.get(status, status)}",
            f"模块: {row.get('module_id', '-')}",
            f"目标: {target}",
            f"原始输入: {row.get('target') or '-'}",
            f"输出目录: {row.get('output_dir') or '-'}",
            f"设置来源: {settings_source(options)}",
            f"创建: {row.get('created_at') or '-'}",
            f"开始: {row.get('started_at') or '-'}",
            f"结束: {row.get('finished_at') or '-'}",
        ]
        error = str(row.get("error") or "").strip()
        summary = self.storage.media_summary(task_id)
        try:
            collection = self.storage.collection_plan(task_id)
            if collection:
                label = collection_label(collection["kind"])
                lines.append(f"{label}范围快照：{len(collection['ids'])} 个作品；按原设置重试沿用，按当前设置重试重新发现")
                lines.append("作品 ID：" + ", ".join(collection["ids"]))
        except (ValueError, TypeError):
            lines.append("集合范围快照损坏：恢复或按原设置重试时将拒绝使用，请重新创建任务")
        if summary:
            lines.append(f"媒体结果：保存 {summary.get('saved', 0)} / 复用 {summary.get('reused', 0)} / "
                         f"失败 {summary.get('failed', 0)} / 待处理 {summary.get('pending', 0)} / 已补全 {summary.get('repaired', 0)}")
        if error:
            lines.extend(("", "错误:", error))
        if status in {"failed", "partial"}:
            advice, action_label, action = self._task_failure_advice(row, options, logs, summary)
            self.task_failure_note.configure(text=f"{error.splitlines()[0][:200]}\n{advice}" if error else advice)
            self.task_failure_panel.grid()
            if action is not None:
                self.task_failure_button.configure(text=action_label, command=action)
                self.task_failure_button.grid()
            else:
                self.task_failure_button.grid_remove()
        visible_options = {
            key: value for key, value in options.items()
            if not str(key).startswith("_task_concurrency_") and key not in {"_retry_media", "_media_retry_of"}
        }
        lines.extend(("", "参数:", json.dumps(redact_sensitive_data(visible_options), ensure_ascii=False, indent=2)))
        lines.extend(("", f"日志（显示 {len(filtered_logs)} / {len(logs)}）:"))
        if filtered_logs:
            lines.extend(
                f"[{log['created_at']}] [{str(log['level']).upper()}] {log['message']}"
                for log in filtered_logs
            )
        else:
            lines.append("（没有符合当前筛选的日志）" if logs else "（暂无日志）")
        lines.extend(("", f"本任务文件（{len(files)}）:"))
        if files:
            lines.extend(f"[{file['media_type']}] {file['path']}" for file in files)
        else:
            lines.append("（暂无已入库文件）")
        self._write_text(self.task_detail_text, "\n".join(lines))

        self.task_use_button.state(["!disabled"])
        output_dir = Path(str(row.get("output_dir") or "")).expanduser()
        if str(row.get("output_dir") or "").strip() and output_dir.is_dir():
            self.task_folder_button.state(["!disabled"])
        else:
            self.task_folder_button.state(["disabled"])

    def _task_failure_advice(self, row, options, logs, summary):
        if row.get("status") == "partial" and summary:
            return "查看失败和待处理的媒体，确认后使用「仅补未完成媒体」。", "查看未完成媒体", self._open_media_results
        details = {}
        for log in reversed(logs):
            if log["level"] != "error":
                continue
            try:
                metadata = json.loads(log["metadata_json"])
            except (TypeError, ValueError, KeyError, IndexError):
                continue
            if isinstance(metadata, dict) and metadata.get("error_code"):
                if metadata.get("task_failure") is True:
                    details = metadata
                    break
                if not details:
                    details = metadata
        code = details.get("error_code")
        if code == "access_denied":
            platform = _LOGIN_PLATFORMS.get(row.get("module_id"))
            if platform == "Pixiv" and options.get("input_kind") == "fanbox":
                platform = "FANBOX"
            if platform == "E-Hentai 表站":
                target = str(row.get("normalized_target") or row.get("target") or "")
                try:
                    host = urlsplit(target).hostname
                except ValueError:
                    host = ""
                if host == "exhentai.org" or "里站" in str(options.get("content_scope") or ""):
                    platform = "ExHentai 里站"
            if platform:
                return ("请确认当前账号有权限，并检查该平台的登录状态后再重试。",
                        "打开平台登录设置", lambda: self._open_task_repair_settings(platform))
            return "请在浏览器确认页面可访问，并检查目标地址与访问权限。", "", None
        if code in _FILE_FAILURE_ADVANCE:
            if code == "file_busy":
                return _FILE_FAILURE_ADVANCE[code], "打开输出目录", self._open_selected_task_folder
            return _FILE_FAILURE_ADVANCE[code], "换目录重试", self._retry_task_with_new_directory
        if code == "rate_limited":
            try:
                when = datetime.fromtimestamp(float(details["retry_not_before"])).astimezone()
            except (KeyError, OverflowError, OSError, TypeError, ValueError):
                return "站点正在限流。请稍后重试，或降低该平台的并发数。", "", None
            return f"站点建议在 {when:%Y-%m-%d %H:%M:%S %Z} 后重试。", "", None
        if code in {"browser_session_lost", "browser_process", "browser_memory"}:
            return "请检查浏览器是否仍在运行、驱动是否匹配，以及可用内存，再重试任务。", "", None
        if code in {"proxy_error", "network_error", "timeout", "tls_error", "server_temporary"}:
            return "请检查站点访问和代理设置，连接恢复后重试。", "", None
        if code in {"not_found", "request_invalid"}:
            return "请核对资源是否仍在，以及地址是否完整。", "", None
        return "展开下方日志确认失败原因。若部分媒体已入库，可查看逐媒体结果。", "", None

    def _open_task_repair_settings(self, platform):
        self.cookie_capture_platform_var.set(platform)
        self._cookie_capture_selection_changed()
        self.notebook.select(self.settings_tab)

        def reveal():
            region = self.settings_canvas.bbox("all")
            if region and region[3] > region[1]:
                position = self.cookie_settings_frame.winfo_y()
                self.settings_canvas.yview_moveto(position / (region[3] - region[1]))
                self.cookie_capture_combo.focus_set()

        self.after_idle(reveal)

    def _retry_task_with_new_directory(self):
        row = self._selected_task_row()
        if not row:
            return
        original = Path(str(row.get("output_dir") or self.output_dir_var.get()))
        initial_dir = original if original.is_dir() else original.parent
        selected = filedialog.askdirectory(initialdir=str(initial_dir), parent=self,
                                             title="选择此任务的新保存目录")
        if selected:
            self._retry_selected_task(output_dir=Path(selected))

    def _update_task_activity_from_event(self, event) -> None:
        task_id = str(getattr(event, "task_id", "") or "")
        if not task_id:
            return
        metadata = getattr(event, "metadata", {}) or {}
        phase = str(metadata.get("phase") or "")
        result = str(metadata.get("result") or "")
        message = str(getattr(event, "message", "") or "").strip()
        if phase == "media" and result == "processing":
            self._task_active_media[task_id] = self._task_active_media.get(task_id, 0) + 1
            self._task_last_activity[task_id] = message
        elif phase == "media" and result in {"completed", "skipped", "failed"}:
            self._task_active_media[task_id] = max(0, self._task_active_media.get(task_id, 0) - 1)
            self._task_last_activity[task_id] = message
        elif message:
            self._task_last_activity[task_id] = message
        row = self.task_rows.get(task_id)
        status = str(row.get("status") or getattr(event, "status", "running")) if row else str(
            getattr(event, "status", "running")
        )
        if self.task_tree.exists(task_id):
            values = list(self.task_tree.item(task_id, "values"))
            if len(values) >= 5:
                values[3] = self._task_activity_cell_text(task_id, status, event=event)
                self.task_tree.item(task_id, values=values)
        if task_id in {str(value) for value in self.task_tree.selection()}:
            self._update_task_activity_label(task_id, status)

    def _task_activity_cell_text(self, task_id: str, status: str, event=None) -> str:
        if status == "paused":
            return "已暂停；当前请求或转换到达检查点后停下"
        active = self._task_active_media.get(task_id, 0)
        latest = self._task_last_activity.get(task_id, "").replace("\n", " ").strip()
        if event is not None:
            current = getattr(event, "current", None)
            total = getattr(event, "total", None)
            percent = getattr(event, "percent", None)
            if current is not None and total:
                latest = f"{current}/{total} · {latest}" if latest else f"{current}/{total}"
            elif percent is not None:
                latest = f"{max(0.0, min(float(percent), 100.0)):.0f}% · {latest}" if latest else f"{percent:.0f}%"
        if len(latest) > 150:
            latest = latest[:147] + "…"
        if active:
            return f"下载/处理 {active} 项 · {latest}" if latest else f"下载/处理 {active} 项"
        if latest:
            return latest
        if status == "queued":
            return "等待平台并发槽位"
        if status == "running":
            return "任务已启动"
        return TASK_STATUS_LABELS.get(status, status)

    def _update_task_activity_label(self, task_id: str, status: str) -> None:
        if status == "paused":
            self.task_activity_var.set("当前操作：已请求暂停；可恢复或取消任务")
            return
        active = self._task_active_media.get(task_id, 0)
        latest = self._task_last_activity.get(task_id, "").replace("\n", " ").strip()
        if len(latest) > 180:
            latest = latest[:177] + "…"
        if active:
            text = f"媒体下载/处理进行中（{active} 项）"
            if latest:
                text += f" · 最近：{latest}"
        elif latest:
            text = f"当前操作：{latest}"
        elif status == "queued":
            text = "当前操作：等待平台并发槽位"
        else:
            text = f"当前操作：{TASK_STATUS_LABELS.get(status, status)}"
        self.task_activity_var.set(text)

    def _recompute_task_progress(self) -> None:
        """Aggregate progress across queued/running/paused tasks, retaining paused progress.

        Each task that reports current/total contributes to the aggregate.
        Tasks without detailed progress fall back to 3% (queued) or 8% (running).
        """
        active = [
            s for s in self._task_progress_state.values()
            if s.get("status") in {"queued", "running", "paused"}
        ]
        if not active:
            return
        total_current = sum(float(s.get("current", 0) or 0) for s in active)
        total_total = sum(float(s.get("total", 0) or 0) for s in active)
        if total_total > 0:
            pct = min(100.0, total_current / total_total * 100.0)
            self.task_progress_var.set(max(3.0, pct))
        else:
            if all(s.get("status") == "paused" for s in active):
                return
            any_running = any(s.get("status") == "running" for s in active)
            self.task_progress_var.set(8.0 if any_running else 3.0)

    def _clear_selected_task_logs(self) -> None:
        rows = self._selected_task_rows()
        if not rows:
            messagebox.showwarning("未选择任务", "请先选择一个或多个任务")
            return
        task_ids = {str(row["task_id"]) for row in rows}
        if not messagebox.askyesno(
            "清理任务日志",
            f"清理所选 {len(task_ids)} 个任务的日志？\n\n"
            "只删除日志，不删除任务记录、任务状态、文件索引或本地媒体。\n"
            "运行中的任务会继续写入后续日志。",
        ):
            return
        deleted = self.storage.delete_task_logs(task_ids)
        self.task_log_search_var.set("")
        self._refresh_tasks()
        self.status_var.set(f"已清理 {deleted} 条任务日志")
        self._append_log(f"已清理任务日志：tasks={len(task_ids)}, logs={deleted}")

    def _filter_task_logs(self, logs: list[dict]) -> list[dict]:
        level = self.task_log_level_var.get().strip().upper()
        query = self.task_log_search_var.get().strip().casefold()
        return [
            log for log in logs
            if (level in {"", "全部"} or str(log.get("level") or "").upper() == level)
            and (not query or query in str(log.get("message") or "").casefold())
        ]

    def _task_log_filter_changed(self, _event=None) -> None:
        self._render_selected_task()

    def _export_selected_task_logs(self) -> None:
        rows = self._selected_task_rows()
        if len(rows) != 1:
            return
        task_id = str(rows[0].get("task_id") or "")
        logs = self._filter_task_logs(list(reversed(self.storage.list_logs(task_id, limit=500))))
        if not logs:
            messagebox.showinfo("没有日志", "当前筛选条件下没有可导出的日志")
            return
        selected = filedialog.asksaveasfilename(
            title="导出任务日志", defaultextension=".txt",
            initialfile=f"task-{task_id[:8]}-logs.txt", filetypes=[("文本文件", "*.txt"), ("JSON", "*.json")],
        )
        if not selected:
            return
        path = Path(selected)
        try:
            safe_logs = [
                {key: redact_sensitive_data(value) for key, value in log.items()}
                for log in logs
            ]
            if path.suffix.casefold() == ".json":
                path.write_text(json.dumps(safe_logs, ensure_ascii=False, indent=2), encoding="utf-8")
            else:
                path.write_text(
                    "\n".join(f"[{log.get('created_at', '')}] [{str(log.get('level', '')).upper()}] {log.get('message', '')}" for log in safe_logs),
                    encoding="utf-8",
                )
        except OSError as exc:
            messagebox.showerror("导出失败", str(exc))
            return
        self.status_var.set(f"已导出 {len(safe_logs)} 条日志：{path}")
        self._append_log(f"任务日志已导出：task={task_id}, count={len(safe_logs)}")

    def _retry_selected_task(self, *, use_current_settings: bool = False, output_dir: Path | None = None) -> None:
        rows = [row for row in self._selected_task_rows() if self._task_can_retry(row)]
        if not rows:
            messagebox.showwarning("未选择任务", "请先选择失败、已取消，或旧版零文件完成的相似图片任务")
            return
        module_counts: dict[str, int] = {}
        for row in rows:
            module_id = str(row.get("module_id") or "未知平台")
            module_counts[module_id] = module_counts.get(module_id, 0) + 1
        module_labels = {
            str(module_id): str(getattr(self.manager.get_adapter(str(module_id)), "display_name", module_id))
            for module_id in module_counts
            if str(module_id) in self.manager.adapters
        }
        summary = "\n".join(
            f"{module_labels.get(module_id, module_id)}：{count} 项"
            for module_id, count in sorted(module_counts.items())
        )
        target_lines = [
            f"  {index}. [{module_labels.get(str(row.get('module_id') or ''), str(row.get('module_id') or '未知平台'))}] "
            f"{row.get('normalized_target') or row.get('target') or '-'}"
            for index, row in enumerate(rows[:10], start=1)
        ]
        if len(rows) > 10:
            target_lines.append(f"  ……另有 {len(rows) - 10} 项")
        directory_notice = (
            f"将沿用原任务的参数并保存到 {output_dir}。\n" if output_dir is not None else
            "将使用当前保存设置，并重新匹配人物配置（人物目录也可能变化）。\n" if use_current_settings else
            "将沿用每个原任务的参数、人物配置快照和输出目录。\n"
        )
        if not messagebox.askyesno(
            "确认批量重试",
            f"将为 {len(rows)} 个可重试任务新建下载任务：\n\n{summary}\n\n"
            f"目标：\n{chr(10).join(target_lines)}\n\n"
            + directory_notice +
            "任务会重新进入队列，并按各平台并发设置运行。可能再次下载已有文件；是否继续？",
            parent=self,
        ):
            self.status_var.set("已取消批量重试")
            return
        created: list[str] = []
        failures: list[str] = []
        callbacks = self._task_callbacks()
        seen: set[tuple[str, str, str]] = set()

        def claim_retry(module_id, target, output_dir, _options):
            key = (module_id, target.strip().casefold(), str(output_dir).casefold())
            if key in seen or self.manager.has_active_task(*key):
                raise ValueError("相同目标和实际输出目录已有运行中或本批重试任务")
            seen.add(key)

        for row in rows:
            try:
                if not use_current_settings:
                    task = self.manager.retry_task(
                        str(row["task_id"]), callbacks,
                        allow_empty_completed=str(row.get("status")) == "completed",
                        output_dir_override=output_dir,
                        before_start=claim_retry,
                    )
                    created.append(task.task_id)
                    self.current_task_id = task.task_id
                    self.current_task_ids.add(task.task_id)
                    self._append_log(f"按原设置重试 {row['task_id']} -> {task.task_id}")
                    continue
                original_module = str(row.get("module_id") or "")
                target = str(row.get("target") or row.get("normalized_target") or "")
                original_options = json.loads(str(row.get("options_json") or "{}"))
                if not isinstance(original_options, dict):
                    raise ValueError("历史任务参数损坏，未重试")
                for name in ("_person_config", "_settings_binding", "_task_override", "_keep_task_settings"):
                    original_options.pop(name, None)
                routed_module, options = retry_route_for_task(original_module, target, original_options)
                format_options = self._saved_format_options()
                common_postprocess_options = {
                    **format_options,
                    **self._saved_archive_options(),
                    "types": self._selected_types(),
                    "proxy_url": str(self.storage.get_setting("proxy_url", "") or ""),
                    "retries": _bounded_int(self.storage.get_setting("task_retries", 1), 1, 0, 5),
                    "save_unfinished_txt": bool(self.storage.get_setting("save_unfinished_txt", False)),
                    "rename_downloads": bool(self.storage.get_setting("rename_downloads", True)),
                    "delete_source_after_rename": bool(self.storage.get_setting("delete_source_after_rename", True)),
                }
                options.update(common_postprocess_options)
                retry_overrides = dict(common_postprocess_options)
                if routed_module == "pixiv":
                    try:
                        max_works = max(1, min(int(self.storage.get_setting("pixiv_max_works", 20)), 100))
                        minimum_bookmarks = max(
                            0, min(int(self.storage.get_setting("pixiv_minimum_bookmarks", 0)), 100000000)
                        )
                    except (TypeError, ValueError):
                        max_works, minimum_bookmarks = 20, 0
                    retry_overrides.update(
                        {
                            "max_works": max_works,
                            "filter_ai": bool(self.storage.get_setting("pixiv_filter_ai", True)),
                            "pixiv_visibility": str(self.storage.get_setting("pixiv_visibility", "show") or "show"),
                            "start_date": str(self.storage.get_setting("pixiv_start_date", "") or ""),
                            "end_date": str(self.storage.get_setting("pixiv_end_date", "") or ""),
                            "minimum_bookmarks": minimum_bookmarks,
                            "age_mode": str(self.storage.get_setting("pixiv_age_mode", "all") or "all"),
                        }
                    )
                    options.update(retry_overrides)
                elif routed_module == "jmcomic":
                    retry_overrides.update(
                        {
                            "domain": str(self.storage.get_setting("jmcomic_domain", "https://18comic.vip") or "https://18comic.vip"),
                            "user_agent": str(self.storage.get_setting("jmcomic_user_agent", "") or ""),
                            "order_by": str(self.storage.get_setting("jmcomic_order_by", "mr") or "mr"),
                            "time_range": str(self.storage.get_setting("jmcomic_time_range", "a") or "a"),
                            "category": str(self.storage.get_setting("jmcomic_category", "0") or "0"),
                            "favorite_username": str(self.storage.get_setting("jmcomic_favorite_username", "") or ""),
                            "favorite_folder_id": str(self.storage.get_setting("jmcomic_favorite_folder_id", "0") or "0"),
                            "novel_favorite_folder_id": str(self.storage.get_setting("jmcomic_novel_favorite_folder_id", "0") or "0"),
                            "match_mode": str(self.storage.get_setting("jmcomic_match_mode", "fuzzy") or "fuzzy"),
                            "jm_postprocess": str(self.storage.get_setting("jmcomic_postprocess", "none") or "none"),
                            "jm_download_cover": bool(self.storage.get_setting("jmcomic_download_cover", True)),
                        }
                    )
                    options.update(retry_overrides)
                elif routed_module == "ehentai":
                    retry_overrides.update(
                        {
                            "eh_download_method": "images",
                            "eh_download_images": True,
                            "eh_download_torrent": bool(self.storage.get_setting("eh_download_torrent", False)),
                            "eh_bt_download_enabled": bool(self.storage.get_setting("eh_bt_download_enabled", False)),
                            "max_torrents": 1,
                        }
                    )
                    options.update(retry_overrides)
                elif routed_module == "website":
                    options["webpage_parallel_download"] = self.storage.get_setting("webpage_parallel_download", False) is True
                task = self.manager.retry_task(
                    str(row["task_id"]), callbacks,
                    allow_empty_completed=str(row.get("status")) == "completed",
                    option_overrides=options, use_current_settings=True,
                    before_start=claim_retry,
                )
            except Exception as exc:  # noqa: BLE001
                failures.append(f"{row['task_id']}: {exc}")
                continue
            created.append(task.task_id)
            self.current_task_id = task.task_id
            self.current_task_ids.add(task.task_id)
            self._append_log(f"重试任务 {row['task_id']} -> {task.task_id}")
        if not created:
            messagebox.showerror("重试失败", failures[0] if failures else "没有任务可以重试")
            return
        self.task_progress_var.set(3.0)
        self.status_var.set(f"已重新创建 {len(created)} 个任务")
        self._refresh_tasks()
        # 显式选中第一个新任务并立即渲染详情，确保重试任务的日志从一开始就实时显示；
        # 之后由 _follow_task_batch 维持跟随行为。
        first_new = str(created[0])
        if self.task_tree.exists(first_new) and set(self.task_tree.selection()) != {first_new}:
            self._task_programmatic_selection = {first_new}
            self.task_tree.selection_set(first_new)
            self.task_tree.focus(first_new)
            self._render_selected_task()
        self._follow_task_batch(created)
        if failures:
            self._append_log(f"另有 {len(failures)} 个任务重试失败：{failures[0]}")

    def _retry_unfinished_media(self) -> None:
        rows = self._selected_task_rows()
        created, errors = [], []
        for row in rows:
            try:
                target = str(row["target"])
                if self.manager.has_active_task(str(row["module_id"]), target, str(row["output_dir"])):
                    raise ValueError("相同目标已有运行中的任务")
                task = self.manager.retry_task(str(row["task_id"]), self._task_callbacks(), failed_only=True)
                created.append(task.task_id)
                self.current_task_ids.add(task.task_id)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{row['task_id']}: {safe_error_message(exc)}")
        if created:
            self.current_task_id = created[0]
            self._refresh_tasks()
            self._follow_task_batch(created)
            self.status_var.set(f"已创建 {len(created)} 个补下任务；仅处理已记录的未完成媒体")
        if errors or not rows:
            messagebox.showwarning("补下未完成媒体", "\n".join(errors[:8]) if errors else "请先选择任务")

    def _open_media_results(self):
        from software_app.ui.media_results import MediaResultsDialog

        rows = self._selected_task_rows()
        if len(rows) != 1:
            messagebox.showinfo("逐媒体结果", "请选择一个任务查看媒体明细")
            return
        MediaResultsDialog(self, str(rows[0]["task_id"]))

    def _retry_media_subset(self, task_id, keys):
        row = self.storage.get_task(task_id)
        if row is None:
            raise ValueError("原任务记录已被清理")
        if self.manager.has_active_task(str(row["module_id"]), str(row["target"]), str(row["output_dir"])):
            raise ValueError("相同目标已有运行中的任务，请结束后再补下")
        task = self.manager.retry_task(task_id, self._task_callbacks(), failed_only=True, media_keys=keys)
        self.current_task_id = task.task_id
        self.current_task_ids.add(task.task_id)
        self._refresh_tasks()
        self._follow_task_batch([task.task_id])
        return task

    def _export_unfinished_media(self) -> None:
        if self._media_export_cancel is not None:
            self._media_export_cancel.set()
            self.media_export_button.configure(text="正在取消…", state="disabled")
            return
        identifiers = [str(row["task_id"]) for row in self._selected_task_rows()]
        if not identifiers:
            messagebox.showinfo("失败清单", "请先选择要导出清单的任务")
            return
        file_type = tk.StringVar(master=self, value="文本文件")
        path = filedialog.asksaveasfilename(title="导出失败清单", defaultextension="", typevariable=file_type,
                                          initialfile="未完成媒体清单", filetypes=[("文本文件", "*.txt"), ("CSV 表格", "*.csv")])
        if not path:
            return
        if not Path(path).suffix:
            path += ".csv" if file_type.get() == "CSV 表格" else ".txt"
            if Path(path).exists() and not messagebox.askyesno("替换导出文件", f"文件已存在，是否替换？\n{path}", parent=self):
                return
        cancel_event = threading.Event()
        self._media_export_cancel = cancel_event
        self.media_export_button.configure(text="取消清单导出")
        self.status_var.set("正在后台读取未完成媒体清单…")
        storage, ui_queue = self.storage, self.ui_queue

        def worker():
            result = {"path": path}
            try:
                from software_app.core.media_export import export_unfinished_media

                result["count"] = export_unfinished_media(storage, identifiers, path, cancel_event=cancel_event,
                    on_progress=lambda current, total: ui_queue.put(("media_export_progress", (current, total))))
            except TaskCancelled:
                result["cancelled"] = True
            except Exception as exc:  # noqa: BLE001
                result["error"] = safe_error_message(exc)
            ui_queue.put(("media_export_done", result))

        try:
            threading.Thread(target=worker, name="media-export", daemon=True).start()
        except RuntimeError as exc:
            self._finish_media_export({"error": safe_error_message(exc)})

    def _finish_media_export(self, result):
        self._media_export_cancel = None
        self.media_export_button.configure(text="导出失败清单", state="normal")
        if result.get("error"):
            self.status_var.set("失败清单导出未完成")
            messagebox.showwarning("导出失败", result["error"])
        elif result.get("cancelled"):
            self.status_var.set("已取消失败清单导出")
        else:
            self.status_var.set(f"已导出 {result['count']} 项未完成媒体：{result['path']}")

    def _cancel_selected_task(self) -> None:
        rows = [row for row in self._selected_task_rows() if str(row.get("status")) in {"queued", "running", "paused"}]
        if not rows:
            messagebox.showwarning("未选择任务", "请先选择一个排队中、运行中或已暂停的任务")
            return
        for row in rows:
            self.manager.cancel(str(row["task_id"]))
        self.status_var.set(f"正在取消 {len(rows)} 个任务")
        self._append_log(f"已请求批量取消 {len(rows)} 个所选任务")
        self._refresh_tasks()

    def _pause_selected_tasks(self) -> None:
        self._change_selected_task_pause(paused=True)

    def _restore_interrupted_tasks(self) -> None:
        rows = self.storage.interrupted_tasks()
        if not rows:
            messagebox.showinfo("恢复中断任务", "没有可恢复的中断任务。主动取消的任务可用批量重试重新下载。")
            return
        if not messagebox.askyesno("恢复中断任务", f"恢复上次退出时中断的 {len(rows)} 个任务？\n\n"
                                  "沿用原任务、参数和保存位置，重新读取目标；已有成品和可验证的续传文件会按原参数处理。"
                                  "原暂停任务仍保持暂停。"):
            return
        restored, errors = [], []
        for row in rows:
            try:
                task = self.manager.restore_interrupted_task(row["task_id"], self._task_callbacks())
                restored.append(task.task_id)
            except Exception as exc:
                from software_app.core.security import safe_error_message
                errors.append(safe_error_message(exc))
        self._refresh_tasks()
        self.status_var.set(f"已恢复 {len(restored)} 个中断任务")
        if errors:
            messagebox.showwarning("部分任务未恢复", f"已恢复 {len(restored)} 个，另有 {len(errors)} 个未恢复：\n{errors[0]}")

    def _resume_selected_tasks(self) -> None:
        self._change_selected_task_pause(paused=False)

    def _change_selected_task_pause(self, *, paused: bool) -> None:
        allowed = {"queued", "running"} if paused else {"paused"}
        rows = [row for row in self._selected_task_rows() if row.get("status") in allowed]
        action = self.manager.pause if paused else self.manager.resume
        count = sum(bool(action(str(row["task_id"]))) for row in rows)
        label = "暂停" if paused else "恢复"
        self.status_var.set(f"已{label} {count} 个任务")
        self._append_log(f"已{label} {count} 个所选任务")
        self._refresh_tasks()

    def _delete_selected_tasks(self) -> None:
        rows = self._selected_task_rows()
        if not rows:
            messagebox.showwarning("未选择任务", "请先选择一个或多个任务")
            return
        if not messagebox.askyesno(
            "删除任务记录",
            f"删除选中的 {len(rows)} 个任务及对应日志/文件索引？\n\n"
            "运行中的任务会先正常停止；本地已下载文件不会删除。",
        ):
            return
        task_ids = {str(row["task_id"]) for row in rows}
        active = task_ids & set(self.manager.active_task_ids())
        inactive = task_ids - active
        counts = self.storage.delete_task_records(inactive)
        for task_id in active:
            self.pending_task_deletions.add(task_id)
            self.manager.cancel(task_id)
        self._refresh_tasks()
        self._refresh_library(scan=False)
        self.status_var.set(
            f"已删除 {counts['tasks']} 个任务记录"
            + (f"；{len(active)} 个运行中任务停止后自动移除" if active else "")
            + (f"；{len(inactive) - counts['tasks']} 个受保护或已变化的记录未删除" if len(inactive) > counts['tasks'] else "")
        )
        self._append_log(f"删除任务记录: tasks={len(inactive)}, pending={len(active)}, db={counts}")

    def _use_selected_task(self) -> None:
        rows = self._selected_task_rows()
        if not rows:
            messagebox.showwarning("未选择任务", "请先选择一个任务")
            return
        module_ids = {str(row.get("module_id") or "") for row in rows}
        if len(module_ids) > 1:
            module_names = sorted(
                str(getattr(self.manager.adapters.get(module_id), "display_name", module_id))
                for module_id in module_ids
            )
            messagebox.showwarning(
                "平台不一致",
                "工作台一次只能使用一个平台。请只选择同一平台的任务，再填入目标。\n\n"
                + "、".join(module_names),
                parent=self,
            )
            return
        row = rows[0]
        module_id = str(row.get("module_id") or "")
        try:
            self.manager.get_adapter(module_id)
        except KeyError:
            messagebox.showerror("模块不可用", f"当前版本没有注册任务模块: {module_id}")
            return
        self._select_module(module_id)
        targets: list[str] = []
        seen_targets: set[str] = set()
        for item in rows:
            target = str(item.get("target") or item.get("normalized_target") or "").strip()
            key = target.casefold()
            if target and key not in seen_targets:
                seen_targets.add(key)
                targets.append(target)
        if not targets:
            messagebox.showwarning("目标为空", "选中的任务没有可填入的目标")
            return
        joined_targets = "/".join(targets)
        self.target_var.set(joined_targets)
        # Keep the exact selected targets as structured state. Some platform search
        # queries may themselves contain '/', so reparsing the displayed separator
        # text would be ambiguous. If the user edits the field, normal parsing resumes.
        self._prefilled_task_targets = (module_id, joined_targets, targets)
        if len(rows) == 1:
            output_dir = str(row.get("output_dir") or "").strip()
            if output_dir:
                self.output_dir_var.set(output_dir)
        option_rows = [self._decode_task_options(item.get("options_json")) for item in rows]
        types_values = {str(item.get("types") or "").strip() for item in option_rows}
        if len(types_values) == 1 and next(iter(types_values)):
            self.types_var.set(next(iter(types_values)))
        scopes = {
            str(item.get("content_scope") or item.get("search_mode") or "").strip()
            for item in option_rows
        }
        if len(scopes) == 1:
            scope = next(iter(scopes))
            if scope in PLATFORM_CONTENT_SCOPES.get(module_id, ()):
                self.content_scope_var.set(scope)
                self._content_scope_changed()
        self.status_var.set(
            f"已把 {len(targets)} 个 {self.manager.get_adapter(module_id).display_name} 目标填入工作台；"
            "请检查下载类型和其他设置"
        )

    def _open_selected_task_folder(self) -> None:
        row = self._selected_task_row()
        if not row:
            return
        folder = Path(str(row.get("output_dir") or "")).expanduser()
        if not folder.is_dir():
            messagebox.showerror("输出目录不存在", str(folder))
            return
        os.startfile(str(folder.resolve()))  # type: ignore[attr-defined]
