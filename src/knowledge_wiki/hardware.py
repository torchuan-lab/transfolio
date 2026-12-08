"""Offline, standard-library hardware probing and model tier selection."""
from __future__ import annotations

import ctypes
import importlib.resources
import json
import platform
import re
import shutil
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .errors import ErrorCode, WikiError


@dataclass(frozen=True)
class HardwareProfile:
    os_name: str
    arch: str
    cpu_brand: str
    accelerator: str
    total_ram_gb: float
    gpu_name: str | None
    vram_gb: float | None
    free_disk_gb: float
    disk_path: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def load_model_presets() -> dict[str, Any]:
    return json.loads(importlib.resources.files("knowledge_wiki.data").joinpath("model_presets.json").read_text(encoding="utf-8"))


def probe_hardware(disk_path: Path | None = None) -> HardwareProfile:
    name, arch = platform.system(), platform.machine()
    cpu = ""
    ram = 0.0
    if name == "Darwin":
        for key in ("hw.memsize", "machdep.cpu.brand_string"):
            try:
                proc = subprocess.run(["sysctl", "-n", key], capture_output=True, text=True, timeout=2, check=False)
                value = proc.stdout.strip()
                if proc.returncode == 0 and value:
                    if key == "hw.memsize": ram = int(value) / 1024**3
                    else: cpu = value
            except (OSError, subprocess.TimeoutExpired, ValueError):
                pass
    elif name == "Linux":
        try:
            info = Path("/proc/meminfo").read_text(encoding="ascii")
            match = re.search(r"^MemTotal:\s+(\d+)\s+kB", info, re.M)
            if match: ram = int(match.group(1)) / 1024**2
        except OSError:
            pass
        cpu = platform.processor()
    elif name == "Windows":
        class MemoryStatus(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong), ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong), ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong), ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong), ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
        status = MemoryStatus(); status.dwLength = ctypes.sizeof(status)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)): ram = status.ullTotalPhys / 1024**3
    accelerator = "apple_silicon" if name == "Darwin" and arch.lower() in {"arm64", "aarch64"} else "cpu_only"
    gpu = None; vram = None
    try:
        proc = subprocess.run(["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=2, check=False)
        if proc.returncode == 0 and proc.stdout.strip():
            gpu, mem = [part.strip() for part in proc.stdout.splitlines()[0].split(",", 1)]
            vram = float(mem) / 1024
            accelerator = "nvidia_cuda"
    except (OSError, subprocess.TimeoutExpired, ValueError):
        pass
    path = (disk_path or Path.home()).expanduser()
    try: free = shutil.disk_usage(path).free / 1024**3
    except OSError: free = 0.0
    return HardwareProfile(name, arch, cpu, accelerator, ram, gpu, vram, free, str(path))


def recommend_tier(profile: HardwareProfile, *, presets: dict[str, Any] | None = None) -> dict[str, Any]:
    catalog = presets or load_model_presets()
    tiers = catalog["tiers"]
    order = ["flagship-64g-plus", "studio-32g-48g", "pro-24g", "baseline-16g", "compact-8g", "cloud-assist"]
    memory = profile.total_ram_gb if profile.accelerator == "apple_silicon" else (profile.vram_gb or 0.0) if profile.accelerator == "nvidia_cuda" else 0.0
    warnings = []
    selected = "cloud-assist"
    for tier in order:
        item = tiers[tier]
        requirement = item.get("min_ram_gb", 0) if profile.accelerator == "apple_silicon" else item.get("min_vram_gb", 0)
        if tier == "cloud-assist" or (profile.accelerator != "cpu_only" and memory >= requirement and profile.free_disk_gb >= item["min_free_disk_gb"]):
            selected = tier
            break
    preset = tiers[selected]
    if selected == "cloud-assist" and profile.accelerator != "cpu_only":
        memory_fit = next((tier for tier in order if tier != "cloud-assist" and memory >= (tiers[tier].get("min_ram_gb", 0) if profile.accelerator == "apple_silicon" else tiers[tier].get("min_vram_gb", 0))), None)
        if memory_fit:
            warnings.append(f"Free disk ({profile.free_disk_gb:.1f} GB) is below the {tiers[memory_fit]['min_free_disk_gb']} GB required for {memory_fit}; using cloud-assist.")
    elif selected != "cloud-assist":
        higher = order[:order.index(selected)]
        if any(memory >= (tiers[t].get("min_ram_gb", 0) if profile.accelerator == "apple_silicon" else tiers[t].get("min_vram_gb", 0)) and profile.free_disk_gb < tiers[t]["min_free_disk_gb"] for t in higher):
            warnings.append(f"Free disk ({profile.free_disk_gb:.1f} GB) limits the recommendation to {selected}.")
    min_disk = catalog.get("default_min_free_disk_gb", 15)
    return {"tier": selected, "preset": preset, "warnings": warnings, "disk_guard_triggered": profile.free_disk_gb < min_disk}


def enforce_free_disk_guard(free_disk_gb: float, *, min_free_disk_gb: float = 15.0) -> None:
    if free_disk_gb < min_free_disk_gb:
        raise WikiError(ErrorCode.RESOURCE_GUARD_BLOCKED, "Insufficient free disk space for local multimodal tasks.", repair_hints={"guard_type": "min_free_disk_gb", "current_value": round(free_disk_gb, 2), "limit_value": min_free_disk_gb, "suggested_actions": ["Free disk space or reduce ~/.omlx/cache size before running local multimodal tasks."]})
