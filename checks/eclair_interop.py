#!/usr/bin/env python3
"""Check Eclair's XBT peer-init compatibility with CLN and LND on regtest."""

from __future__ import annotations

import argparse
import json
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
CLN_SOURCE_COMMIT = "b874dfb349fb43b26955cc3ce4388695df03139b"
LND_SOURCE_COMMIT = "f777b3b2a9bbbc2b2e35dad5fe898ec621c6fa9c"
PEERS = (("CLN", "cln"), ("LND", "lnd"))


def run_command(command: list[str]) -> str:
    result = subprocess.run(command, check=True, capture_output=True, text=True)
    return result.stdout.strip()


def xbt(*args: str) -> str:
    return run_command([str(XBT), *args])


def json_output(*args: str) -> Any:  # noqa: ANN401
    return json.loads(xbt(*args))


def cln(*args: str) -> Any:  # noqa: ANN401
    # -N none drops progress notifications some CLN commands print before their JSON reply.
    return json_output("cln", "-N", "none", *args)


def lnd(*args: str) -> Any:  # noqa: ANN401
    return json_output("lnd", *args)


def eclair(*args: str) -> Any:  # noqa: ANN401
    return json_output("eclair", *args)


def knots(*args: str) -> Any:  # noqa: ANN401
    return json_output("cli", *args)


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


def peer_identity(name: str) -> str:
    if name == "CLN":
        return str(cln("getinfo")["id"])
    return str(lnd("getinfo")["identity_pubkey"])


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
                "source_commit": CLN_SOURCE_COMMIT,
                "version": cln_info.get("version"),
                "node_id": cln_info.get("id"),
                "image": container_image("cln"),
            },
            "lnd": {
                "source_commit": LND_SOURCE_COMMIT,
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


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--eclair-source-commit", required=True, help="git commit used to build the Eclair image"
    )
    parser.add_argument("--eclair-source-state", choices=("clean", "dirty"), required=True)
    parser.add_argument(
        "--timeout", type=float, default=60, help="seconds to wait for peer init (default: %(default)s)"
    )
    return parser.parse_args()


def run(args: argparse.Namespace) -> int:
    eclair_info = eclair("getinfo")
    metadata = collect_metadata(args, eclair_info)
    print("run metadata:")
    print(json.dumps(metadata, indent=2, sort_keys=True))

    checks = Checks()
    check_eclair_features(checks, eclair_info)
    eclair_id = str(eclair_info["nodeId"])
    for name, service in PEERS:
        connect_and_check_peer(checks, name, service, eclair_id, args.timeout)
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
