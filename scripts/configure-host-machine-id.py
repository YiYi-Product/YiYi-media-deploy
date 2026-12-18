#!/usr/bin/env python3
"""Generate standalone Compose override for read-only host /etc/machine-id mount.

Behavior (RT3-05 + backward compatibility for existing standalone hosts):
1. Existing deployments whose current lease.jwt already binds host_fingerprint
   solely to /sys/class/dmi/id/product_uuid (yiyi-host-fp/v1||<product_uuid>)
   must NOT suddenly mount /etc/machine-id, or their fingerprint would change
   to yiyi-host-fp/v1|<machine_id>|<product_uuid> and trigger LICENSE_CONFLICTED.
2. Similarly, pre-existing activated deployments (non-empty license/identity
   directory) with no lease.jwt on disk yet and no prior YIYI_HOST_MACHINE_ID_FILE
   are kept in product_uuid-only mode when /sys/class/dmi/id/product_uuid is
   present and readable.
3. Fresh installations, hosts without readable product_uuid (e.g. ARM/NAS/VPS),
   and deployments whose lease already binds a machine-id-based fingerprint
   mount the resolved host machine-id read-only at /etc/machine-id.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import uuid


def read_trimmed_lower(path: Path, min_len: int = 16) -> str:
    try:
        if not path.is_file():
            return ""
        raw = path.read_text(encoding="utf-8", errors="ignore").strip().lower()
    except OSError:
        return ""
    return raw if len(raw) >= min_len else ""


def read_lease_host_fingerprint(lease_file: Path) -> str:
    try:
        if not lease_file.is_file():
            return ""
        token = lease_file.read_text(encoding="utf-8", errors="ignore").strip()
    except OSError:
        return ""
    parts = token.split(".")
    if len(parts) != 3 or not parts[1]:
        return ""
    payload = parts[1] + ("=" * (-len(parts[1]) % 4))
    try:
        claims = json.loads(base64.urlsafe_b64decode(payload.encode("ascii")).decode("utf-8"))
    except Exception:
        return ""
    if not isinstance(claims, dict):
        return ""
    fp = claims.get("host_fingerprint")
    return fp.strip().lower() if isinstance(fp, str) else ""


def has_existing_license_identity(identity_dir: Path) -> bool:
    if not identity_dir.is_dir():
        return False
    try:
        for entry in identity_dir.iterdir():
            if entry.is_file() and entry.stat().st_size > 0:
                return True
    except OSError:
        return False
    return False


def compute_product_uuid_only_fingerprint(product_uuid: str) -> str:
    return hashlib.sha256(f"yiyi-host-fp/v1||{product_uuid}".encode("utf-8")).hexdigest()


def ensure_fallback_machine_id(fallback_file: Path, sys_net_dir: Path) -> Path:
    if fallback_file.is_file() and fallback_file.stat().st_size > 0:
        return fallback_file
    fallback_file.parent.mkdir(parents=True, exist_ok=True)
    macs: list[str] = []
    if sys_net_dir.is_dir():
        for entry in sorted(sys_net_dir.iterdir()):
            if (entry / "device").exists() and (entry / "address").is_file():
                try:
                    mac = (entry / "address").read_text(encoding="utf-8", errors="ignore").strip().lower()
                except OSError:
                    continue
                if mac and mac != "00:00:00:00:00:00":
                    macs.append(mac)
    seed = ",".join(macs) if macs else uuid.uuid4().hex
    digest = hashlib.sha256(f"yiyi-host-id|{seed}".encode("utf-8")).hexdigest()[:32]
    atomic_write(fallback_file, digest + "\n", mode=0o444)
    return fallback_file


def atomic_write(path: Path, content: str, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=path.name + ".",
            delete=False,
        ) as stream:
            temporary = Path(stream.name)
            stream.write(content)
        if mode is not None:
            os.chmod(temporary, mode)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def build_compose_override(host_id_file: Path | None) -> dict:
    if host_id_file is None:
        return {"services": {"yiyi-media": {}}}
    return {
        "services": {
            "yiyi-media": {
                "volumes": [
                    {
                        "type": "bind",
                        "source": str(host_id_file.resolve()).replace("$", "$$"),
                        "target": "/etc/machine-id",
                        "read_only": True,
                        "bind": {"create_host_path": False},
                    }
                ]
            }
        }
    }


def resolve_machine_id_file(
    configured_raw: str,
    candidates: list[Path],
    fallback_file: Path,
    sys_net_dir: Path,
) -> Path:
    configured = configured_raw.strip().strip("\"'")
    if configured:
        candidate = Path(configured)
        if candidate.is_file() and candidate.stat().st_size > 0:
            return candidate
    for candidate in candidates:
        try:
            if candidate.is_file() and candidate.stat().st_size > 0:
                return candidate
        except OSError:
            continue
    return ensure_fallback_machine_id(fallback_file, sys_net_dir)


def configure(
    compose_path: Path,
    data_dir: Path,
    configured_raw: str,
    product_uuid_path: Path,
    machine_id_candidates: list[Path],
    fallback_id_file: Path,
    sys_net_dir: Path,
) -> tuple[str, Path | None]:
    configured = configured_raw.strip().strip("\"'")
    if configured.lower() in ("none", "off", "false"):
        atomic_write(compose_path, json.dumps(build_compose_override(None), indent=2) + "\n", mode=0o600)
        return ("disabled", None)

    lease_file = data_dir / "license" / "lease" / "lease.jwt"
    identity_dir = data_dir / "license" / "identity"
    lease_fp = read_lease_host_fingerprint(lease_file)
    product_uuid = read_trimmed_lower(product_uuid_path, min_len=16)
    fp_puuid_only = compute_product_uuid_only_fingerprint(product_uuid) if product_uuid else ""

    if fp_puuid_only and lease_fp and lease_fp == fp_puuid_only:
        atomic_write(compose_path, json.dumps(build_compose_override(None), indent=2) + "\n", mode=0o600)
        return ("legacy_product_uuid_lease", None)

    if fp_puuid_only and not lease_fp and not configured and has_existing_license_identity(identity_dir):
        atomic_write(compose_path, json.dumps(build_compose_override(None), indent=2) + "\n", mode=0o600)
        return ("legacy_product_uuid_identity", None)

    host_id_file = resolve_machine_id_file(configured, machine_id_candidates, fallback_id_file, sys_net_dir)
    atomic_write(compose_path, json.dumps(build_compose_override(host_id_file), indent=2) + "\n", mode=0o600)
    return ("mount", host_id_file)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Configure standalone host /etc/machine-id override safely.")
    parser.add_argument("--compose-file", required=True)
    parser.add_argument("--data-dir", required=True)
    parser.add_argument("--configured-file", default="")
    parser.add_argument("--product-uuid-path", default="/sys/class/dmi/id/product_uuid")
    parser.add_argument("--machine-id-candidates", default="/etc/machine-id,/var/lib/dbus/machine-id")
    parser.add_argument("--fallback-id-file", default="/var/lib/yiyi-host-machine-id")
    parser.add_argument("--sys-net-dir", default="/sys/class/net")
    parser.add_argument("--result-file", default="")
    args = parser.parse_args(argv)

    candidates = [Path(item.strip()) for item in args.machine_id_candidates.split(",") if item.strip()]
    mode, host_id_file = configure(
        compose_path=Path(args.compose_file),
        data_dir=Path(args.data_dir),
        configured_raw=args.configured_file,
        product_uuid_path=Path(args.product_uuid_path),
        machine_id_candidates=candidates,
        fallback_id_file=Path(args.fallback_id_file),
        sys_net_dir=Path(args.sys_net_dir),
    )

    if args.result_file:
        atomic_write(Path(args.result_file), (str(host_id_file) if host_id_file else "") + "\n", mode=0o600)

    if mode == "legacy_product_uuid_lease":
        print("检测到存量租约已按宿主机 product_uuid 绑定主机指纹，保留兼容模式（不额外挂载 /etc/machine-id）。")
    elif mode == "legacy_product_uuid_identity":
        print("检测到存量已激活部署且宿主机存在稳定 product_uuid，保留兼容模式（不额外挂载 /etc/machine-id）。")
    elif mode == "disabled":
        print("已按配置关闭宿主机 /etc/machine-id 挂载（YIYI_HOST_MACHINE_ID_FILE=none）。")
    elif host_id_file is not None:
        print(f"已配置宿主机机器标识只读挂载：{host_id_file} → /etc/machine-id")
    return 0


if __name__ == "__main__":
    sys.exit(main())
