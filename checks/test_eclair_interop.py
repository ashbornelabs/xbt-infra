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


class ChannelConfirmationWaitTests(unittest.TestCase):
    def test_cln_countdown_is_read_from_latest_status(self) -> None:
        channel = {
            "status": [
                "Funding needs 2 more confirmations to be ready.",
                "They've confirmed channel ready, we haven't yet.",
            ]
        }
        self.assertEqual(eclair_interop.cln_confirmation_countdown(channel), 0)
        self.assertEqual(
            eclair_interop.cln_confirmation_countdown({"status": ["Funding needs 2 more confirmations to be ready."]}),
            2,
        )
        self.assertTrue(
            eclair_interop.cln_waiting_for_confirmation(
                {"status": ["They've confirmed channel ready, we haven't yet."]}
            )
        )

    def test_funding_wait_states_and_lnd_countdown_trigger_block_mining(self) -> None:
        self.assertTrue(eclair_interop.confirmation_wait_required("CLN", ["WAIT_FOR_FUNDING_CONFIRMED"], [], []))
        self.assertFalse(eclair_interop.confirmation_wait_required("CLN", ["WAIT_FOR_CHANNEL_READY"], [], []))
        self.assertTrue(eclair_interop.confirmation_wait_required("LND", [], [], [{"confirmations_until_active": 2}]))

    def test_mining_waits_for_node_heights_to_catch_up(self) -> None:
        snapshot = {
            "peer_open": False,
            "eclair_open": False,
            "confirmation_wait": True,
            "heights": {"knots": 101, "eclair": 100, "peer": 101},
        }
        self.assertFalse(eclair_interop.should_mine_confirmation_block(snapshot))
        snapshot["heights"]["eclair"] = 101
        self.assertTrue(eclair_interop.should_mine_confirmation_block(snapshot))

    def test_wait_mines_only_when_needed_and_returns_after_both_nodes_open(self) -> None:
        behind = {
            "peer_open": False,
            "eclair_open": False,
            "confirmation_wait": True,
            "heights": {"knots": 101, "eclair": 100, "peer": 100},
        }
        ready_to_mine = {
            "peer_open": False,
            "eclair_open": False,
            "confirmation_wait": True,
            "heights": {"knots": 101, "eclair": 101, "peer": 101},
        }
        awaiting_peer_ready = {
            "peer_open": False,
            "eclair_open": False,
            "confirmation_wait": False,
            "heights": {"knots": 102, "eclair": 102, "peer": 102},
        }
        opened = {
            "peer_open": True,
            "eclair_open": True,
            "confirmation_wait": False,
            "heights": {"knots": 102, "eclair": 102, "peer": 102},
        }
        with (
            patch.object(
                eclair_interop,
                "channel_snapshot",
                side_effect=[behind, ready_to_mine, awaiting_peer_ready, opened],
            ),
            patch.object(eclair_interop, "xbt") as xbt,
            patch.object(eclair_interop.time, "monotonic", return_value=0),
            patch.object(eclair_interop.time, "sleep") as sleep,
        ):
            eclair_interop.wait_for_channel_open("CLN", "eclair-id", 10)

        xbt.assert_called_once_with("mine", "1", timeout=10)
        self.assertEqual(sleep.call_count, 2)

    def test_channel_wait_timeout_includes_last_state(self) -> None:
        snapshot = {
            "peer": "CLN",
            "peer_state": ["CHANNELD_AWAITING_LOCKIN"],
            "eclair_state": ["WAIT_FOR_CHANNEL_READY"],
            "peer_open": False,
            "eclair_open": False,
            "confirmation_wait": False,
            "heights": {"knots": 101, "eclair": 101, "peer": 101},
        }
        with (
            patch.object(eclair_interop, "channel_snapshot", return_value=snapshot),
            patch.object(eclair_interop.time, "monotonic", side_effect=[0, 10]),
            self.assertRaisesRegex(TimeoutError, "CHANNELD_AWAITING_LOCKIN"),
        ):
            eclair_interop.wait_for_channel_open("CLN", "eclair-id", 5)


if __name__ == "__main__":
    unittest.main()
