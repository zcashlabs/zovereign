"""Wallet-device routing, TLS, private listener scope, and removal without a live tailnet."""
import json
import os
import pty
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import test_cli_workflows as workflows

ROOT = Path(__file__).resolve().parents[1]
CADDY = os.environ.get("ZOVEREIGN_TEST_CADDY") or shutil.which("caddy")


class Connect(unittest.TestCase):
    def setUp(self):
        self.flow = workflows.Workflows()
        # Unix sockets have short pathname limits, especially on macOS runners.
        with patch.object(tempfile, "tempdir", "/tmp"):
            self.flow.setUp()
        self.addCleanup(self.flow.tearDown)
        self.root = self.flow.root
        self.env = self.flow.env
        self.tools = self.root / "tools"
        self.tools.mkdir()
        self.env["PATH"] = str(self.tools) + os.pathsep + self.env["PATH"]
        self.env.update(HOME=str(self.root), XDG_DATA_HOME=str(self.root / "data"),
                        XDG_CONFIG_HOME=str(self.root / "xdg"))
        self.status = {"BackendState": "Running", "CertDomains": ["server.example.ts.net"],
                       "Self": self.node("server", 1), "Peer": {"k": self.node("phone", 2)}}
        self.ts = self.root / "tailscale.json"
        self.ts.write_text(json.dumps(self.status))
        self.env["TS_FIXTURE"] = str(self.ts)
        self.tool("tailscale", """#!/bin/sh
if [ "$1" = status ]; then cat "$TS_FIXTURE"
elif [ -n "$FUNNEL" ]; then echo "$FUNNEL"
else echo '{}'; fi
""")
        self.proxy = self.root / "config/private-wallet"
        self.env["SSL_CERT_FILE"] = str(self.root / "cert.pem")

    @staticmethod
    def node(name, octet):
        return {"ID": "id-" + name, "DNSName": name + ".example.ts.net.",
                "TailscaleIPs": [f"100.64.1.{octet}", f"fd7a:115c:a1e0::{octet}"]}

    def tool(self, name, script):
        path = self.tools / name
        path.write_text(script)
        path.chmod(0o755)

    def server(self, mode="healthy", tls=False):
        args = ["node", ROOT / "tests/connect-fixture.mjs", mode]
        if tls:
            args.extend([self.root / "cert.pem", self.root / "key.pem"])
        proc = subprocess.Popen(args, stdout=subprocess.PIPE, text=True)
        def stop():
            proc.terminate()
            proc.wait(timeout=5)
            proc.stdout.close()
        self.addCleanup(stop)
        return int(proc.stdout.readline())

    def certificate(self):
        # openssl on supported macOS versions also understands an extensions file.
        cfg = self.root / "cert.cnf"
        cfg.write_text("[req]\nprompt=no\ndistinguished_name=dn\nx509_extensions=ext\n[dn]\nCN=localhost\n"
                       "[ext]\nsubjectAltName=DNS:localhost\nbasicConstraints=critical,CA:FALSE\n"
                       "extendedKeyUsage=serverAuth\n")
        subprocess.run(["openssl", "req", "-new", "-x509", "-newkey", "rsa:2048", "-nodes",
                        "-days", "2", "-config", cfg, "-out", self.root / "cert.pem", "-keyout",
                        self.root / "key.pem"], check=True, capture_output=True)

    def cli(self, *args, ok=True):
        result = self.flow.cli("connect", *args, ok=ok)
        return json.loads(result.stdout)

    def backend(self, port):
        state = self.flow.state()
        c = state["containers"]["original"]
        ports = {"9067/tcp": [{"HostIp": "127.0.0.1", "HostPort": str(port)}]}
        c["HostConfig"]["PortBindings"] = ports
        c["NetworkSettings"] = {"Ports": ports, "Networks": {"bridge": {"NetworkID": "fixture"}}}
        self.flow.save(state)

    def test_client_probe_requires_no_installation_and_validates_chain_and_block(self):
        self.env["ZOVEREIGN_DOCKER"] = "/no/docker"
        (self.root / "config/installation.json").write_text("unreadable")
        for mode, expected in [("healthy", True), ("wrong-chain", False), ("wrong-block", False), ("lagging", False)]:
            with self.subTest(mode=mode):
                value = self.cli("--test", f"http://127.0.0.1:{self.server(mode)}", ok=expected)
                if expected:
                    self.assertEqual(value["compact_block_height"], 79)
                    self.assertFalse(value["tls_verified"])
        self.cli("--test", "http://100.64.1.2:9067", ok=False)

    def test_private_setup_validates_container_limits_and_probe_handles_optional_headers(self):
        port = self.server("healthy")
        self.backend(port)
        self.assertIsNone(self.cli("--test", f"http://127.0.0.1:{port}")["wallet_limits"])
        state = self.flow.state()
        state["containers"]["original"]["Config"]["Env"].extend([
            "ZOVEREIGN_MAX_ACTIVE_RPCS=4",
            "ZOVEREIGN_MAX_BLOCK_SCANS=4",
        ])
        self.flow.save(state)
        result = self.cli("--device", "private", "--peer", "id-phone", "--yes", ok=False)
        self.assertIn("ZOVEREIGN_MAX_BLOCK_SCANS must be below", result["error"])
        self.assertFalse(self.proxy.exists())
        invalid = self.server("invalid-limits")
        self.assertIn("invalid wallet concurrency", self.cli("--test", f"http://127.0.0.1:{invalid}", ok=False)["error"])

    def test_tls_trust_and_hostname(self):
        self.certificate()
        port = self.server(tls=True)
        report = self.cli("--test", f"https://localhost:{port}")
        self.assertTrue(report["tls_verified"])
        self.assertIsNone(report["wallet_limits"])
        with_limits = self.server("with-limits", tls=True)
        self.assertEqual(
            self.cli("--test", f"https://localhost:{with_limits}")["wallet_limits"],
            {"max_active_rpcs": 32, "max_block_scans": 4},
        )
        self.cli("--test", f"https://127.0.0.1:{port}", ok=False)
        self.env.pop("SSL_CERT_FILE")
        self.cli("--test", f"https://localhost:{port}", ok=False)

    def test_testnet_probes_only_the_selected_network(self):
        port = self.server("wrong-chain")
        self.assertEqual(self.cli("--testnet","--test", f"http://127.0.0.1:{port}")["chain"], "test")
        self.cli("--testnet", "--test", f"http://127.0.0.1:{self.server()}", ok=False)

    def test_local_mapping_and_reject_unsafe_or_remote_backend(self):
        port = self.server()
        self.backend(port)
        self.assertEqual(self.cli("--device", "local")["endpoint"], f"http://127.0.0.1:{port}")
        original = self.flow.state()
        for key, value in [("socket", "ssh://node"), ("network_driver", "macvlan"),
                           ("network_options", {"com.docker.network.bridge.gateway_mode_ipv6": "routed"})]:
            self.flow.save({**original, key: value})
            self.cli("--device", "private", ok=False)
        for name in ("8232/tcp", "9067/tcp"):
            self.flow.save(original)
            updated = self.flow.state()
            updated["containers"]["original"]["NetworkSettings"]["Ports"][name] = [{"HostIp": "::", "HostPort": "1888"}]
            self.flow.save(updated)
            self.cli("--device", "private", ok=False)
        self.assertFalse(self.proxy.exists())

    def test_connect_reports_node_progress_before_saving(self):
        self.backend(self.server())
        self.flow.cli("stop")
        result = self.cli("--device", "local")
        self.assertFalse(result["ready"])
        self.assertIn("status --watch", result["next"])
        self.assertFalse(self.proxy.exists())

    def test_configure_separately_installed_wallet(self):
        port = self.server()
        self.backend(port)
        url = f"http://127.0.0.1:{port}"
        wallet = self.root / "wallet-directory"
        self.env["WALLET_ARGS"] = str(self.root / "wallet-args")
        self.tool("zcash-wallet-cli", """#!/bin/sh
printf '%s\\n' "$@" > "$WALLET_ARGS"
exit "${WALLET_EXIT:-0}"
""")
        result = self.cli("--device", "local", "--wallet-dir", str(wallet), "--yes")
        self.assertTrue(result["wallet_endpoint_saved"])
        self.assertEqual(Path(self.env["WALLET_ARGS"]).read_text().splitlines(),
                         ["--wallet-dir", str(wallet), "--yes", "endpoint", url])
        self.env["WALLET_EXIT"] = "1"
        self.cli("--device", "local", ok=False)

    def test_wallet_command_forwards_arguments_and_exit_status(self):
        self.env["ZOVEREIGN_DOCKER"] = "/no/docker"
        self.tool("zcash-wallet-cli", """#!/bin/sh
printf '%s\\n' "$@"
exit "${WALLET_EXIT:-0}"
""")
        result = self.flow.cli("wallet", "--wallet-dir", "path with spaces", "balance")
        self.assertEqual(result.stdout.splitlines(), ["--json", "--wallet-dir", "path with spaces", "balance"])
        self.env["WALLET_EXIT"] = "13"
        self.assertEqual(self.flow.cli("wallet", "balance", ok=False).returncode, 13)

    def test_private_selection_certificate_and_funnel_preconditions(self):
        self.backend(self.server())
        result = self.cli("--device", "private")
        self.assertEqual([p["id"] for p in result["peers"]], ["id-phone"])
        self.cli("--device", "private", "--peer", "id-other", "--yes", ok=False)
        self.env["FUNNEL"] = json.dumps({"AllowFunnel": {"server.example.ts.net:443": True}})
        self.cli("--device", "private", "--peer", "id-phone", "--yes", ok=False)
        del self.env["FUNNEL"]
        self.ts.write_text(json.dumps({"BackendState": "NeedsLogin", "Self": None}))
        self.assertIn("tailscale up", self.cli("--device", "private", "--peer", "id-phone", "--yes", ok=False)["error"])
        self.status["CertDomains"] = None
        self.ts.write_text(json.dumps(self.status))
        self.assertIn("HTTPS", self.cli("--device", "private", "--peer", "id-phone", "--yes", ok=False)["error"])
        self.assertFalse(self.proxy.exists())

    def test_interactive_phone_sign_in_and_cancel(self):
        self.backend(self.server())
        ready = self.root / "ready.json"
        ready.write_text(self.ts.read_text())
        self.env["TS_READY"] = str(ready)
        self.ts.write_text(json.dumps({"BackendState": "NeedsLogin", "Self": None}))
        self.tool("tailscale", """#!/bin/sh
case "$1" in
status) cat "$TS_FIXTURE" ;;
up) echo "Test sign-in link"; cp "$TS_READY" "$TS_FIXTURE" ;;
serve) echo '{}' ;;
esac
""")
        master, slave = pty.openpty()
        try:
            with subprocess.Popen([workflows.BINARY, "--config-dir", self.root / "config", "connect"],
                                  stdin=slave, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  text=True, env=self.env) as child:
                os.write(master, b"2\ny\n1\nn\n")
                _, prompts = child.communicate(timeout=20)
                self.assertNotEqual(child.returncode, 0, prompts)
                for message in ("Where is your wallet?", "Test sign-in link", "phone.example.ts.net", "Cancelled"):
                    self.assertIn(message, prompts)
        finally:
            os.close(master)
            os.close(slave)
        self.assertFalse(self.proxy.exists())

    def configure_fixture(self):
        # Stop after config generation, before binding any host Tailscale addresses.
        self.tool("caddy", "#!/bin/sh\nexit 1\n")
        self.backend(self.server())
        self.cli("--device", "private", "--peer", "id-phone", "--yes", ok=False)
        return (self.proxy / "Caddyfile").read_text()

    def test_testnet_private_proxy_uses_its_own_listener_and_profile(self):
        self.tool("caddy", "#!/bin/sh\nexit 1\n")
        self.backend(self.server("wrong-chain"))
        s = self.flow.state()
        c = s["containers"]["original"]
        c["Config"]["Env"].append("ZOVEREIGN_NETWORK=testnet")
        c["Name"] = "/zovereign-testnet"
        self.flow.save(s)
        self.flow.cli("--testnet", "adopt", "--yes")
        self.cli("--testnet", "--device", "private", "--peer", "id-phone", "--yes", ok=False)
        config = (self.root / "config/testnet/private-wallet/Caddyfile").read_text()
        self.assertIn("https://server.example.ts.net:18443", config)
        self.assertIn("remote_ip 100.64.1.2 fd7a:115c:a1e0::2", config)
        self.assertFalse(self.proxy.exists())
        self.assertFalse(self.cli("--testnet", "--device", "local")["wallet_endpoint_saved"])

    def test_generated_config_saved_and_removable_after_failed_start(self):
        config = self.configure_fixture()
        self.assertIn("auto_https disable_redirects", config)
        self.assertIn("bind 100.64.1.1 fd7a:115c:a1e0::1", config)
        self.assertIn("remote_ip 100.64.1.2 fd7a:115c:a1e0::2", config)
        self.assertIn("get_certificate tailscale", config)
        self.assertFalse(self.cli()["private_endpoint"]["device_verified"])
        self.env["ZOVEREIGN_DOCKER"] = "/no/docker"
        self.assertTrue(self.cli("--remove", "--yes")["removed"])
        self.assertFalse(self.cli("--remove", "--yes")["removed"])

    @unittest.skipUnless(CADDY, "requires a standard Caddy binary")
    def test_real_caddy_config_and_grpc_data_path(self):
        config = self.configure_fixture()
        caddyfile = self.proxy / "Caddyfile"
        subprocess.run([CADDY, "validate", "--adapter", "caddyfile", "--config", caddyfile],
                       check=True, capture_output=True, env=self.env)
        self.certificate()
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        # Replace the external identity only. Exercise the same access matcher and h2c proxy.
        cert = self.root / "cert.pem"
        key = self.root / "key.pem"
        cfg = config.replace("server.example.ts.net:8443", f"localhost:{port}").replace(
            "bind 100.64.1.1 fd7a:115c:a1e0::1", "bind 127.0.0.1").replace(
            "tls {\n        get_certificate tailscale\n    }", f'tls "{cert}" "{key}"')
        caddyfile.write_text(cfg.replace("remote_ip ", "remote_ip 127.0.0.1 "))
        cmd = [CADDY, "run", "--config", caddyfile, "--adapter", "caddyfile"]
        with (self.root / "log").open("w") as log:
            proc = subprocess.Popen(cmd, env=self.env, stdout=log, stderr=log)
            try:
                for _ in range(100):
                    if proc.poll() is not None:
                        self.fail("Caddy failed to start: " + (self.root / "log").read_text())
                    # Caddy creates its admin socket before starting the wallet listener.
                    try:
                        with socket.create_connection(("127.0.0.1", port), timeout=.2):
                            break
                    except OSError:
                        time.sleep(.05)
                else:
                    self.fail("Caddy did not open its wallet port")
                report = self.cli("--test", f"https://localhost:{port}")
                self.assertTrue(report["tls_verified"])
                self.assertEqual(report["compact_block_height"], 79)
                caddyfile.write_text(cfg)
                subprocess.run([CADDY, "reload", "--config", caddyfile, "--adapter", "caddyfile",
                                "--address", "unix/" + str((self.proxy / "admin.sock").resolve())],
                               check=True, capture_output=True, env=self.env)
                self.cli("--test", f"https://localhost:{port}", ok=False)
                (self.tools / "caddy").unlink()
                (self.tools / "caddy").symlink_to(CADDY)
                self.assertTrue(self.cli("--remove", "--yes")["removed"])
                self.assertEqual(proc.wait(timeout=10), 0)
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=10)


if __name__ == "__main__":
    unittest.main()
