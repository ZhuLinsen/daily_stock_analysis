# -*- coding: utf-8 -*-
"""Regression tests for issue #2735.

After a ServerChan3 (Server酱3) push configuration was deleted (WebUI delete
plus removing/commenting the key in ``.env``), manual watchlist analysis kept
pushing with the removed credentials, while scheduled analysis and the WebUI
notification test correctly reported the channel as unconfigured.

Root cause: the WebUI config reload path (``SystemConfigService.update``)
calls ``setup_env(override=True)`` → ``load_dotenv(override=True)``, which
only assigns keys present in the file and never removes stale ``os.environ``
entries. Manual analysis builds its notifier from ``get_config()`` /
``os.getenv``, so it kept reading the stale process-env value. Scheduled runs
stay correct because ``main._reload_runtime_config`` additionally prunes
keys that vanished from the persisted ``.env``.
"""

import os
import tempfile
import unittest
from pathlib import Path

from src.config import Config, setup_env
from src.core.config_manager import ConfigManager
from src.notification import NotificationChannel, NotificationService
from src.services import system_config_service
from src.services.system_config_service import SystemConfigService


class EnvKeyRemovalReloadTestCase(unittest.TestCase):
    """The three config-reading paths must agree after a key is deleted."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.env_path = Path(self.temp_dir.name) / ".env"
        self.env_path.write_text(
            "SERVERCHAN3_SENDKEY=SCT_old_key\nSCHEDULE_ENABLED=true\n",
            encoding="utf-8",
        )
        os.environ["ENV_FILE"] = str(self.env_path)
        Config.reset_instance()
        self.manager = ConfigManager(env_path=self.env_path)
        self.service = SystemConfigService(manager=self.manager)
        # Simulate the historical runtime state: an earlier WebUI save ran
        # setup_env(override=True) and loaded the sendkey into os.environ,
        # and the managed-key baseline was captured at that point.
        setup_env(override=True)
        system_config_service.reset_env_file_managed_keys()
        system_config_service._prune_env_file_removed_keys(
            set(self.manager.read_config_map())
        )

    def tearDown(self) -> None:
        Config.reset_instance()
        os.environ.pop("SERVERCHAN3_SENDKEY", None)
        os.environ.pop("ENV_FILE", None)
        system_config_service.reset_env_file_managed_keys()
        self.temp_dir.cleanup()

    def _remove_sendkey_from_env_file(self) -> None:
        """Simulate delete-in-WebUI + comment-out-in-.env: key gone from file."""
        self.env_path.write_text("SCHEDULE_ENABLED=true\n", encoding="utf-8")

    def test_deleted_key_is_pruned_from_process_env_on_reload(self) -> None:
        self._remove_sendkey_from_env_file()
        version = self.manager.get_config_version()
        # Any subsequent WebUI save triggers the shared reload path.
        self.service.update(
            version,
            [{"key": "SCHEDULE_ENABLED", "value": "false"}],
            reload_now=True,
        )
        # Scheduled-run truth (main._reload_runtime_config semantics):
        self.assertIsNone(os.environ.get("SERVERCHAN3_SENDKEY"))
        # Manual-analysis truth (get_config + ChannelDetector):
        config = Config.get_instance()
        self.assertIsNone(config.serverchan3_sendkey)
        channels = NotificationService.detect_configured_channels(config)
        self.assertNotIn(NotificationChannel.SERVERCHAN3, channels)

    def test_unrelated_process_env_is_never_pruned(self) -> None:
        # Keys that never lived in the .env file (e.g. Docker ``environment:``
        # injections such as PATH) must survive the prune untouched.
        os.environ.setdefault("DSA_TEST_NEVER_IN_ENV_FILE", "keep-me")
        try:
            self._remove_sendkey_from_env_file()
            version = self.manager.get_config_version()
            self.service.update(
                version,
                [{"key": "SCHEDULE_ENABLED", "value": "false"}],
                reload_now=True,
            )
            self.assertEqual(
                os.environ.get("DSA_TEST_NEVER_IN_ENV_FILE"), "keep-me"
            )
            self.assertIsNone(os.environ.get("SERVERCHAN3_SENDKEY"))
        finally:
            os.environ.pop("DSA_TEST_NEVER_IN_ENV_FILE", None)

    def test_webui_save_then_delete_flow_stays_unconfigured(self) -> None:
        # Full WebUI lifecycle: save the sendkey, then clear the field in the
        # WebUI (empty submission), then also remove the leftover empty line
        # from .env. The channel must never resurrect.
        version = self.manager.get_config_version()
        self.service.update(
            version,
            [{"key": "SERVERCHAN3_SENDKEY", "value": ""}],
            reload_now=True,
        )
        self.assertFalse(Config.get_instance().serverchan3_sendkey)
        # Later manual .env cleanup removes the leftover empty assignment.
        self.env_path.write_text("SCHEDULE_ENABLED=true\n", encoding="utf-8")
        version = self.manager.get_config_version()
        self.service.update(
            version,
            [{"key": "SCHEDULE_ENABLED", "value": "false"}],
            reload_now=True,
        )
        config = Config.get_instance()
        self.assertIsNone(config.serverchan3_sendkey)
        self.assertNotIn(
            NotificationChannel.SERVERCHAN3,
            NotificationService.detect_configured_channels(config),
        )


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
