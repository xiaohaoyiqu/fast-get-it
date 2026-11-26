import json
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests

from software_app.core.bluesky_account import BlueskyAccountManager
from software_app.core.browser_driver import BrowserDriverStatus, chromedriver_status, versions_compatible
from software_app.core.network_policy import HTTP_BACKOFF, network_task_scope
from software_app.core.adapter import TaskCancelled
from software_app.core.error_policy import classify_error, task_failure_metadata
from software_app.core.preflight import inspect_environment
from software_app.core.task_manager import TaskManager
from software_app.crawlers.webpage.client import _request_public_url
from software_app.ui.tk_app import SoftwareDesktop
from software_app.ui.task_queue_tab import TaskQueueTabMixin


class DesktopImprovementTests(unittest.TestCase):
    def setUp(self):
        HTTP_BACKOFF.clear()
        self.addCleanup(HTTP_BACKOFF.clear)

    def test_doctor_json_distinguishes_missing_tools_and_keeps_all_checks(self):
        from run_software import print_doctor

        driver = BrowserDriverStatus(Path("chromedriver"), "123.0.1", "123.0.2", "path", "available")
        output = StringIO()
        with (
            patch("software_app.core.preflight.chromedriver_status", return_value=driver) as browser,
            patch("software_app.core.preflight.find_ffmpeg", return_value=None),
            patch("software_app.core.preflight.find_aria2c", return_value=(Path("aria2c"), "path")),
            redirect_stdout(output),
        ):
            self.assertEqual(print_doctor(str(Path.cwd()), True, False), 1)
        browser.assert_called_once_with(auto_download=False)
        report = json.loads(output.getvalue())
        checks = {check["id"]: check for check in report["checks"]}
        self.assertFalse(report["ok"])
        self.assertIsNone(checks["output_directory"]["writable"])
        self.assertTrue(checks["chromedriver"]["ok"])
        self.assertEqual(checks["ffmpeg"]["code"], "ffmpeg_missing")
        self.assertTrue(checks["aria2"]["ok"])

    def test_failure_advice_uses_persisted_codes_and_retry_after(self):
        response = requests.Response()
        response.status_code = 429
        response.headers["Retry-After"] = "120"
        error = requests.HTTPError(response=response)
        with patch("software_app.core.error_policy.time.time", return_value=1000):
            metadata = task_failure_metadata(error, classify_error(error))
        self.assertEqual(metadata["retry_not_before"], 1120)
        state = TaskQueueTabMixin()
        state._open_task_repair_settings = Mock()
        row = {"status": "failed", "module_id": "ehentai", "target": "https://exhentai.org/g/1/a"}
        denial = [{"level": "error", "metadata_json": '{"error_code":"access_denied"}'}]
        advice, label, choose_login = state._task_failure_advice(row, {}, denial, {})
        self.assertIn("登录", label)
        choose_login()
        state._open_task_repair_settings.assert_called_once_with("ExHentai 里站")
        rate = [{"level": "error", "metadata_json": json.dumps(metadata)}]
        self.assertIn("后重试", state._task_failure_advice(row, {}, rate, {})[0])
        disk = [{"level": "error", "metadata_json": '{"error_code":"disk_full"}'}]
        self.assertEqual(state._task_failure_advice(row, {}, disk, {})[2], state._retry_task_with_new_directory)

    def test_retry_with_directory_override_prepares_the_task_in_that_directory(self):
        manager = Mock(spec=TaskManager)
        manager.storage = Mock()
        manager.storage.get_task.return_value = {
            "status": "failed", "module_id": "website", "target": "https://example.com/",
            "options_json": "{}", "output_dir": "previous",
        }
        new_directory = Path("chosen")
        manager.prepare_task_settings.side_effect = lambda module, target, directory, options: (directory, options)
        TaskManager.retry_task(manager, "old-id", output_dir_override=new_directory)
        self.assertEqual(manager.prepare_task_settings.call_args.args[2], new_directory)
        self.assertEqual(manager.start_task.call_args.args[2], new_directory)

    def test_retry_buttons_keep_original_by_default_and_current_is_explicit(self):
        row = {
            "task_id": "old",
            "module_id": "twitter",
            "target": "alice",
            "status": "failed",
            "options_json": '{"types":"1"}',
            "output_dir": "outputs",
        }
        state = SimpleNamespace(
            _selected_task_rows=lambda: [row],
            _task_can_retry=lambda item: True,
            manager=Mock(),
            status_var=Mock(),
            _task_callbacks=Mock(),
            _saved_format_options=Mock(return_value={"image_format": "jpg"}),
            _saved_archive_options=Mock(return_value={}),
            _decode_task_options=json.loads,
            _selected_types=lambda: "2",
            storage=Mock(),
            current_task_ids=set(),
            _append_log=Mock(),
            _refresh_tasks=Mock(),
            _follow_task_batch=Mock(),
            task_progress_var=Mock(),
            task_tree=Mock(),
            output_dir_var=Mock(),
        )
        state.manager.adapters = {"twitter": Mock()}
        state.manager.get_adapter.return_value.display_name = "Twitter"
        state.manager.retry_task.return_value.task_id = "new"

        def retry(task_id, _callbacks, **kwargs):
            kwargs["before_start"](row["module_id"], row["target"], Path(row["output_dir"]), {})
            return SimpleNamespace(task_id="new-" + task_id)

        state.manager.retry_task.side_effect = retry
        state.manager.has_active_task.return_value = False
        state.task_tree.exists.return_value = False
        state.storage.get_setting.side_effect = lambda key, default=None: default
        with patch("software_app.ui.task_queue_tab.messagebox.askyesno", return_value=True):
            TaskQueueTabMixin._retry_selected_task(state)
            self.assertNotIn("option_overrides", state.manager.retry_task.call_args.kwargs)
            state._saved_format_options.assert_not_called()
            TaskQueueTabMixin._retry_selected_task(state, use_current_settings=True)
        options = state.manager.retry_task.call_args.kwargs
        self.assertTrue(options["use_current_settings"])
        self.assertEqual(options["option_overrides"]["types"], "2")
        self.assertEqual(options["option_overrides"]["image_format"], "jpg")
        state.manager.retry_task.reset_mock()
        state._selected_task_rows = lambda: [row, dict(row, task_id="duplicate")]
        with patch("software_app.ui.task_queue_tab.messagebox.askyesno", return_value=True):
            TaskQueueTabMixin._retry_selected_task(state)
        self.assertEqual(state.manager.retry_task.call_count, 2)
        state._follow_task_batch.assert_called_with(["new-old"])
        self.assertIn("相同目标", state._append_log.call_args.args[0])
        state.manager.retry_task.reset_mock()
        state._selected_task_rows = lambda: [row]
        state.manager.has_active_task.return_value = True
        with (
            patch("software_app.ui.task_queue_tab.messagebox.askyesno", return_value=True),
            patch("software_app.ui.task_queue_tab.messagebox.showerror"),
        ):
            TaskQueueTabMixin._retry_selected_task(state)
        state.manager.retry_task.assert_called_once()

    def test_unscoped_cookie_cannot_cross_origin_on_redirect(self):
        session = requests.Session()
        self.addCleanup(session.close)
        session.cookies.set("synthetic_session", "secret-value")
        response = Mock(status_code=302, headers={"Location": "https://other.example/page"})
        with (
            patch.object(session, "get", return_value=response) as get,
            patch(
                "software_app.crawlers.webpage.client._validate_public_destination",
                side_effect=lambda url: url,
            ),
        ):
            with self.assertRaisesRegex(ValueError, "凭据"):
                _request_public_url(session, "https://original.example/page", timeout=(1, 1))
        self.assertEqual(get.call_count, 1)
        response.close.assert_called_once()

    def test_driver_without_chrome_is_not_reported_as_compatible(self):
        self.assertFalse(versions_compatible("", "123.0.1"))
        with (
            patch("software_app.core.browser_driver.chrome_version", return_value=""),
            patch(
                "software_app.core.browser_driver.find_existing_driver",
                return_value=(Path("driver.exe"), "path"),
            ),
            patch("software_app.core.browser_driver.chromedriver_version", return_value="123.0.1"),
        ):
            self.assertEqual(chromedriver_status().source, "browser-missing")

    def test_read_only_driver_check_does_not_copy_a_legacy_driver(self):
        with (
            patch("software_app.core.browser_driver.chrome_version", return_value="123.0.1"),
            patch(
                "software_app.core.browser_driver.find_existing_driver",
                return_value=(Path("driver.exe"), "path"),
            ),
            patch("software_app.core.browser_driver.chromedriver_version", return_value="123.0.1"),
            patch(
                "software_app.core.browser_driver.copy_driver_to_global",
            ) as copy,
        ):
            self.assertEqual(chromedriver_status().source, "path")
        copy.assert_not_called()

    def test_preflight_reports_driver_versions_path_and_does_not_install(self):
        status = BrowserDriverStatus(Path("driver.exe"), "123.1", "123.2", "path", "版本匹配")
        with (
            patch("software_app.core.preflight.chromedriver_status", return_value=status) as check,
            patch(
                "software_app.core.preflight.find_ffmpeg",
                return_value="ffmpeg.exe",
            ),
        ):
            report, driver = inspect_environment(Path.cwd())
        self.assertIn("123.1", driver)
        self.assertIn("123.2", driver)
        self.assertIn("driver.exe", driver)
        self.assertIn("ffmpeg.exe", report)
        check.assert_called_once_with(auto_download=False)

    def test_ui_log_redacts_direct_messages_and_trims_old_display_lines(self):
        widget = Mock()
        widget.index.return_value = "5501.0"
        state = SimpleNamespace(log_text=widget)
        SoftwareDesktop._append_log_batch(state, ["https://files.example/file?token=secret-token"])
        self.assertNotIn("secret-token", widget.insert.call_args.args[1])
        widget.delete.assert_called_once_with("1.0", "502.0")
        self.assertNotIn(
            "secret-token", SoftwareDesktop._friendly_error("failed https://files.example?token=secret-token", "预览")
        )

    def test_bluesky_429_retains_http_status_publishes_backoff_and_closes(self):
        session = Mock()
        response = Mock(status_code=429, headers={"Retry-After": "7"}, url="https://bsky.social/api")
        response.raise_for_status.side_effect = requests.HTTPError("429", response=response)
        session.request.return_value = response
        account = BlueskyAccountManager("owner.test", "secret", session=session)
        with self.assertRaises(requests.HTTPError) as caught:
            account._json("POST", response.url, json={"operation": "synthetic"})
        self.assertIs(caught.exception.response, response)
        response.close.assert_called_once()
        self.assertGreater(HTTP_BACKOFF.remaining(response.url), 0)
        self.assertEqual(session.request.call_count, 1)

    def test_cancelled_account_request_does_not_reach_session(self):
        import threading

        event = threading.Event()
        event.set()
        session = Mock()
        with network_task_scope(event), self.assertRaises(TaskCancelled):
            BlueskyAccountManager("owner.test", "secret", session=session)._json("GET", "https://bsky.social/api")
        session.request.assert_not_called()
