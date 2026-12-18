import base64
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "configure-host-machine-id.py"


def make_fake_jwt(claims: dict) -> str:
    header = base64.urlsafe_b64encode(json.dumps({"alg": "EdDSA", "kid": "k1"}).encode()).decode().rstrip("=")
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"{header}.{payload}.sig"


class HostMachineIdTest(unittest.TestCase):
    def run_script(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            capture_output=True,
            text=True,
            check=False,
        )

    def test_legacy_product_uuid_lease_skips_machine_id_mount_even_if_configured(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            lease_path = data_dir / "license" / "lease" / "lease.jwt"
            lease_path.parent.mkdir(parents=True)
            product_uuid = "11112222-3333-4444-5555-666677778888"
            puuid_file = root / "product_uuid"
            puuid_file.write_text(product_uuid + "\n", encoding="utf-8")
            machine_id_file = root / "machine-id"
            machine_id_file.write_text("a" * 32 + "\n", encoding="utf-8")
            expected_fp = hashlib.sha256(f"yiyi-host-fp/v1||{product_uuid}".encode()).hexdigest()
            lease_path.write_text(make_fake_jwt({"host_fingerprint": expected_fp}), encoding="utf-8")

            compose_out = root / "compose.host-id.yaml"
            result_out = root / "result.txt"
            res = self.run_script(
                "--compose-file", str(compose_out),
                "--data-dir", str(data_dir),
                "--configured-file", str(machine_id_file),
                "--product-uuid-path", str(puuid_file),
                "--machine-id-candidates", str(machine_id_file),
                "--fallback-id-file", str(root / "fallback-id"),
                "--result-file", str(result_out),
            )
            self.assertEqual(0, res.returncode, res.stderr)
            self.assertEqual({"services": {"yiyi-media": {}}}, json.loads(compose_out.read_text()))
            self.assertEqual("", result_out.read_text().strip())

    def test_legacy_identity_without_lease_and_with_product_uuid_skips_mount(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            identity_file = data_dir / "license" / "identity" / "identity.json"
            identity_file.parent.mkdir(parents=True)
            identity_file.write_text('{"deploymentId":"dep-1"}', encoding="utf-8")
            puuid_file = root / "product_uuid"
            puuid_file.write_text("11112222-3333-4444-5555-666677778888\n", encoding="utf-8")
            machine_id_file = root / "machine-id"
            machine_id_file.write_text("b" * 32 + "\n", encoding="utf-8")

            compose_out = root / "compose.host-id.yaml"
            res = self.run_script(
                "--compose-file", str(compose_out),
                "--data-dir", str(data_dir),
                "--configured-file", "",
                "--product-uuid-path", str(puuid_file),
                "--machine-id-candidates", str(machine_id_file),
                "--fallback-id-file", str(root / "fallback-id"),
            )
            self.assertEqual(0, res.returncode, res.stderr)
            self.assertEqual({"services": {"yiyi-media": {}}}, json.loads(compose_out.read_text()))

    def test_fresh_install_mounts_host_machine_id_read_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            puuid_file = root / "product_uuid"
            puuid_file.write_text("11112222-3333-4444-5555-666677778888\n", encoding="utf-8")
            machine_id_file = root / "machine-id"
            machine_id_file.write_text("c" * 32 + "\n", encoding="utf-8")

            compose_out = root / "compose.host-id.yaml"
            result_out = root / "result.txt"
            res = self.run_script(
                "--compose-file", str(compose_out),
                "--data-dir", str(data_dir),
                "--configured-file", "",
                "--product-uuid-path", str(puuid_file),
                "--machine-id-candidates", str(machine_id_file),
                "--fallback-id-file", str(root / "fallback-id"),
                "--result-file", str(result_out),
            )
            self.assertEqual(0, res.returncode, res.stderr)
            data = json.loads(compose_out.read_text())
            volumes = data["services"]["yiyi-media"]["volumes"]
            self.assertEqual(1, len(volumes))
            self.assertEqual(str(machine_id_file.resolve()), volumes[0]["source"])
            self.assertEqual("/etc/machine-id", volumes[0]["target"])
            self.assertTrue(volumes[0]["read_only"])
            self.assertEqual(str(machine_id_file), result_out.read_text().strip())

    def test_nas_without_product_uuid_or_machine_id_generates_stable_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            sys_net = root / "sys_net"
            (sys_net / "eth0" / "device").mkdir(parents=True)
            (sys_net / "eth0" / "address").write_text("aa:bb:cc:dd:ee:ff\n", encoding="utf-8")
            fallback = root / "var_lib" / "yiyi-host-machine-id"
            compose_out = root / "compose.host-id.yaml"

            res = self.run_script(
                "--compose-file", str(compose_out),
                "--data-dir", str(data_dir),
                "--configured-file", "",
                "--product-uuid-path", str(root / "missing-uuid"),
                "--machine-id-candidates", str(root / "missing-mid"),
                "--fallback-id-file", str(fallback),
                "--sys-net-dir", str(sys_net),
            )
            self.assertEqual(0, res.returncode, res.stderr)
            self.assertTrue(fallback.is_file())
            first_value = fallback.read_text().strip()
            self.assertEqual(32, len(first_value))
            volumes = json.loads(compose_out.read_text())["services"]["yiyi-media"]["volumes"]
            self.assertEqual(str(fallback.resolve()), volumes[0]["source"])

            # Re-running keeps the exact same fallback file content
            res2 = self.run_script(
                "--compose-file", str(compose_out),
                "--data-dir", str(data_dir),
                "--configured-file", "",
                "--product-uuid-path", str(root / "missing-uuid"),
                "--machine-id-candidates", str(root / "missing-mid"),
                "--fallback-id-file", str(fallback),
                "--sys-net-dir", str(sys_net),
            )
            self.assertEqual(0, res2.returncode, res2.stderr)
            self.assertEqual(first_value, fallback.read_text().strip())

    def test_existing_machine_id_bound_lease_keeps_mount(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            lease_path = data_dir / "license" / "lease" / "lease.jwt"
            lease_path.parent.mkdir(parents=True)
            product_uuid = "11112222-3333-4444-5555-666677778888"
            machine_id = "d" * 32
            puuid_file = root / "product_uuid"
            puuid_file.write_text(product_uuid + "\n", encoding="utf-8")
            machine_id_file = root / "machine-id"
            machine_id_file.write_text(machine_id + "\n", encoding="utf-8")
            both_fp = hashlib.sha256(f"yiyi-host-fp/v1|{machine_id}|{product_uuid}".encode()).hexdigest()
            lease_path.write_text(make_fake_jwt({"host_fingerprint": both_fp}), encoding="utf-8")

            compose_out = root / "compose.host-id.yaml"
            res = self.run_script(
                "--compose-file", str(compose_out),
                "--data-dir", str(data_dir),
                "--configured-file", str(machine_id_file),
                "--product-uuid-path", str(puuid_file),
                "--machine-id-candidates", str(machine_id_file),
                "--fallback-id-file", str(root / "fallback-id"),
            )
            self.assertEqual(0, res.returncode, res.stderr)
            volumes = json.loads(compose_out.read_text())["services"]["yiyi-media"]["volumes"]
            self.assertEqual(str(machine_id_file.resolve()), volumes[0]["source"])

    def test_base_compose_does_not_force_machine_id_mount_and_install_wires_override(self) -> None:
        base_compose = (ROOT / "compose.yaml").read_text(encoding="utf-8")
        self.assertNotIn(":/etc/machine-id:ro", base_compose)
        install_sh = (ROOT / "install.sh").read_text(encoding="utf-8")
        self.assertIn('HOST_ID_COMPOSE_FILE="$DEPLOY_DIR/compose.host-id.yaml"', install_sh)
        self.assertIn('-f "$HOST_ID_COMPOSE_FILE"', install_sh)
        self.assertIn('compose.yaml:compose.local-disks.yaml:compose.fuse.yaml:compose.trusted-proxy.yaml:compose.host-id.yaml', install_sh)
        self.assertIn("scripts/configure-host-machine-id.py", install_sh)

    def test_real_compose_merge_with_generated_host_id_override(self) -> None:
        command = ["docker-compose"] if shutil.which("docker-compose") else ["docker", "compose"]
        if subprocess.run(command + ["version"], capture_output=True).returncode != 0:
            self.skipTest("Docker Compose CLI unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mid = root / "machine-id"
            mid.write_text("e" * 32 + "\n", encoding="utf-8")
            override = root / "compose.host-id.yaml"
            res = self.run_script(
                "--compose-file", str(override),
                "--data-dir", str(root / "data"),
                "--configured-file", "",
                "--product-uuid-path", str(root / "no-uuid"),
                "--machine-id-candidates", str(mid),
                "--fallback-id-file", str(root / "fallback"),
            )
            self.assertEqual(0, res.returncode, res.stderr)
            env = {
                **os.environ,
                "YIYI_DB_PASSWORD": "test-password",
                "YIYI_SERVICE_TOKEN": "test-service-token",
                "YIYI_NODE_TOKEN": "test-node-token",
                "YIYI_CREDENTIAL_MASTER_KEY": base64.b64encode(bytes(32)).decode(),
                "YIYI_LICENSE_SERVER_URL": "https://license.example.test",
            }
            merged = subprocess.run(
                command + [
                    "--env-file", "/dev/null",
                    "-f", str(ROOT / "compose.yaml"),
                    "-f", str(override),
                    "config", "--format", "json",
                ],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            resolved = json.loads(merged.stdout)
            targets = {v["target"] for v in resolved["services"]["yiyi-media"]["volumes"]}
            self.assertIn("/etc/machine-id", targets)


if __name__ == "__main__":
    unittest.main()
