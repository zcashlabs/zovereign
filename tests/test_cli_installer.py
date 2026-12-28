"""Exercise the shipped installer in an isolated home with local release assets."""

import hashlib
import os
import platform
import re
import shutil
import subprocess
import sys
import time
import unittest
from pathlib import Path

from cli_test_support import PLATFORMS, ReleaseFixture


INSTALLER = Path(__file__).resolve().parents[1] / "scripts/install-cli.sh"


def pinned_verifier_hash(platform_name):
    text = INSTALLER.read_text()
    match = re.search(rf"platform={re.escape(platform_name)}; verifier_hash=([0-9a-f]{{64}})", text)
    assert match is not None, f"missing verifier_hash for {platform_name}"
    return match.group(1)


class Installer(ReleaseFixture):
    def install(self, *args, success=True):
        result = subprocess.run(["/bin/sh", str(INSTALLER), *args], env=self.env,
                                capture_output=True, text=True)
        self.assertEqual(result.returncode == 0, success, result.stdout + result.stderr)
        return result

    def test_platforms_and_rosetta(self):
        for (os_name, arch), platform in PLATFORMS.items():
            with self.subTest(os=os_name, arch=arch):
                self.env.update(OS_NAME=os_name, ARCH=arch)
                self.install()
                self.assertEqual(subprocess.check_output([self.bin], text=True).strip(), platform)
        self.env.update(OS_NAME="Darwin", ARCH="x86_64", TRANSLATED="1")
        self.install(self.tag)
        self.assertEqual(subprocess.check_output([self.bin], text=True).strip(), "darwin-arm64")

    def test_fresh_shell_and_reinstall(self):
        profile = self.home / ".bash_profile"
        profile.write_text("# existing login configuration\n")
        self.install()
        content = profile.read_text()
        self.install(self.tag)
        self.assertEqual(profile.read_text(), content)
        self.assertIn("# existing login configuration", content)
        for startup in (self.profile, profile):
            result = subprocess.check_output(
                ["/bin/bash", "--noprofile", "--norc", "-c", '. "$1"; command -v zovereign',
                 "bash", str(startup)], env=self.env, text=True)
            self.assertEqual(result.strip(), str(self.bin))

    @unittest.skipUnless(os.environ.get("ZOVEREIGN_TEST_BINARY"), "requires a native CLI build")
    def test_install_working_tree_binary(self):
        binary = Path(os.environ["ZOVEREIGN_TEST_BINARY"]).resolve(strict=True)
        version = subprocess.check_output([binary, "--version"], text=True).strip()
        self.assertRegex(version, r"^zovereign [0-9]+\.[0-9]+\.[0-9]+$")
        tag = "v" + version.split()[1]
        system, machine = platform.system(), platform.machine()
        if system == "Linux" and machine == "arm64":
            machine = "aarch64"
        self.env.update(OS_NAME=system, ARCH=machine, TAG=tag)
        asset = self.assets / f"zovereign-{tag}-{PLATFORMS[(system, machine)]}"
        shutil.copyfile(binary, asset)
        self.manifest.write_text(f"{hashlib.sha256(asset.read_bytes()).hexdigest()}  {asset.name}\n")
        self.sign_fixture()
        self.install()
        output = subprocess.check_output(
            ["/bin/bash", "--noprofile", "--norc", "-ec",
             '. "$HOME/.bashrc"; command -v zovereign; zovereign --version; zovereign --help >/dev/null'],
            env=self.env, text=True)
        self.assertEqual(output.splitlines(), [str(self.bin), version])

    def test_failure_preserves_previous_installation(self):
        self.install()
        self.bin.write_text("#!/bin/sh\necho previous\n")
        original_profile = self.profile.read_text()
        candidate = self.assets / f"zovereign-{self.tag}-linux-amd64"
        for file, data in ((self.bundle, b"invalid signature"), (self.manifest, b"forged"),
                           (candidate, b"corrupt"), (candidate, None)):
            with self.subTest(file=file.name, data=data):
                old = file.read_bytes()
                if data is None:
                    file.unlink()
                else:
                    file.write_bytes(data)
                self.install(success=False)
                self.assertEqual(subprocess.check_output([self.bin], text=True).strip(), "previous")
                self.assertEqual(self.profile.read_text(), original_profile)
                self.assertEqual(list(self.bin.parent.iterdir()), [self.bin])
                file.write_bytes(old)

    @unittest.skipUnless(shutil.which("zsh"), "requires Zsh")
    def test_new_zsh_session_finds_installed_binary(self):
        self.tool("zovereign", "#!/bin/sh\necho old\n")
        self.env.update(SHELL=shutil.which("zsh"), ZDOTDIR=str(self.home / "zsh config"))
        self.env["PATH"] += os.pathsep + str(self.bin.parent)
        self.install()
        self.install(self.tag)
        output = subprocess.check_output(
            [self.env["SHELL"], "-d", "-i", "-c", "command -v zovereign"],
            env=self.env, text=True)
        self.assertEqual(output.strip(), str(self.bin))

    def test_invalid_platform_tag_checksum_or_verifier(self):
        self.env["ARCH"] = "i686"
        self.install(success=False)
        self.env["ARCH"] = "x86_64"
        self.install("../../bad", success=False)
        original = self.manifest.read_text()
        for manifest in ("", original + original):
            self.manifest.write_text(manifest)
            self.sign_fixture()
            self.install(success=False)
        self.manifest.write_text(original)
        self.sign_fixture()
        (self.tools / "cosign").unlink()
        (self.assets / "cosign-linux-amd64").write_bytes(b"bogus verifier")
        self.assertIn("SHA-256 mismatch", self.install(success=False).stderr)
        self.assertFalse(self.bin.exists())
        self.assertFalse(self.profile.exists())

    def setup_downloaded_verifier(self):
        """Remove cosign from PATH and serve the fake verifier as a downloadable asset."""
        verifier_src = self.tools / "cosign"
        verifier_bytes = verifier_src.read_bytes()
        verifier_src.unlink()
        asset = self.assets / "cosign-linux-amd64"
        asset.write_bytes(verifier_bytes)
        asset.chmod(0o644)
        expected_copy = self.root / "expected-cosign"
        expected_copy.write_bytes(verifier_bytes)
        verifier_hash = pinned_verifier_hash("linux-amd64")
        digest_shim = f"#!{sys.executable}\n" + f"""
import hashlib, sys
from pathlib import Path
data = sys.stdin.buffer.read()
if data == Path({str(expected_copy)!r}).read_bytes():
    print({verifier_hash!r} + "  -")
else:
    print(hashlib.sha256(data).hexdigest() + "  -")
"""
        for name in ("sha256sum", "shasum"):
            path = self.tools / name
            if path.exists() or path.is_symlink():
                path.unlink()
            self.tool(name, digest_shim)

    def assert_pid_dead(self, pid):
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def test_parallel_verifier_and_asset_download_overlaps(self):
        self.setup_downloaded_verifier()
        barrier = self.root / "barrier"
        barrier.mkdir()
        log_path = self.root / "curl.log"
        asset_name = f"zovereign-{self.tag}-linux-amd64"
        self.tool("curl", f"#!{sys.executable}\n" + f"""
import os, shutil, sys, time
from pathlib import Path
args = sys.argv[1:]
repo, tag, url = os.environ['REPO'], os.environ['TAG'], args[-1]
if url == repo + '/releases/latest':
    print(repo + '/releases/tag/' + tag, end='')
    sys.exit(0)
base, name = url.rsplit('/', 1)
assert base in (repo + '/releases/download/' + tag,
                'https://github.com/sigstore/cosign/releases/download/v3.1.4')
with Path({str(log_path)!r}).open('a') as log:
    log.write(name + '\\n')
peers = {{
    'cosign-linux-amd64': {asset_name!r},
    {asset_name!r}: 'cosign-linux-amd64',
}}
if name in peers:
    bdir = Path({str(barrier)!r})
    (bdir / (name + '.started')).write_text(str(os.getpid()))
    peer_marker = bdir / (peers[name] + '.started')
    deadline = time.monotonic() + 5.0
    while not peer_marker.exists():
        if time.monotonic() > deadline:
            print(f'parallel download did not overlap for {{name}}', file=sys.stderr)
            sys.exit(1)
        time.sleep(0.01)
    (bdir / (name + '.overlapped')).write_text('1')
src = Path(os.environ['ASSETS'], name)
if not src.is_file():
    sys.exit(22)
shutil.copyfile(src, args[args.index('--output') + 1])
""")
        self.install(self.tag)
        self.assertEqual(subprocess.check_output([self.bin], text=True).strip(), "linux-amd64")
        self.assertTrue((barrier / "cosign-linux-amd64.overlapped").exists())
        self.assertTrue((barrier / f"{asset_name}.overlapped").exists())
        requests = log_path.read_text().splitlines()
        self.assertEqual(requests[:2], ["SHA256SUMS", "SHA256SUMS.sigstore.json"])
        self.assertEqual(set(requests[2:]), {"cosign-linux-amd64", asset_name})
        self.assertEqual(list(self.root.glob("zovereign.*")), [])

        # Also verify ZOVEREIGN_INSTALL_DIR (self-update) mode works identically.
        for item in barrier.iterdir():
            item.unlink()
        log_path.unlink()
        self.profile.unlink()
        custom_dir = self.root / "self-update-dir"
        self.env["ZOVEREIGN_INSTALL_DIR"] = str(custom_dir)
        self.install(self.tag)
        self.assertEqual(
            subprocess.check_output([custom_dir / "zovereign"], text=True).strip(),
            "linux-amd64",
        )
        self.assertTrue((barrier / "cosign-linux-amd64.overlapped").exists())
        self.assertTrue((barrier / f"{asset_name}.overlapped").exists())
        self.assertFalse(self.profile.exists())
        self.assertEqual(list(self.root.glob("zovereign.*")), [])

    def test_parallel_download_failures_preserve_previous_and_stop_background_jobs(self):
        self.install(self.tag)
        self.bin.write_text("#!/bin/sh\necho previous\n")
        original_profile = self.profile.read_text()
        self.setup_downloaded_verifier()

        asset_name = f"zovereign-{self.tag}-linux-amd64"
        asset_path = self.assets / asset_name
        verifier_path = self.assets / "cosign-linux-amd64"
        pid_file = self.root / "asset-curl.pid"

        # Stall the concurrent asset download while verifier/bundle/manifest fail early.
        self.tool("curl", f"#!{sys.executable}\n" + f"""
import os, shutil, sys, time
from pathlib import Path
args = sys.argv[1:]
repo, tag, url = os.environ['REPO'], os.environ['TAG'], args[-1]
base, name = url.rsplit('/', 1)
assert base in (repo + '/releases/download/' + tag,
                'https://github.com/sigstore/cosign/releases/download/v3.1.4')
pid_path = Path({str(pid_file)!r})
if name == {asset_name!r}:
    tmp = pid_path.with_suffix('.tmp')
    tmp.write_text(str(os.getpid()))
    os.replace(tmp, pid_path)
    time.sleep(30)
    sys.exit(0)
if name == 'cosign-linux-amd64':
    deadline = time.monotonic() + 2.0
    while not pid_path.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
src = Path(os.environ['ASSETS'], name)
if not src.is_file():
    sys.exit(22)
shutil.copyfile(src, args[args.index('--output') + 1])
""")

        original_manifest = self.manifest.read_text()
        early_failures = [
            ("missing_verifier", verifier_path, None, False, "Could not download the pinned Sigstore verifier"),
            ("bogus_verifier", verifier_path, b"bogus verifier", False, "SHA-256 mismatch"),
            ("bogus_bundle", self.bundle, b"invalid signature", False, "Release signature verification failed"),
            ("empty_manifest", self.manifest, b"", True, "Missing or invalid signed checksum"),
            ("duplicate_manifest", self.manifest, (original_manifest + original_manifest).encode(), True,
             "Missing or invalid signed checksum"),
        ]
        for label, target, payload, resign, expected_err in early_failures:
            with self.subTest(case=label):
                if pid_file.exists():
                    pid_file.unlink()
                old_target = target.read_bytes()
                old_bundle = self.bundle.read_bytes()
                try:
                    if payload is None:
                        target.unlink()
                    else:
                        target.write_bytes(payload)
                    if resign:
                        self.sign_fixture()
                    result = subprocess.run(
                        ["/bin/sh", str(INSTALLER), self.tag],
                        env=self.env, capture_output=True, text=True, timeout=10,
                    )
                    self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertIn(expected_err, result.stderr)
                    self.assertTrue(pid_file.exists(), "background asset download should have started")
                    self.assert_pid_dead(int(pid_file.read_text().strip()))
                    self.assertEqual(subprocess.check_output([self.bin], text=True).strip(), "previous")
                    self.assertEqual(self.profile.read_text(), original_profile)
                    self.assertEqual(list(self.bin.parent.iterdir()), [self.bin])
                    self.assertEqual(list(self.root.glob("zovereign.*")), [])
                finally:
                    target.write_bytes(old_target)
                    self.bundle.write_bytes(old_bundle)

        # Also test corrupt and missing asset when verifier and signature succeed.
        self.tool("curl", f"#!{sys.executable}\n" + """
import os, shutil, sys
from pathlib import Path
args = sys.argv[1:]
repo, tag, url = os.environ['REPO'], os.environ['TAG'], args[-1]
base, name = url.rsplit('/', 1)
assert base in (repo + '/releases/download/' + tag,
                'https://github.com/sigstore/cosign/releases/download/v3.1.4')
src = Path(os.environ['ASSETS'], name)
if not src.is_file():
    sys.exit(22)
shutil.copyfile(src, args[args.index('--output') + 1])
""")
        for label, payload, expected_err in (
            ("corrupt_asset", b"corrupt", "SHA-256 mismatch"),
            ("missing_asset", None, f"Could not download {asset_name}"),
        ):
            with self.subTest(case=label):
                old_asset = asset_path.read_bytes()
                try:
                    if payload is None:
                        asset_path.unlink()
                    else:
                        asset_path.write_bytes(payload)
                    result = self.install(self.tag, success=False)
                    self.assertIn(expected_err, result.stderr)
                    self.assertEqual(subprocess.check_output([self.bin], text=True).strip(), "previous")
                    self.assertEqual(self.profile.read_text(), original_profile)
                    self.assertEqual(list(self.bin.parent.iterdir()), [self.bin])
                    self.assertEqual(list(self.root.glob("zovereign.*")), [])
                finally:
                    asset_path.write_bytes(old_asset)

    def test_signal_during_parallel_downloads_stops_background_jobs(self):
        self.install(self.tag)
        self.bin.write_text("#!/bin/sh\necho previous\n")
        self.setup_downloaded_verifier()

        asset_name = f"zovereign-{self.tag}-linux-amd64"
        pid_dir = self.root / "pids"
        pid_dir.mkdir()
        self.tool("curl", f"#!{sys.executable}\n" + f"""
import os, shutil, sys, time
from pathlib import Path
args = sys.argv[1:]
repo, tag, url = os.environ['REPO'], os.environ['TAG'], args[-1]
base, name = url.rsplit('/', 1)
assert base in (repo + '/releases/download/' + tag,
                'https://github.com/sigstore/cosign/releases/download/v3.1.4')
if name in ('cosign-linux-amd64', {asset_name!r}):
    target = Path({str(pid_dir)!r}) / (name + '.pid')
    tmp = target.with_suffix('.tmp')
    tmp.write_text(str(os.getpid()))
    os.replace(tmp, target)
    time.sleep(30)
    sys.exit(0)
src = Path(os.environ['ASSETS'], name)
if not src.is_file():
    sys.exit(22)
shutil.copyfile(src, args[args.index('--output') + 1])
""")
        proc = subprocess.Popen(
            ["/bin/sh", str(INSTALLER), self.tag],
            env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            cosign_pid_file = pid_dir / "cosign-linux-amd64.pid"
            asset_pid_file = pid_dir / f"{asset_name}.pid"
            deadline = time.monotonic() + 5.0
            while not (cosign_pid_file.exists() and asset_pid_file.exists()):
                self.assertIsNone(proc.poll(), "installer exited before downloads started")
                self.assertLess(time.monotonic(), deadline, "timed out waiting for parallel downloads to start")
                time.sleep(0.01)
            cosign_pid = int(cosign_pid_file.read_text().strip())
            asset_pid = int(asset_pid_file.read_text().strip())
            proc.terminate()
            proc.wait(timeout=5)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()

        self.assertNotEqual(proc.returncode, 0)
        self.assert_pid_dead(cosign_pid)
        self.assert_pid_dead(asset_pid)
        self.assertEqual(subprocess.check_output([self.bin], text=True).strip(), "previous")
        self.assertEqual(list(self.root.glob("zovereign.*")), [])

    @unittest.skipUnless(os.environ.get("ZOVEREIGN_SIGNED_DIST"), "release workflow only")
    def test_signed_release(self):
        # Only HTTP transport is local. Exercise the production signer identity,
        # verifier, signed checksums and the actual release executable before publish.
        self.env.update(ASSETS=os.environ["ZOVEREIGN_SIGNED_DIST"], TAG=os.environ["RELEASE_TAG"])
        for tool in ("uname", "cosign"):
            path = shutil.which(tool)
            self.assertIsNotNone(path)
            (self.tools / tool).unlink()
            (self.tools / tool).symlink_to(path)
        self.env["PATH"] += os.pathsep + os.environ["PATH"]
        self.install(self.env["TAG"])
        output = subprocess.check_output([self.bin, "--version"], text=True)
        self.assertEqual(output.strip(), "zovereign " + self.env["TAG"][1:])


if __name__ == "__main__":
    unittest.main()
