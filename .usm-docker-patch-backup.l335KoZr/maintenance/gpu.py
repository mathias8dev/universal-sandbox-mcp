"""Owner-controlled NVIDIA CDI policy for rootless Factory workloads."""
from __future__ import annotations

import json
import re
from pathlib import Path

DEVICE = re.compile(r"nvidia\.com/gpu=(?:all|[0-9]+|GPU-[0-9a-fA-F-]+)\Z")
DEFAULT_POLICY = {"enabled": False, "device": "nvidia.com/gpu=all", "memory": "0", "cpus": "0", "pids": "0"}
QUERY_ARGS = ["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"]


def policy_from(value):
    if not isinstance(value, dict) or set(value) - set(DEFAULT_POLICY):
        raise ValueError("Invalid Factory GPU policy keys")
    policy = {**DEFAULT_POLICY, **value}
    if type(policy["enabled"]) is not bool:
        raise ValueError("GPU policy enabled must be boolean")
    if not isinstance(policy["device"], str) or not DEVICE.fullmatch(policy["device"]):
        raise ValueError("GPU policy requires an NVIDIA CDI device (all, index or GPU UUID)")
    for key, pattern in (("memory", r"[0-9]+[bkmgBKMG]?"), ("cpus", r"[0-9]+(?:\.[0-9]+)?"), ("pids", r"[0-9]+")):
        if not isinstance(policy[key], str) or not re.fullmatch(pattern, policy[key]):
            raise ValueError(f"Invalid Factory GPU {key}")
    return policy


def read_policy(path):
    path = Path(path)
    if not path.exists():
        return policy_from({})
    return policy_from(json.loads(path.read_text()))


def device_args(policy):
    policy = policy_from(policy)
    if not policy["enabled"]:
        raise RuntimeError("Shared GPU is disabled by the host operator; run mise run setup:gpu on Genesis")
    return ["--device", policy["device"], "--group-add", "keep-groups"]


def gpu_info(output):
    devices = []
    for line in output.strip().splitlines():
        name, sep, memory = line.rpartition(",")
        if not sep or not name.strip() or not memory.strip().isdigit() or int(memory) <= 0:
            raise RuntimeError("NVIDIA CDI probe did not return valid GPU information")
        devices.append({"name": name.strip(), "memory_mib": int(memory)})
    if not devices:
        raise RuntimeError("NVIDIA CDI probe found no GPU")
    return devices
