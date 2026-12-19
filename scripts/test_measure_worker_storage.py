"""Offline tests for the storage measurement result parser."""

import importlib.util
from pathlib import Path
import unittest

SPEC = importlib.util.spec_from_file_location(
    "worker_storage", Path(__file__).with_name("measure-worker-storage.py")
)
storage = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(storage)


def direction(iops, ios=100):
    return {
        "iops": iops,
        "total_ios": ios,
        "clat_ns": {"percentile": {"95.000000": 12400}},
    }


class StorageMeasurementTests(unittest.TestCase):
    def test_mixed_iops_is_rounded_down_and_latency_is_reported(self):
        report = storage.summarize({
            "jobs": [{"error": 0, "read": direction(102.9), "write": direction(23.8)}]
        })
        self.assertEqual(report["mixed_iops"], 126)
        self.assertEqual(report["read_p95_completion_latency_ns"], 12400)
        self.assertEqual(report["write_p95_completion_latency_ns"], 12400)

    def test_rejects_failed_job_and_missing_io_direction(self):
        for error, ios in [(5, 100), (0, 0)]:
            with self.subTest(error=error, ios=ios), self.assertRaises(ValueError):
                storage.summarize({
                    "jobs": [{"error": error, "read": direction(10), "write": direction(5, ios)}]
                })


if __name__ == "__main__":
    unittest.main()
