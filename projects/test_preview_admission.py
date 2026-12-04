from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from .preview_admission import PreviewAdmission, eligible_preview_ticket


class PreviewAdmissionTests(SimpleTestCase):
    def test_retries_keep_order_and_expired_waiters_do_not_block(self):
        queue = PreviewAdmission()
        self.assertFalse(queue.request((1, 1), 0, now=10))
        self.assertFalse(queue.request((2, 1), 0, now=11))
        self.assertFalse(queue.request((1, 1), 0, now=15))
        self.assertFalse(queue.request((3, 1), 1, now=16))
        self.assertTrue(queue.request((1, 1), 1, now=17))
        self.assertTrue(queue.request((3, 1), 1, now=36))

    def test_availability_signals_only_the_eligible_owner_and_project(self):
        queue = PreviewAdmission()
        queue.request((1, 1), 0, now=10)
        queue.request((2, 2), 0, now=11)
        with TemporaryDirectory() as root:
            with override_settings(TINYMIST_PREVIEW_QUEUE_STATE=str(Path(root) / "availability.json")):
                with patch("projects.preview_admission.monotonic", return_value=12):
                    queue.publish(1)
                    self.assertEqual(eligible_preview_ticket(1, 1), 10)
                    self.assertIsNone(eligible_preview_ticket(1, 2))
                    self.assertIsNone(eligible_preview_ticket(2, 2))
                with patch("projects.preview_admission.monotonic", return_value=34):
                    self.assertEqual(eligible_preview_ticket(2, 2), 11)
