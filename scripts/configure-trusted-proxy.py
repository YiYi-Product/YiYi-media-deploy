#!/usr/bin/env python3
"""Generate standalone Compose & internal nginx config for trusted reverse proxies."""
import argparse
import ipaddress
import json
import os
from pathlib import Path
import sys
import tempfile

MANAGED_HEADER = "# Managed by install.sh (configure-trusted-proxy.py)"

LOOPBACK_PROXIES = (
    "127.0.0.1",
    "::1",
)

# Official Cloudflare edge CIDRs (kept in sync with CloudflareNetworks.java / play-agent cloudflare.go).
CLOUDFLARE_CIDRS = (
    "173.245.48.0/20",
    "103.21.244.0/22",
    "103.22.200.0/22",
    "103.31.4.0/22",
    "141.101.64.0/18",
    "108.162.192.0/18",
    "190.93.240.0/20",
    "188.114.96.0/20",
    "197.234.240.0/22",
    "198.41.128.0/17",
    "162.158.0.0/15",
    "104.16.0.0/13",
    "104.24.0.0/14",
    "172.64.0.0/13",
    "131.0.72.0/22",
    "2400:cb00::/32",
    "2606:4700::/32",
    "2803:f800::/32",
    "2405:b500::/32",
    "2405:8100::/32",
    "2a06:98c0::/29",
    "2c0f:f248::/32",
)


def normalize_enabled(raw: str) -> bool:
    value = (raw or "").strip().strip("\"'").lower()
    if value not in ("", "false", "true"):
        raise ValueError("YIYI_TRUST_HOST_PROXY 只支持 true 或 false")
    return value != "false"


def normalize_entry(token: str, source_name: str) -> str:
    value = token.strip()
    if not value:
        raise ValueError(f"{source_name} 包含空项")
    if any(ch.isspace() or ch in ";#{}'\"$" for ch in value):
        raise ValueError(f"{source_name} 包含非法字符：{value}")
    try:
        if "/" in value:
            net = ipaddress.ip_network(value, strict=False)
            if net.prefixlen == 0:
                raise ValueError(
                    f"{source_name} 不允许包含 {value}（信任全部公网会让客户端伪造任意 IP）"
                )
            if net.prefixlen == net.max_prefixlen:
                return str(net.network_address)
            return str(net)
        addr = ipaddress.ip_address(value)
        if addr.is_unspecified:
            raise ValueError(f"{source_name} 不允许包含未指定地址：{value}")
        return str(addr)
    except ValueError as exc:
        if "不允许" in str(exc):
            raise
        raise ValueError(f"{source_name} 地址或 CIDR 格式无效：{value}") from exc


def parse_proxy_list(raw: str, source_name: str, split_whitespace: bool = False) -> list[str]:
    text = (raw or "").strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        text = text[1:-1].strip()
    if not text:
        return []
    tokens = text.replace(",", " ").split() if split_whitespace else [p.strip() for p in text.split(",")]
    result: list[str] = []
    seen: set[str] = set()
    for token in tokens:
        if not token:
            continue
        normalized = normalize_entry(token, source_name)
        if normalized not in seen:
            seen.add(normalized)
            result.append(normalized)
    return result


def build_effective_proxies(host_gateways: list[str], extra_proxies: list[str]) -> list[str]:
    """Always preserve loopback and Cloudflare CIDRs alongside explicit proxy addresses."""
    ordered: list[str] = []
    seen: set[str] = set()
    for item in (*LOOPBACK_PROXIES, *host_gateways, *extra_proxies, *CLOUDFLARE_CIDRS):
        if item not in seen:
            seen.add(item)
            ordered.append(item)
    return ordered


def render_proxy_inc(proxies: list[str]) -> str:
    real_ip_lines = "\n".join(f"set_real_ip_from   {entry};" for entry in proxies)
    return (
        f"{MANAGED_HEADER}\n"
        "# 前端 nginx 通用反代参数：放行回环、本机反代网桥/指定反代与 Cloudflare 官方网段，\n"
        "# 从 X-Forwarded-For 还原真实客户端 IP（不覆盖 yiyi-standalone.conf，不影响镜像升级）。\n"
        f"{real_ip_lines}\n"
        "real_ip_header     X-Forwarded-For;\n"
        "real_ip_recursive  on;\n"
        "\n"
        "proxy_http_version 1.1;\n"
        "proxy_set_header   Host              $http_host;\n"
        "proxy_set_header   X-Real-IP         $remote_addr;\n"
        "proxy_set_header   X-Forwarded-For   $remote_addr;\n"
        "proxy_set_header   X-Forwarded-Proto $yiyi_forwarded_proto;\n"
        "proxy_request_buffering off;\n"
        "proxy_read_timeout 600s;\n"
        "proxy_send_timeout 600s;\n"
    )


def render_real_ip_conf(proxies: list[str]) -> str:
    real_ip_lines = "\n".join(f"set_real_ip_from   {entry};" for entry in proxies)
    return (
        f"{MANAGED_HEADER}\n"
        "# http 级真实客户端 IP 还原：让容器内 nginx 访问日志同步记录真实客户端 IP。\n"
        f"{real_ip_lines}\n"
        "real_ip_header     X-Forwarded-For;\n"
        "real_ip_recursive  on;\n"
    )


def build_compose_override(
    effective_proxies: list[str] | None,
    proxy_inc: Path | None = None,
    real_ip_conf: Path | None = None,
) -> dict:
    if not effective_proxies or proxy_inc is None or real_ip_conf is None:
        return {"services": {"yiyi-media": {}}}
    csv_value = ",".join(effective_proxies)
    return {
        "services": {
            "yiyi-media": {
                "environment": {
                    "YIYI_TRUSTED_PROXY_ADDRESSES": csv_value,
                    "PLAY_AGENT_TRUSTED_PROXIES": csv_value,
                },
                "volumes": [
                    {
                        "type": "bind",
                        "source": str(proxy_inc.resolve()).replace("$", "$$"),
                        "target": "/etc/nginx/conf.d/yiyi-proxy.inc",
                        "read_only": True,
                        "bind": {"create_host_path": False},
                    },
                    {
                        "type": "bind",
                        "source": str(real_ip_conf.resolve()).replace("$", "$$"),
                        "target": "/etc/nginx/conf.d/00-real-ip.conf",
                        "read_only": True,
                        "bind": {"create_host_path": False},
                    },
                ],
            }
        }
    }


def atomic_write(path: Path, content: str, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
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


def remove_if_managed(path: Path) -> None:
    if not path.is_file():
        return
    try:
        first_line = path.read_text(encoding="utf-8").splitlines()[0]
    except (OSError, IndexError):
        return
    if first_line.strip() == MANAGED_HEADER:
        path.unlink(missing_ok=True)


def configure(
    compose_path: Path,
    config_dir: Path,
    trust_host_proxy_raw: str,
    extra_proxies_raw: str,
    host_gateways_raw: str,
    allow_pending_gateway: bool = False,
) -> list[str]:
    trust_host_proxy = normalize_enabled(trust_host_proxy_raw)
    extra_proxies = parse_proxy_list(extra_proxies_raw, "YIYI_TRUSTED_PROXY_ADDRESSES")
    host_gateways = (
        parse_proxy_list(host_gateways_raw, "Docker 网桥网关", split_whitespace=True)
        if trust_host_proxy
        else []
    )

    if trust_host_proxy and not host_gateways and not allow_pending_gateway:
        raise ValueError(
            "已启用 YIYI_TRUST_HOST_PROXY=true，但未能自动探测到 Compose 网桥网关 IP；"
            "请检查 Docker 网络，或手动将该网关地址填入 YIYI_TRUSTED_PROXY_ADDRESSES"
        )

    proxy_inc = config_dir / "yiyi-proxy.inc"
    real_ip_conf = config_dir / "00-real-ip.conf"

    if not host_gateways and not extra_proxies:
        remove_if_managed(proxy_inc)
        remove_if_managed(real_ip_conf)
        atomic_write(compose_path, json.dumps(build_compose_override(None), indent=2) + "\n")
        return []

    effective = build_effective_proxies(host_gateways, extra_proxies)
    atomic_write(proxy_inc, render_proxy_inc(effective), mode=0o644)
    atomic_write(real_ip_conf, render_real_ip_conf(effective), mode=0o644)
    atomic_write(
        compose_path,
        json.dumps(build_compose_override(effective, proxy_inc, real_ip_conf), ensure_ascii=False, indent=2) + "\n",
    )
    return effective


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Configure standalone trusted reverse proxy override.")
    parser.add_argument("--compose-file", required=True)
    parser.add_argument("--config-dir", required=True)
    parser.add_argument("--trust-host-proxy", default="")
    parser.add_argument("--extra-proxies", default="")
    parser.add_argument("--host-gateways", default="")
    parser.add_argument("--allow-pending-gateway", action="store_true")
    args = parser.parse_args(argv)

    try:
        effective = configure(
            compose_path=Path(args.compose_file),
            config_dir=Path(args.config_dir),
            trust_host_proxy_raw=args.trust_host_proxy,
            extra_proxies_raw=args.extra_proxies,
            host_gateways_raw=args.host_gateways,
            allow_pending_gateway=args.allow_pending_gateway,
        )
    except (ValueError, OSError) as error:
        print(f"可信代理配置错误：{error}", file=sys.stderr)
        return 1

    if effective:
        custom = [
            item
            for item in effective
            if item not in LOOPBACK_PROXIES and item not in CLOUDFLARE_CIDRS
        ]
        summary = ", ".join(custom) if custom else "回环与 Cloudflare 默认网段"
        print(f"已配置单机版可信代理透传（额外放行：{summary}；已自动保留回环与 Cloudflare 网段并同步内置 Nginx）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
