import importlib.util
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/configure-trusted-proxy.py"
spec = importlib.util.spec_from_file_location("configure_trusted_proxy", SCRIPT)
trusted_proxy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(trusted_proxy)


class TrustedProxyTest(unittest.TestCase):
    def test_explicit_false_writes_empty_override_and_cleans_managed_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            compose_out = root / "compose.trusted-proxy.yaml"
            config_dir = root / "config"
            config_dir.mkdir()
            managed = config_dir / "yiyi-proxy.inc"
            managed.write_text(trusted_proxy.MANAGED_HEADER + "\nold\n", encoding="utf-8")
            unmanaged = config_dir / "00-real-ip.conf"
            unmanaged.write_text("# user custom file\n", encoding="utf-8")

            result = trusted_proxy.configure(compose_out, config_dir, "false", "", "172.30.0.1")
            self.assertEqual([], result)
            self.assertEqual({"services": {"yiyi-media": {}}}, json.loads(compose_out.read_text()))
            self.assertFalse(managed.exists(), "managed nginx snippet should be cleaned up when disabled")
            self.assertTrue(unmanaged.exists(), "user-managed file must never be deleted")

    def test_unset_or_true_defaults_to_enabled_and_injects_gateway_and_nginx(self):
        for raw_flag in ("", "true", '"TRUE"'):
            with self.subTest(raw_flag=raw_flag), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                compose_out = root / "compose.trusted-proxy.yaml"
                config_dir = root / "config"

                effective = trusted_proxy.configure(compose_out, config_dir, raw_flag, "", "172.30.0.1")
                self.assertIn("127.0.0.1", effective)
                self.assertIn("::1", effective)
                self.assertIn("172.30.0.1", effective)
                self.assertIn("173.245.48.0/20", effective)
                self.assertIn("2a06:98c0::/29", effective)

                doc = json.loads(compose_out.read_text())
                service = doc["services"]["yiyi-media"]
                expected_csv = ",".join(effective)
                self.assertEqual(expected_csv, service["environment"]["YIYI_TRUSTED_PROXY_ADDRESSES"])
                self.assertEqual(expected_csv, service["environment"]["PLAY_AGENT_TRUSTED_PROXIES"])

                targets = [v["target"] for v in service["volumes"]]
                self.assertEqual(
                    ["/etc/nginx/conf.d/yiyi-proxy.inc", "/etc/nginx/conf.d/00-real-ip.conf"],
                    targets,
                )
                self.assertTrue(all(v["read_only"] for v in service["volumes"]))

                proxy_inc = config_dir / "yiyi-proxy.inc"
                real_ip_conf = config_dir / "00-real-ip.conf"
                self.assertEqual(0o644, stat.S_IMODE(proxy_inc.stat().st_mode))
                self.assertEqual(0o644, stat.S_IMODE(real_ip_conf.stat().st_mode))
                proxy_text = proxy_inc.read_text(encoding="utf-8")
                self.assertIn("set_real_ip_from   127.0.0.1;", proxy_text)
                self.assertIn("set_real_ip_from   172.30.0.1;", proxy_text)
                self.assertIn("set_real_ip_from   173.245.48.0/20;", proxy_text)
                self.assertIn("proxy_set_header   Host              $http_host;", proxy_text)
                self.assertNotIn("proxy_set_header   Host              $host;", proxy_text)
                self.assertIn("proxy_set_header   X-Forwarded-For   $remote_addr;", proxy_text)
                self.assertIn("proxy_set_header   X-Forwarded-Proto $yiyi_forwarded_proto;", proxy_text)

    def test_extra_proxies_auto_preserve_loopback_and_cloudflare_and_normalize(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            compose_out = root / "compose.trusted-proxy.yaml"
            config_dir = root / "config"

            effective = trusted_proxy.configure(
                compose_out, config_dir, "false", "203.0.113.10/32, 10.20.0.5, 203.0.113.10", ""
            )
            self.assertEqual("127.0.0.1", effective[0])
            self.assertEqual("::1", effective[1])
            self.assertIn("203.0.113.10", effective)
            self.assertIn("10.20.0.5", effective)
            self.assertEqual(1, effective.count("203.0.113.10"))
            self.assertIn("162.158.0.0/15", effective)

    def test_pending_gateway_allowed_only_when_explicitly_requested(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            compose_out = root / "compose.trusted-proxy.yaml"
            config_dir = root / "config"

            pending = trusted_proxy.configure(
                compose_out, config_dir, "true", "", "", allow_pending_gateway=True
            )
            self.assertEqual([], pending)
            self.assertEqual({"services": {"yiyi-media": {}}}, json.loads(compose_out.read_text()))

            with self.assertRaisesRegex(ValueError, "未能自动探测"):
                trusted_proxy.configure(
                    compose_out, config_dir, "true", "", "", allow_pending_gateway=False
                )

    def test_rejects_wildcards_invalid_values_and_nginx_injection(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            compose_out = root / "compose.trusted-proxy.yaml"
            config_dir = root / "config"

            with self.assertRaisesRegex(ValueError, "只支持 true 或 false"):
                trusted_proxy.configure(compose_out, config_dir, "yes", "", "")

            for bad in (
                "0.0.0.0/0",
                "::/0",
                "0.0.0.0",
                "not-an-ip",
                "10.0.0.1; proxy_pass http://evil;",
                "10.0.0.1:8080",
            ):
                with self.subTest(bad=bad):
                    with self.assertRaises(ValueError):
                        trusted_proxy.configure(compose_out, config_dir, "false", bad, "")

    def test_base_compose_wires_both_trusted_proxy_env_vars_only_to_app(self):
        command = ["docker-compose"] if shutil.which("docker-compose") else ["docker", "compose"]
        if subprocess.run(command + ["version"], capture_output=True).returncode != 0:
            self.skipTest("Docker Compose CLI unavailable")
        result = subprocess.run(
            command
            + [
                "--env-file",
                str(ROOT / ".env.example"),
                "-f",
                str(ROOT / "compose.yaml"),
                "config",
                "--no-interpolate",
                "--format",
                "json",
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(0, result.returncode, result.stderr)
        services = json.loads(result.stdout)["services"]
        for name, service in services.items():
            env = service.get("environment", {})
            if name == "yiyi-media":
                self.assertEqual("${YIYI_TRUSTED_PROXY_ADDRESSES:-}", env.get("YIYI_TRUSTED_PROXY_ADDRESSES"))
                self.assertEqual("${YIYI_TRUSTED_PROXY_ADDRESSES:-}", env.get("PLAY_AGENT_TRUSTED_PROXIES"))
            else:
                self.assertNotIn("YIYI_TRUSTED_PROXY_ADDRESSES", env)
                self.assertNotIn("PLAY_AGENT_TRUSTED_PROXIES", env)

    def test_real_compose_merge_with_generated_override(self):
        command = ["docker-compose"] if shutil.which("docker-compose") else ["docker", "compose"]
        if subprocess.run(command + ["version"], capture_output=True).returncode != 0:
            self.skipTest("Docker Compose CLI unavailable")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            override = root / "compose.trusted-proxy.yaml"
            config_dir = root / "config"
            subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT),
                    "--compose-file",
                    str(override),
                    "--config-dir",
                    str(config_dir),
                    "--trust-host-proxy",
                    "true",
                    "--host-gateways",
                    "172.30.0.1",
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            env = {
                **os.environ,
                **{
                    key: "test-fixture"
                    for key in (
                        "YIYI_DB_PASSWORD",
                        "YIYI_SERVICE_TOKEN",
                        "YIYI_NODE_TOKEN",
                        "YIYI_CREDENTIAL_MASTER_KEY",
                        "YIYI_LICENSE_SERVER_URL",
                    )
                },
            }
            result = subprocess.run(
                command
                + [
                    "--env-file",
                    "/dev/null",
                    "-f",
                    str(ROOT / "compose.yaml"),
                    "-f",
                    str(override),
                    "config",
                    "--format",
                    "json",
                ],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            resolved = json.loads(result.stdout)
            self.assertEqual({"yiyi-media", "postgres", "redis"}, set(resolved["services"]))
            app = resolved["services"]["yiyi-media"]
            self.assertIn("172.30.0.1", app["environment"]["YIYI_TRUSTED_PROXY_ADDRESSES"])
            self.assertIn("127.0.0.1", app["environment"]["YIYI_TRUSTED_PROXY_ADDRESSES"])
            self.assertEqual(
                app["environment"]["YIYI_TRUSTED_PROXY_ADDRESSES"],
                app["environment"]["PLAY_AGENT_TRUSTED_PROXIES"],
            )
            mount_targets = {v["target"] for v in app["volumes"]}
            self.assertIn("/etc/nginx/conf.d/yiyi-proxy.inc", mount_targets)
            self.assertIn("/etc/nginx/conf.d/00-real-ip.conf", mount_targets)
            self.assertNotIn("/etc/nginx/conf.d/yiyi-standalone.conf", mount_targets)

    def test_install_script_wires_trusted_proxy_in_preflight_and_after_postgres(self):
        script = (ROOT / "install.sh").read_text(encoding="utf-8")
        env_example = (ROOT / ".env.example").read_text(encoding="utf-8")
        self.assertIn("\nYIYI_TRUST_HOST_PROXY=true\n", env_example)
        self.assertIn('TRUSTED_PROXY_COMPOSE_FILE="$DEPLOY_DIR/compose.trusted-proxy.yaml"', script)
        self.assertIn('configure_trusted_proxy --allow-pending-gateway', script)
        self.assertIn('-f "$TRUSTED_PROXY_COMPOSE_FILE"', script)
        self.assertIn('compose.yaml:compose.local-disks.yaml:compose.fuse.yaml:compose.trusted-proxy.yaml', script)
        self.assertIn('!= "false"', script)
        idx_pg = script.index("compose up -d postgres redis --wait --wait-timeout 300")
        idx_refresh = script.index("\n  configure_trusted_proxy\n")
        idx_app = script.index("compose up -d --no-deps --force-recreate --wait --wait-timeout 900 yiyi-media")
        self.assertLess(idx_pg, idx_refresh)
        self.assertLess(idx_refresh, idx_app)


if __name__ == "__main__":
    unittest.main()
