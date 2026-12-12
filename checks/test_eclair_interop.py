"""Unit tests for the manual Eclair interoperability harness."""

from __future__ import annotations

import re
import subprocess
import unittest
from unittest.mock import ANY, patch

from checks import eclair_interop


class EclairZmqConfigTests(unittest.TestCase):
    def test_eclair_block_endpoint_matches_knots_hashblock_publisher(self) -> None:
        compose = (eclair_interop.ROOT / "compose.yaml").read_text()
        knots_config = (eclair_interop.ROOT / "config/bitcoin.regtest.conf").read_text()
        knots_hashblock = re.search(r"(?m)^zmqpubhashblock=tcp://0\.0\.0\.0:(\d+)$", knots_config)
        eclair_block = re.search(r"(?m)^\s*-Declair\.bitcoind\.zmqblock=tcp://knots:(\d+)$", compose)

        self.assertIsNotNone(knots_hashblock)
        self.assertIsNotNone(eclair_block)
        self.assertEqual(eclair_block.group(1), knots_hashblock.group(1))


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
    def test_eclair_channel_lookup_uses_current_remote_peer_node_id(self) -> None:
        eclair_id = "03" + "a" * 64
        peers = (("CLN", "02" + "b" * 64), ("LND", "03" + "c" * 64))
        for peer_name, remote_peer_id in peers:
            with self.subTest(peer=peer_name):
                channel = {"nodeId": remote_peer_id, "state": "NORMAL"}
                with (
                    patch.object(eclair_interop, "knots", return_value={"blocks": 201}),
                    patch.object(eclair_interop, "eclair", side_effect=[{"blockHeight": 201}, [channel]]),
                    patch.object(eclair_interop, "peer_identity", return_value=remote_peer_id),
                    patch.object(
                        eclair_interop, "cln_channels", return_value=[{"state": "CHANNELD_NORMAL"}]
                    ) as cln_channels,
                    patch.object(eclair_interop, "lnd_channels", return_value=[{"active": True}]) as lnd_channels,
                    patch.object(eclair_interop, "lnd_pending_open_channels", return_value=[]) as lnd_pending_channels,
                    patch.object(eclair_interop, "cln", return_value={"blockheight": 201}),
                    patch.object(eclair_interop, "lnd", return_value={"block_height": 201}),
                ):
                    snapshot = eclair_interop.channel_snapshot(
                        peer_name, eclair_id, eclair_interop.time.monotonic() + 30
                    )

                self.assertEqual(snapshot["eclair_state"], ["NORMAL"])
                self.assertTrue(snapshot["eclair_open"])
                self.assertTrue(snapshot["peer_open"])
                if peer_name == "CLN":
                    cln_channels.assert_called_once_with(eclair_id, timeout=ANY)
                    lnd_channels.assert_not_called()
                    lnd_pending_channels.assert_not_called()
                else:
                    lnd_channels.assert_called_once_with(eclair_id, timeout=ANY)
                    lnd_pending_channels.assert_called_once_with(eclair_id, timeout=ANY)
                    cln_channels.assert_not_called()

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
        prefixed_status = "CHANNELD_AWAITING_LOCKIN:Funding needs 8 more confirmations to be ready."
        self.assertEqual(eclair_interop.cln_confirmation_countdown({"status": [prefixed_status]}), 8)
        self.assertTrue(eclair_interop.cln_waiting_for_confirmation({"status": [prefixed_status]}))
        self.assertTrue(eclair_interop.confirmation_wait_required("CLN", [], [{"status": [prefixed_status]}], []))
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
            "heights": {"knots": 101, "eclair": 100, "peer": 100},
        }
        self.assertFalse(eclair_interop.should_mine_confirmation_block(snapshot))
        snapshot["heights"]["eclair"] = 101
        self.assertFalse(eclair_interop.should_mine_confirmation_block(snapshot))
        snapshot["heights"]["peer"] = 101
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
        peer_open_only = {
            "peer_open": True,
            "eclair_open": False,
            "confirmation_wait": False,
            "heights": {"knots": 102, "eclair": 102, "peer": 102},
        }
        eclair_open_only = {
            "peer_open": False,
            "eclair_open": True,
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
                side_effect=[behind, ready_to_mine, awaiting_peer_ready, peer_open_only, eclair_open_only, opened],
            ),
            patch.object(eclair_interop, "xbt") as xbt,
            patch.object(eclair_interop.time, "monotonic", return_value=0),
            patch.object(eclair_interop.time, "sleep") as sleep,
        ):
            eclair_interop.wait_for_channel_open("CLN", "eclair-id", 10)

        xbt.assert_called_once_with("mine", "1", timeout=10)
        self.assertEqual(sleep.call_count, 4)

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
