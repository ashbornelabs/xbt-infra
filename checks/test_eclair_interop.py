"""Unit tests for the manual Eclair interoperability harness."""

from __future__ import annotations

import subprocess
import unittest
from unittest.mock import patch

from checks import eclair_interop


class WaitForEclairApiTests(unittest.TestCase):
    def test_retries_transient_api_error_then_returns_getinfo(self) -> None:
        info = {"nodeId": "02abcd", "features": {"activated": {"option_blake2b": "mandatory"}}}
        with (
            patch.object(
                eclair_interop,
                "eclair",
                side_effect=[subprocess.CalledProcessError(1, ["xbt", "eclair", "getinfo"]), info],
            ) as eclair,
            patch.object(eclair_interop.time, "monotonic", side_effect=[0, 0, 0, 0]),
            patch.object(eclair_interop.time, "sleep") as sleep,
        ):
            self.assertEqual(eclair_interop.wait_for_eclair_api(5), info)

        self.assertEqual(eclair.call_count, 2)
        sleep.assert_called_once_with(0.5)
        self.assertEqual(eclair.call_args.kwargs, {"timeout": 5})

    def test_retries_invalid_getinfo_response(self) -> None:
        info = {"nodeId": "02abcd", "features": {}}
        with (
            patch.object(eclair_interop, "eclair", side_effect=[{"error": "starting"}, info]),
            patch.object(eclair_interop.time, "monotonic", side_effect=[0, 0, 0, 0]),
            patch.object(eclair_interop.time, "sleep"),
        ):
            self.assertEqual(eclair_interop.wait_for_eclair_api(5), info)

    def test_times_out_with_last_api_error(self) -> None:
        error = subprocess.CalledProcessError(1, ["xbt", "eclair", "getinfo"], stderr="API unavailable")
        with (
            patch.object(eclair_interop, "eclair", side_effect=error),
            patch.object(eclair_interop.time, "monotonic", side_effect=[0, 0, 1]),
            patch.object(eclair_interop.time, "sleep"),
            self.assertRaisesRegex(TimeoutError, "API unavailable"),
        ):
            eclair_interop.wait_for_eclair_api(1)


if __name__ == "__main__":
    unittest.main()
