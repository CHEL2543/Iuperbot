import tempfile
import unittest
from pathlib import Path

from scheduler import JobStore, format_duration, parse_duration


class DurationTests(unittest.TestCase):
    def test_supported_formats(self):
        self.assertEqual(parse_duration("30s"), 30)
        self.assertEqual(parse_duration("5m"), 300)
        self.assertEqual(parse_duration("2h"), 7200)
        self.assertEqual(parse_duration("1d"), 86400)
        self.assertEqual(parse_duration("1h 30m"), 5400)
        self.assertEqual(parse_duration("1h30m10s"), 5410)
        self.assertEqual(parse_duration("5 10"), 310)
        self.assertEqual(parse_duration("45"), 45)

    def test_invalid_and_bounds(self):
        self.assertIsNone(parse_duration(""))
        self.assertIsNone(parse_duration("0s"))
        self.assertIsNone(parse_duration("five minutes"))
        self.assertIsNone(parse_duration("5m garbage"))
        self.assertIsNone(parse_duration("400d"))

    def test_format_duration(self):
        self.assertEqual(format_duration(0), "0с")
        self.assertEqual(format_duration(3661), "1ч 1м 1с")


class JobStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = JobStore(Path(self.temp.name) / "jobs.sqlite3")

    def tearDown(self):
        self.temp.cleanup()

    def test_add_claim_and_complete(self):
        job_id = self.store.add_job("main", -1001, "hello", due_at=100)
        jobs = self.store.claim_due_jobs("main", now=100, limit=5)
        self.assertEqual([job["id"] for job in jobs], [job_id])
        self.assertEqual(self.store.get_job(job_id, "main")["status"], "sending")
        self.store.mark_sent(job_id)
        self.assertEqual(self.store.get_job(job_id, "main")["status"], "sent")
        self.assertEqual(self.store.claim_due_jobs("main", now=200), [])

    def test_cancel_pause_resume(self):
        job_id = self.store.add_job("main", 123, "text", due_at=1000)
        self.assertTrue(self.store.pause_job(job_id, "main", 123))
        self.assertEqual(self.store.get_job(job_id, "main")["status"], "paused")
        self.assertTrue(self.store.resume_job(job_id, "main", 123))
        self.assertTrue(self.store.cancel_job(job_id, "main", 123))
        self.assertFalse(self.store.cancel_job(job_id, "main", 123))

    def test_chat_isolation(self):
        first = self.store.add_job("main", 123, "one", due_at=1000)
        self.store.add_job("main", 456, "two", due_at=1000)
        self.assertTrue(self.store.cancel_job(first, "main", 123))
        self.assertEqual(len(self.store.list_jobs("main", 456)), 1)

    def test_cancel_all(self):
        self.store.add_job("main", 123, "one", due_at=1000)
        self.store.add_job("main", 123, "two", due_at=1000)
        self.assertEqual(self.store.cancel_all("main", 123), 2)
        self.assertEqual(self.store.list_jobs("main", 123), [])

    def test_interrupted_send_is_not_resent(self):
        job_id = self.store.add_job("main", 123, "one", due_at=100)
        self.store.claim_due_jobs("main", now=100)
        self.assertEqual(self.store.recover_interrupted_jobs(), 1)
        self.assertEqual(self.store.get_job(job_id, "main")["status"], "uncertain")
        self.assertEqual(self.store.claim_due_jobs("main", now=200), [])
        self.assertTrue(self.store.retry_uncertain(job_id, "main", 123))
        self.assertEqual(self.store.get_job(job_id, "main")["status"], "pending")

    def test_message_and_queue_limits(self):
        with self.assertRaises(ValueError):
            self.store.add_job("main", 123, "", due_at=100)
        with self.assertRaises(ValueError):
            self.store.add_job("main", 123, "x" * 4097, due_at=100)
        for index in range(50):
            self.store.add_job("main", 123, f"job {index}", due_at=1000 + index)
        with self.assertRaises(ValueError):
            self.store.add_job("main", 123, "one too many", due_at=2000)


if __name__ == "__main__":
    unittest.main()
