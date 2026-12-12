#!/usr/bin/env python3
"""Run opt-in Eclair/CLN/LND XBT interoperability checks on regtest."""

from __future__ import annotations

import argparse
import json
import re
import secrets
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
XBT = ROOT / "bin" / "xbt"
OPTION_BLAKE2B = 512
OPTION_UNIFIED_SIGS = 514
XBT_BOLT_COMMIT = "1f3d88f79c46bd39d06114f23fbbafbff035938a"
CLN_SOURCE_TAG = "v26.06.10-blake2b.3"
CLN_SOURCE_COMMIT = "39d59707b1f202e8a523f19e66bad17c429b6d26"
LND_SOURCE_TAG = "v0.21.8-beta-blake2b.24.6"
LND_SOURCE_COMMIT = "d45c5fc1f5ccd0bc0dea4867154b54d1d874ad2f"
PEERS = (("CLN", "cln"), ("LND", "lnd"))
CHANNEL_SAT = 1_000_000
ECLAIR_PUSH_MSAT = 500_000_000
PAYMENT_SAT = 50_000
RETURN_PAYMENT_SAT = 20_000
SIGHASH_ALL_UNIFIED = 0x21
CLOSING_FEERANGE = '["253perkw","100000perkw"]'
ECLAIR_FUNDING_WAIT_STATES = {"WAIT_FOR_FUNDING_CONFIRMED", "WAIT_FOR_DUAL_FUNDING_CONFIRMED"}
CLN_FUNDING_WAIT = re.compile(r"(?:[^:]+:)?Funding needs (\d+) more confirmations to be ready\.")


def run_command(command: list[str], timeout: float | None = None) -> str:
    result = subprocess.run(command, check=True, capture_output=True, text=True, timeout=timeout)
    return result.stdout.strip()


def xbt(*args: str, timeout: float | None = None) -> str:
    return run_command([str(XBT), *args], timeout=timeout)


def json_output(*args: str, timeout: float | None = None) -> Any:  # noqa: ANN401
    return json.loads(xbt(*args, timeout=timeout))


def cln(*args: str, timeout: float | None = None) -> Any:  # noqa: ANN401
    # -N none drops progress notifications some CLN commands print before their JSON reply.
    return json_output("cln", "-N", "none", *args, timeout=timeout)


def lnd(*args: str, timeout: float | None = None) -> Any:  # noqa: ANN401
    return json_output("lnd", *args, timeout=timeout)


def eclair(*args: str, timeout: float | None = None) -> Any:  # noqa: ANN401
    return json_output("eclair", *args, timeout=timeout)


def knots(*args: str, timeout: float | None = None) -> Any:  # noqa: ANN401
    return json_output("cli", *args, timeout=timeout)


def json_values(output: str) -> list[Any]:
    """Decode JSON values concatenated by LND's streaming CLI commands."""
    decoder = json.JSONDecoder()
    values = []
    remaining = output.lstrip()
    while remaining:
        value, end = decoder.raw_decode(remaining)
        values.append(value)
        remaining = remaining[end:].lstrip()
    return values


def container_image(service: str) -> dict[str, str]:
    env_files = ["--env-file", str(ROOT / ".env")]
    local_env = ROOT / ".env.local"
    if local_env.is_file():
        env_files.extend(("--env-file", str(local_env)))
    compose = ["docker", "compose", "--project-directory", str(ROOT), *env_files]
    container_id = run_command([*compose, "ps", "--quiet", service])
    if not container_id:
        raise RuntimeError(f"{service} is not running; start the environment with bin/xbt up --eclair")
    image = run_command(["docker", "inspect", "--format", "{{.Config.Image}}|{{.Image}}", container_id])
    reference, image_id = image.split("|", maxsplit=1)
    return {"reference": reference, "image_id": image_id}


def feature_names(info: dict[str, Any]) -> set[str]:
    features = info.get("features")
    if isinstance(features, dict):
        features = features.get("activated", features)
    if not isinstance(features, dict):
        raise ValueError(f"Eclair getinfo returned an unexpected features value: {features!r}")
    return {str(name) for name in features}


def has_either_bit(features: int, even_bit: int) -> bool:
    """Return whether a feature is set as required (even bit) or optional (odd bit)."""
    return bool((features >> even_bit) & 1 or (features >> (even_bit + 1)) & 1)


def wait_until(condition: Callable[[], bool], description: str, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() >= deadline:
            raise TimeoutError(f"timed out after {timeout}s waiting for {description}")
        time.sleep(0.5)


def wait_for_eclair_api(timeout: float) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last_error = "Eclair API has not returned a valid getinfo response"
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f"timed out after {timeout}s waiting for Eclair API readiness; {last_error}")
        try:
            info = eclair("getinfo", timeout=remaining)
        except (OSError, subprocess.SubprocessError, ValueError) as error:
            detail = getattr(error, "stderr", None) or getattr(error, "stdout", None) or str(error)
            last_error = str(detail).strip()
        else:
            if (
                isinstance(info, dict)
                and isinstance(info.get("nodeId"), str)
                and isinstance(info.get("features"), dict)
            ):
                return info
            last_error = f"unexpected getinfo response: {info!r}"

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f"timed out after {timeout}s waiting for Eclair API readiness; {last_error}")
        time.sleep(min(0.5, remaining))


class Checks:
    def __init__(self) -> None:
        self.failures = 0

    def expect(self, condition: bool, description: str, found: object = None) -> None:
        if condition:
            print(f"ok: {description}")
        else:
            print(f"FAIL: {description} (found: {found})", file=sys.stderr)
            self.failures += 1


def peer_id(peer: dict[str, Any]) -> str | None:
    value = peer.get("id", peer.get("pub_key", peer.get("nodeId")))
    return str(value) if value is not None else None


def eclair_has_peer(node_id: str) -> bool:
    return any(peer_id(peer) == node_id for peer in eclair("peers"))


def cln_peer_features(node_id: str) -> int | None:
    peers = cln("listpeers", node_id).get("peers", [])
    for peer in peers:
        if peer_id(peer) == node_id:
            return int(peer["features"], 16)
    return None


def lnd_peer_features(node_id: str) -> set[int] | None:
    peers = lnd("listpeers").get("peers", [])
    for peer in peers:
        if peer_id(peer) == node_id:
            return {int(bit) for bit in peer["features"]}
    return None


def peer_identity(name: str, timeout: float | None = None) -> str:
    if name == "CLN":
        return str(cln("getinfo", timeout=timeout)["id"])
    return str(lnd("getinfo", timeout=timeout)["identity_pubkey"])


def collect_metadata(args: argparse.Namespace, eclair_info: dict[str, Any]) -> dict[str, Any]:
    cln_info = cln("getinfo")
    lnd_info = lnd("getinfo")
    knots_info = knots("getnetworkinfo")
    chain_info = knots("getblockchaininfo")
    deployment_info = knots("getdeploymentinfo")
    return {
        "xbt_bolts_commit": XBT_BOLT_COMMIT,
        "eclair_source_commit": args.eclair_source_commit,
        "eclair_source_state": args.eclair_source_state,
        "nodes": {
            "knots": {
                "version": knots_info.get("subversion"),
                "network": chain_info.get("chain"),
                "height": chain_info.get("blocks"),
                "deployments": deployment_info,
                "image": container_image("knots"),
            },
            "cln": {
                "source_revision": {"tag": CLN_SOURCE_TAG, "commit": CLN_SOURCE_COMMIT},
                "version": cln_info.get("version"),
                "node_id": cln_info.get("id"),
                "image": container_image("cln"),
            },
            "lnd": {
                "source_revision": {"tag": LND_SOURCE_TAG, "commit": LND_SOURCE_COMMIT},
                "version": lnd_info.get("version"),
                "node_id": lnd_info.get("identity_pubkey"),
                "image": container_image("lnd"),
            },
            "eclair": {
                "version": eclair_info.get("version"),
                "node_id": eclair_info.get("nodeId"),
                "features": eclair_info.get("features"),
                "image": container_image("eclair"),
            },
        },
    }


def check_eclair_features(checks: Checks, info: dict[str, Any]) -> None:
    names = feature_names(info)
    for name in ("option_blake2b", "option_unified_sigs"):
        checks.expect(name in names, f"Eclair advertises {name}", sorted(names))


def connect_and_check_peer(checks: Checks, name: str, service: str, eclair_id: str, timeout: float) -> None:
    remote_id = peer_identity(name)
    if not eclair_has_peer(remote_id):
        xbt("eclair", "connect", f"--uri={remote_id}@{service}:9735")
    wait_until(lambda: eclair_has_peer(remote_id), f"Eclair completes peer initialization with {name}", timeout)

    if name == "CLN":
        wait_until(lambda: cln_peer_features(eclair_id) is not None, f"CLN sees Eclair peer {eclair_id}", timeout)
        remote_features = cln_peer_features(eclair_id)
        if remote_features is not None:
            for feature, bit in (
                ("option_blake2b", OPTION_BLAKE2B),
                ("option_unified_sigs", OPTION_UNIFIED_SIGS),
            ):
                checks.expect(has_either_bit(remote_features, bit), f"CLN sees Eclair advertise {feature}")
    else:
        wait_until(lambda: lnd_peer_features(eclair_id) is not None, f"LND sees Eclair peer {eclair_id}", timeout)
        remote_features = lnd_peer_features(eclair_id)
        if remote_features is not None:
            for feature, bit in (
                ("option_blake2b", OPTION_BLAKE2B),
                ("option_unified_sigs", OPTION_UNIFIED_SIGS),
            ):
                checks.expect(
                    bit in remote_features or bit + 1 in remote_features,
                    f"LND sees Eclair advertise {feature}",
                )


def fund_cln(timeout: float) -> None:
    xbt("fund", cln("newaddr")["p2tr"], "1")
    wait_until(
        lambda: any(output["status"] == "confirmed" for output in cln("listfunds")["outputs"]),
        "CLN sees its funds",
        timeout,
    )


def cln_channels(eclair_id: str, timeout: float | None = None) -> list[dict[str, Any]]:
    return cln("listpeerchannels", eclair_id, timeout=timeout).get("channels", [])


def eclair_channels(remote_peer_id: str, timeout: float | None = None) -> list[dict[str, Any]]:
    channels = eclair("channels", timeout=timeout)
    return [channel for channel in channels if peer_id(channel) == remote_peer_id]


def lnd_channels(eclair_id: str, timeout: float | None = None) -> list[dict[str, Any]]:
    channels = lnd("listchannels", timeout=timeout).get("channels", [])
    return [channel for channel in channels if channel.get("remote_pubkey") == eclair_id]


def lnd_pending_open_channels(eclair_id: str, timeout: float | None = None) -> list[dict[str, Any]]:
    pending = lnd("pendingchannels", timeout=timeout).get("pending_open_channels", [])
    return [channel for channel in pending if channel.get("channel", {}).get("remote_node_pub") == eclair_id]


def cln_confirmation_countdown(channel: dict[str, Any]) -> int | None:
    statuses = channel.get("status", [])
    if isinstance(statuses, str):
        statuses = [statuses]
    if not isinstance(statuses, list) or not statuses or not isinstance(statuses[-1], str):
        return None
    status = statuses[-1]
    match = CLN_FUNDING_WAIT.fullmatch(status)
    if match:
        return int(match.group(1))
    if "confirmed channel ready" in status or "Channel ready for use" in status or "Funding depth reached" in status:
        return 0
    return None


def cln_waiting_for_confirmation(channel: dict[str, Any]) -> bool:
    if (cln_confirmation_countdown(channel) or 0) > 0:
        return True
    statuses = channel.get("status", [])
    if isinstance(statuses, str):
        statuses = [statuses]
    return bool(statuses) and statuses[-1] == "They've confirmed channel ready, we haven't yet."


def command_before_deadline(deadline: float, description: str, command: Callable[..., Any], *args: str) -> Any:  # noqa: ANN401
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError(f"timed out waiting for {description}")
    return command(*args, timeout=remaining)


def confirmation_wait_required(
    peer_name: str,
    eclair_states: list[Any],
    peer_channels: list[dict[str, Any]],
    pending_channels: list[dict[str, Any]],
) -> bool:
    if any(state in ECLAIR_FUNDING_WAIT_STATES for state in eclair_states):
        return True
    if peer_name == "CLN":
        return any(cln_waiting_for_confirmation(channel) for channel in peer_channels)
    if peer_name == "LND":
        return any(int(channel.get("confirmations_until_active", 0)) > 0 for channel in pending_channels)
    raise ValueError(f"unsupported channel peer: {peer_name}")


def should_mine_confirmation_block(snapshot: dict[str, Any]) -> bool:
    if snapshot["peer_open"] and snapshot["eclair_open"]:
        return False
    heights = snapshot["heights"]
    nodes_caught_up = heights["eclair"] >= heights["knots"] and heights["peer"] >= heights["knots"]
    return snapshot["confirmation_wait"] and nodes_caught_up


def channel_snapshot(peer_name: str, eclair_id: str, deadline: float) -> dict[str, Any]:
    if peer_name not in {"CLN", "LND"}:
        raise ValueError(f"unsupported channel peer: {peer_name}")
    knots_height = int(command_before_deadline(deadline, "Knots height", knots, "getblockchaininfo")["blocks"])
    eclair_info = command_before_deadline(deadline, "Eclair getinfo", eclair, "getinfo")
    remote_peer_id = command_before_deadline(deadline, f"{peer_name} node identity", peer_identity, peer_name)
    eclair_peer_channels = command_before_deadline(deadline, "Eclair channels", eclair_channels, remote_peer_id)
    eclair_states = [channel.get("state") for channel in eclair_peer_channels]
    pending_channels: list[dict[str, Any]] = []

    if peer_name == "CLN":
        peer_channels = command_before_deadline(deadline, "CLN channel state", cln_channels, eclair_id)
        peer_states = [channel.get("state") for channel in peer_channels]
        peer_status = [channel.get("status", []) for channel in peer_channels]
        countdowns = [cln_confirmation_countdown(channel) for channel in peer_channels]
        peer_open = any(state == "CHANNELD_NORMAL" for state in peer_states)
        peer_height = int(command_before_deadline(deadline, "CLN block height", cln, "getinfo")["blockheight"])
    elif peer_name == "LND":
        peer_channels = command_before_deadline(deadline, "LND channel state", lnd_channels, eclair_id)
        peer_states = ["ACTIVE" if channel.get("active") else "INACTIVE" for channel in peer_channels]
        pending_channels = command_before_deadline(
            deadline, "LND pending channel state", lnd_pending_open_channels, eclair_id
        )
        countdowns = [int(channel.get("confirmations_until_active", 0)) for channel in pending_channels]
        peer_status = [{"confirmations_until_active": count} for count in countdowns]
        peer_open = any(channel.get("active") is True for channel in peer_channels)
        peer_height = int(command_before_deadline(deadline, "LND block height", lnd, "getinfo")["block_height"])
    else:
        raise ValueError(f"unsupported channel peer: {peer_name}")

    return {
        "peer": peer_name,
        "eclair_state": eclair_states,
        "peer_state": peer_states,
        "peer_status": peer_status,
        "confirmation_countdowns": countdowns,
        "confirmation_wait": confirmation_wait_required(
            peer_name,
            eclair_states,
            peer_channels,
            pending_channels,
        ),
        "eclair_open": "NORMAL" in eclair_states,
        "peer_open": peer_open,
        "heights": {
            "knots": knots_height,
            "eclair": int(eclair_info["blockHeight"]),
            "peer": peer_height,
        },
    }


def wait_for_channel_open(peer_name: str, eclair_id: str, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    last_snapshot: dict[str, Any] = {}
    description = f"{peer_name} and Eclair to report an open channel"
    while True:
        try:
            snapshot = channel_snapshot(peer_name, eclair_id, deadline)
        except (subprocess.TimeoutExpired, TimeoutError) as error:
            raise TimeoutError(
                f"timed out after {timeout}s waiting for {description}; last state: {last_snapshot}"
            ) from error
        last_snapshot = snapshot
        if snapshot["peer_open"] and snapshot["eclair_open"]:
            return

        if should_mine_confirmation_block(snapshot):
            try:
                command_before_deadline(deadline, description, xbt, "mine", "1")
            except (subprocess.TimeoutExpired, TimeoutError) as error:
                raise TimeoutError(
                    f"timed out after {timeout}s waiting for {description}; last state: {last_snapshot}"
                ) from error
            continue

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f"timed out after {timeout}s waiting for {description}; last state: {last_snapshot}")
        time.sleep(min(0.5, remaining))


def open_cln_channel(checks: Checks, eclair_id: str, timeout: float) -> None:
    if cln_channels(eclair_id):
        raise RuntimeError("CLN already has a channel with Eclair; start with fresh Lightning volumes")
    fund_cln(timeout)
    result = cln(
        "-k",
        "fundchannel",
        f"id={eclair_id}",
        f"amount={CHANNEL_SAT}sat",
        f"push_msat={ECLAIR_PUSH_MSAT}msat",
    )
    channel_type = result["channel_type"]["bits"]
    checks.expect(channel_type == [12, 22, OPTION_UNIFIED_SIGS], "XBT channel type is [12, 22, 514]", channel_type)
    wait_for_channel_open("CLN", eclair_id, timeout)


def assert_bolt11_feature(checks: Checks, name: str, invoice: str) -> None:
    features = int(cln("decode", invoice)["features"], 16)
    checks.expect(has_either_bit(features, OPTION_BLAKE2B), f"{name} BOLT 11 invoice carries option_blake2b")


def check_bolt11_payments(checks: Checks) -> None:
    cln_label = f"eclair-bolt11-{secrets.token_hex(8)}"
    cln_invoice = cln("invoice", f"{PAYMENT_SAT * 1000}msat", cln_label, "Eclair interop BOLT 11")["bolt11"]
    assert_bolt11_feature(checks, "CLN", cln_invoice)
    xbt("eclair", "payinvoice", f"--invoice={cln_invoice}", "--blocking=true")

    def cln_invoice_paid() -> bool:
        invoices = cln("listinvoices", cln_label)["invoices"]
        return bool(invoices and invoices[0]["status"] == "paid")

    wait_until(cln_invoice_paid, "CLN records Eclair's BOLT 11 payment", 60)
    checks.expect(True, "Eclair pays a CLN BOLT 11 invoice")

    eclair_invoice = eclair(
        "createinvoice",
        f"--amountMsat={RETURN_PAYMENT_SAT * 1000}",
        "--description=CLN interop BOLT 11",
    )["serialized"]
    assert_bolt11_feature(checks, "Eclair", eclair_invoice)
    result = cln("pay", eclair_invoice)
    checks.expect(result["status"] == "complete", "CLN pays an Eclair BOLT 11 invoice", result["status"])


def assert_bolt12_feature_fields(checks: Checks, name: str, decoded: dict[str, Any], fields: tuple[str, ...]) -> None:
    for field in fields:
        vector = decoded.get(field)
        if not isinstance(vector, str):
            checks.expect(False, f"{name} {field} carries option_blake2b", vector)
            continue
        checks.expect(
            has_either_bit(int(vector, 16), OPTION_BLAKE2B),
            f"{name} {field} carries option_blake2b",
            vector,
        )


def check_bolt12_payments(checks: Checks) -> None:
    eclair_offer_data = eclair("createoffer", "--description=Eclair CLN interop", f"--amountMsat={PAYMENT_SAT * 1000}")
    eclair_offer = eclair_offer_data["encoded"]
    eclair_offer_decoded = cln("decode", eclair_offer)
    assert_bolt12_feature_fields(checks, "Eclair offer", eclair_offer_decoded, ("offer_features",))

    fetched = cln("fetchinvoice", eclair_offer)
    eclair_offer_invoice = fetched["invoice"]
    decoded_invoice = cln("decode", eclair_offer_invoice)
    assert_bolt12_feature_fields(
        checks,
        "Eclair offer response",
        decoded_invoice,
        ("offer_features", "invreq_features", "invoice_features"),
    )
    result = cln("pay", eclair_offer_invoice)
    checks.expect(result["status"] == "complete", "CLN pays an Eclair BOLT 12 offer", result["status"])

    cln_label = f"cln-bolt12-{secrets.token_hex(8)}"
    cln_offer_data = cln(
        "-k",
        "offer",
        f"amount={PAYMENT_SAT}sat",
        "description=CLN Eclair interop",
        f"label={cln_label}",
    )
    cln_offer = cln_offer_data["bolt12"]
    cln_offer_decoded = cln("decode", cln_offer)
    assert_bolt12_feature_fields(checks, "CLN offer", cln_offer_decoded, ("offer_features",))

    xbt(
        "eclair",
        "payoffer",
        f"--offer={cln_offer}",
        f"--amountMsat={PAYMENT_SAT * 1000}",
        "--blocking=true",
    )
    issued = cln("-k", "listinvoices", f"offer_id={cln_offer_data['offer_id']}")["invoices"]
    paid_invoice = next((invoice for invoice in issued if invoice.get("status") == "paid"), None)
    checks.expect(paid_invoice is not None, "CLN records Eclair's BOLT 12 offer payment")
    if paid_invoice is not None and isinstance(paid_invoice.get("bolt12"), str):
        decoded_paid_invoice = cln("decode", paid_invoice["bolt12"])
        assert_bolt12_feature_fields(
            checks,
            "CLN offer response",
            decoded_paid_invoice,
            ("offer_features", "invreq_features", "invoice_features"),
        )
    elif paid_invoice is not None:
        checks.expect(False, "CLN offer response includes a decodable BOLT 12 invoice", paid_invoice)


def check_cooperative_close(checks: Checks, eclair_id: str) -> None:
    result = cln("-k", "close", f"id={eclair_id}", f"feerange={CLOSING_FEERANGE}")
    checks.expect(result.get("type") == "mutual", "CLN and Eclair complete a cooperative close", result.get("type"))
    if result.get("type") != "mutual":
        return
    closing_tx = knots("decoderawtransaction", result["txs"][0])
    witness = closing_tx["vin"][0]["txinwitness"]
    signatures = witness[1:3]
    sighash_types = [int(signature[-2:], 16) for signature in signatures]
    checks.expect(
        len(witness) == 4 and sighash_types == [SIGHASH_ALL_UNIFIED] * 2,
        "both cooperative-close signatures use SIGHASH_ALL_UNIFIED",
        witness,
    )
    xbt("mine", "1")


def check_cln_interop(checks: Checks, eclair_id: str, timeout: float) -> None:
    open_cln_channel(checks, eclair_id, timeout)
    check_bolt11_payments(checks)
    check_bolt12_payments(checks)
    check_cooperative_close(checks, eclair_id)


def fund_lnd(timeout: float) -> None:
    address = lnd("newaddress", "p2wkh")["address"]
    xbt("fund", address, "1")
    wait_until(
        lambda: int(lnd("walletbalance")["confirmed_balance"]) > 0,
        "LND sees its funds",
        timeout,
    )


def open_lnd_channel(checks: Checks, eclair_id: str, timeout: float) -> None:
    if lnd_channels(eclair_id):
        raise RuntimeError("LND already has a channel with Eclair; start with fresh Lightning volumes")
    fund_lnd(timeout)
    xbt(
        "lnd",
        "openchannel",
        f"--node_key={eclair_id}",
        f"--local_amt={CHANNEL_SAT}",
        f"--push_amt={ECLAIR_PUSH_MSAT // 1000}",
        "--sat_per_vbyte=1",
    )
    wait_for_channel_open("LND", eclair_id, timeout)
    channel = next(channel for channel in lnd_channels(eclair_id) if channel["active"])
    checks.expect(channel.get("unified_sigs") is True, "LND marks the Eclair channel as using unified signatures")


def lnd_pay_bolt11(invoice: str) -> dict[str, Any]:
    outcomes = json_values(xbt("lnd", "payinvoice", "--force", "--json", invoice))
    if not outcomes:
        raise ValueError("LND payinvoice returned no payment updates")
    return outcomes[-1]


def check_lnd_bolt11_payments(checks: Checks) -> None:
    lnd_invoice = lnd("addinvoice", "--amt", str(PAYMENT_SAT))["payment_request"]
    assert_bolt11_feature(checks, "LND", lnd_invoice)
    eclair("payinvoice", f"--invoice={lnd_invoice}", "--blocking=true")
    payment_hash = lnd("decodepayreq", lnd_invoice)["payment_hash"]
    wait_until(
        lambda: lnd("lookupinvoice", payment_hash)["state"] == "SETTLED",
        "LND records Eclair's BOLT 11 payment",
        60,
    )
    checks.expect(True, "Eclair pays an LND BOLT 11 invoice")

    eclair_invoice = eclair(
        "createinvoice",
        f"--amountMsat={RETURN_PAYMENT_SAT * 1000}",
        "--description=LND interop BOLT 11",
    )["serialized"]
    assert_bolt11_feature(checks, "Eclair", eclair_invoice)
    result = lnd_pay_bolt11(eclair_invoice)
    checks.expect(result["status"] == "SUCCEEDED", "LND pays an Eclair BOLT 11 invoice", result["status"])


def check_lnd_bolt12_payments(checks: Checks) -> None:
    eclair_offer = eclair(
        "createoffer",
        "--description=Eclair LND interop",
        f"--amountMsat={PAYMENT_SAT * 1000}",
    )["encoded"]
    assert_bolt12_feature_fields(checks, "Eclair offer", cln("decode", eclair_offer), ("offer_features",))

    fetched = lnd("offer", "fetchinvoice", eclair_offer)
    eclair_offer_invoice = fetched["bolt12"]
    assert_bolt12_feature_fields(
        checks,
        "Eclair offer response",
        cln("decode", eclair_offer_invoice),
        ("offer_features", "invreq_features", "invoice_features"),
    )
    payment = lnd("offer", "pay", f"--invoice={eclair_offer_invoice}")
    checks.expect(bool(payment.get("payment_preimage")), "LND pays an Eclair BOLT 12 offer")

    created = lnd(
        "offer",
        "create",
        "--description=LND Eclair interop",
        f"--amount_msat={PAYMENT_SAT * 1000}",
        f"--label=lnd-eclair-{secrets.token_hex(8)}",
    )["offer"]
    lnd_offer = created["bolt12"]
    assert_bolt12_feature_fields(checks, "LND offer", cln("decode", lnd_offer), ("offer_features",))

    eclair(
        "payoffer",
        f"--offer={lnd_offer}",
        f"--amountMsat={PAYMENT_SAT * 1000}",
        "--blocking=true",
    )
    issued = lnd("offer", "invoices", f"--offer_id={created['offer_id']}")["invoices"]
    settled_invoice = next((invoice for invoice in issued if invoice["state"] == "SETTLED"), None)
    checks.expect(settled_invoice is not None, "LND records Eclair's BOLT 12 offer payment")
    if settled_invoice is not None:
        assert_bolt12_feature_fields(
            checks,
            "LND offer response",
            cln("decode", settled_invoice["bolt12"]),
            ("offer_features", "invreq_features", "invoice_features"),
        )


def check_lnd_cooperative_close(checks: Checks, eclair_id: str) -> None:
    channel = next(channel for channel in lnd_channels(eclair_id) if channel["active"])
    result = lnd("closechannel", f"--chan_point={channel['channel_point']}", "--sat_per_vbyte=1")
    txid = result["closing_txid"]
    witness = knots("getrawtransaction", txid, "true")["vin"][0]["txinwitness"]
    signatures = witness[1:3]
    sighash_types = [int(signature[-2:], 16) for signature in signatures]
    checks.expect(
        len(witness) == 4 and sighash_types == [SIGHASH_ALL_UNIFIED] * 2,
        "both Eclair-LND cooperative-close signatures use SIGHASH_ALL_UNIFIED",
        witness,
    )
    xbt("mine", "1")


def check_lnd_interop(checks: Checks, eclair_id: str, timeout: float) -> None:
    open_lnd_channel(checks, eclair_id, timeout)
    check_lnd_bolt11_payments(checks)
    check_lnd_bolt12_payments(checks)
    check_lnd_cooperative_close(checks, eclair_id)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--eclair-source-commit", required=True, help="git commit used to build the Eclair image")
    parser.add_argument("--eclair-source-state", choices=("clean", "dirty"), required=True)
    parser.add_argument(
        "--timeout", type=float, default=60, help="seconds to wait for Eclair API and peer init (default: %(default)s)"
    )
    return parser.parse_args()


def run(args: argparse.Namespace) -> int:
    eclair_info = wait_for_eclair_api(args.timeout)
    metadata = collect_metadata(args, eclair_info)
    print("run metadata:")
    print(json.dumps(metadata, indent=2, sort_keys=True))

    checks = Checks()
    check_eclair_features(checks, eclair_info)
    eclair_id = str(eclair_info["nodeId"])
    for name, service in PEERS:
        connect_and_check_peer(checks, name, service, eclair_id, args.timeout)
    check_cln_interop(checks, eclair_id, args.timeout)
    check_lnd_interop(checks, eclair_id, args.timeout)
    if checks.failures:
        print(f"{checks.failures} check(s) failed", file=sys.stderr)
        return 1
    return 0


def main() -> int:
    args = parse_args()
    try:
        return run(args)
    except subprocess.CalledProcessError as error:
        output = (error.stderr or error.stdout or "").strip()
        print(f"FAIL: {' '.join(error.cmd)} failed: {output}", file=sys.stderr)
    except (KeyError, OSError, TimeoutError, ValueError, RuntimeError) as error:
        print(f"FAIL: {error!r}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
